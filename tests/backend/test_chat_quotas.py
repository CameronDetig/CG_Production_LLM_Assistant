"""Verify quota boundaries, request shapes, and accounting at the transport."""
import sys
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError, EndpointConnectionError
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from src.services import bedrock_client, quotas


class QuotaTests(unittest.TestCase):
    def test_admission_uses_one_transaction_with_calendar_windows(self):
        store = MagicMock()
        with patch.object(quotas, "_client", return_value=store), patch.object(quotas.time, "time", side_effect=[86399, 86400]):
            quotas.admit_message("subject", "gpt-oss-20b")
            quotas.admit_message("subject", "gpt-oss-120b")
        for call, keys in zip(store.transact_write_items.call_args_list, [
            ["global//0", "day/subject/0", "minute/subject/1439"],
            ["global//1", "day/subject/1", "minute/subject/1440"],
        ]):
            check, day, minute = call.kwargs["TransactItems"]
            items = [check["ConditionCheck"], day["Update"], minute["Update"]]
            self.assertEqual([item["Key"]["bucket"]["S"] for item in items], keys)
            self.assertEqual([item["ExpressionAttributeValues"][":limit"]["N"] for item in items], ["1000", "50", "5"])
            for item in items:
                self.assertIn("#used < :limit", item["ConditionExpression"])

    def test_admission_reports_the_rejected_window(self):
        for index, scope in enumerate(["global", "day", "minute"]):
            reasons = [{"Code": "None"} for _ in range(3)]
            reasons[index]["Code"] = "ConditionalCheckFailed"
            error = ClientError({"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": reasons}, "TransactWriteItems")
            with self.subTest(scope=scope), patch.object(quotas, "_client") as client:
                client.return_value.transact_write_items.side_effect = error
                with self.assertRaises(quotas.LimitReached) as caught:
                    quotas.admit_message("user", "gpt-oss-20b")
                self.assertEqual(caught.exception.scope, scope)

    def test_last_global_slot_only_starts_one_transport_call(self):
        lock = Lock()
        count = 999

        def conditional_update(**item):
            nonlocal count
            with lock:
                if count >= int(item["ExpressionAttributeValues"][":limit"]["N"]):
                    raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
                count += 1

        def invoke(model):
            try:
                bedrock_client.invoke_bedrock("query", model=model)
                return True
            except quotas.LimitReached:
                return False

        with patch.object(quotas, "_client") as store, patch.object(bedrock_client, "_client") as transport:
            store.return_value.update_item.side_effect = conditional_update
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(invoke, ["gpt-oss-20b", "claude-haiku-4-5"]))
            self.assertEqual(sorted(results), [False, True])
            transport.return_value.converse.assert_called_once()

    def test_quota_outage_prevents_streaming_request(self):
        with patch.object(quotas, "_client") as store, patch.object(bedrock_client, "_client") as transport:
            store.return_value.update_item.side_effect = EndpointConnectionError(endpoint_url="test")
            with self.assertRaises(quotas.QuotaUnavailable):
                bedrock_client.invoke_bedrock("query", streaming=True)
            transport.return_value.converse_stream.assert_not_called()

    def test_stream_forwards_text_only_and_charges_once(self):
        stream = MagicMock()
        stream.__iter__.return_value = iter([
            {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "private"}}}},
            {"contentBlockDelta": {"delta": {"text": "answer"}}},
        ])
        with patch.object(bedrock_client, "reserve_model_call") as reserve, patch.object(bedrock_client, "_client") as client:
            client.return_value.converse_stream.return_value = {"stream": stream}
            chunks = bedrock_client.invoke_bedrock("question", streaming=True, model="gpt-oss-20b")
            self.assertEqual(list(chunks), ["answer"])
            self.assertEqual(client.return_value.converse_stream.call_args.kwargs["modelId"], "openai.gpt-oss-20b-1:0")
            reserve.assert_called_once_with("gpt-oss-20b")
            stream.close.assert_called_once()
