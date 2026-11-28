"""Fixed UTC quotas shared by all chat clients and backend workers."""
import logging
import os
import time
from datetime import datetime, timezone
from functools import lru_cache

import boto3
from botocore.exceptions import BotoCoreError, ClientError

# Uvicorn configures its own logger with a production stream handler.
logger = logging.getLogger("uvicorn.error.chat_quotas")


class LimitReached(Exception):
    def __init__(self, scope, reset):
        self.scope = scope
        self.reset = reset
        label = {
            "minute": "Your minute message limit",
            "day": "Your daily message limit",
            "global": "The assistant's daily model call limit",
        }[scope]
        when = datetime.fromtimestamp(reset, timezone.utc).strftime("%H:%M UTC on %b %d")
        super().__init__(f"{label} has been reached. Try again at {when}.")


class QuotaUnavailable(Exception):
    pass


@lru_cache(maxsize=1)
def _client():
    return boto3.client("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1"))


def _counter(scope, owner, now):
    period = 60 if scope == "minute" else 86400
    window = now // period
    reset = (window + 1) * period
    name, default = {
        "minute": ("CHAT_MESSAGES_PER_MINUTE", "5"),
        "day": ("CHAT_MESSAGES_PER_DAY", "50"),
        "global": ("CHAT_MODEL_CALLS_PER_DAY", "1000"),
    }[scope]
    limit = int(os.environ.get(name, default))
    if limit < 1:
        raise ValueError(f"{name} must be positive")
    item = {
        "TableName": os.getenv("CHAT_QUOTA_TABLE", "cg-chatbot-quotas"),
        "Key": {"bucket": {"S": f"{scope}/{owner}/{window}"}},
        "ConditionExpression": "attribute_not_exists(#used) OR #used < :limit",
        "ExpressionAttributeNames": {"#used": "used"},
        "ExpressionAttributeValues": {":limit": {"N": str(limit)}},
    }
    return item, reset


def _increment(item, reset):
    item["UpdateExpression"] = "SET expires_at = :expires ADD #used :one"
    item["ExpressionAttributeValues"].update({":expires": {"N": str(reset)}, ":one": {"N": "1"}})
    return item


def admit_message(subject, model):
    now = int(time.time())
    # Longest relevant lockout first when more than one condition fails.
    scopes = ["global", "day", "minute"]
    actions = []
    resets = []
    for scope in scopes:
        item, reset = _counter(scope, "" if scope == "global" else subject, now)
        actions.append({"ConditionCheck": item} if scope == "global" else {"Update": _increment(item, reset)})
        resets.append(reset)
    try:
        _client().transact_write_items(TransactItems=actions)
    except ClientError as exc:
        for scope, reset, reason in zip(scopes, resets, exc.response.get("CancellationReasons", [])):
            if reason.get("Code") == "ConditionalCheckFailed":
                logger.warning("chat_quota_rejected scope=%s model=%s", scope, model)
                raise LimitReached(scope, reset) from exc
        logger.exception("chat_quota_unavailable model=%s", model)
        raise QuotaUnavailable from exc
    except BotoCoreError as exc:
        logger.exception("chat_quota_unavailable model=%s", model)
        raise QuotaUnavailable from exc


def reserve_model_call(model):
    item, reset = _counter("global", "", int(time.time()))
    try:
        _client().update_item(**_increment(item, reset))
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.warning("chat_quota_rejected scope=global model=%s", model)
            raise LimitReached("global", reset) from exc
        logger.exception("chat_quota_unavailable model=%s", model)
        raise QuotaUnavailable from exc
    except BotoCoreError as exc:
        logger.exception("chat_quota_unavailable model=%s", model)
        raise QuotaUnavailable from exc
    logger.info("chat_model_call model=%s", model)
