"""Invoke chat models using Bedrock Converse and expose only answer text."""
import os
from typing import Iterator, Union
from functools import lru_cache

import boto3
from botocore.config import Config

from src.services.models import DEFAULT_MODEL, MODELS
from src.services.quotas import reserve_model_call


@lru_cache(maxsize=1)
def _client():
    # The transport is stateless. Every invocation supplies its model and parameters.
    return boto3.client(
        "bedrock-runtime", region_name=os.getenv("AWS_REGION", "us-east-1"),
        config=Config(retries={"total_max_attempts": 1}),
    )


def invoke_bedrock(
    prompt: str,
    streaming: bool = False,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    model: str = DEFAULT_MODEL,
) -> Union[str, Iterator[str]]:
    inference = {"maxTokens": max_tokens}
    if model == DEFAULT_MODEL:
        inference["temperature"] = temperature
    request = {
        "modelId": MODELS[model][1],
        "messages": [{"role": "user", "content": [{"text": prompt}]}],
        "inferenceConfig": inference,
    }
    client = _client()
    reserve_model_call(model)
    if streaming:
        stream = client.converse_stream(**request)["stream"]

        def chunks():
            try:
                for event in stream:
                    if "contentBlockDelta" in event:
                        text = event["contentBlockDelta"]["delta"].get("text")
                        if text:
                            yield text
                    elif any(key.endswith("Exception") for key in event):
                        raise RuntimeError("Bedrock response stream interrupted")
            finally:
                stream.close()

        return chunks()

    response = client.converse(**request)
    return "".join(block.get("text", "") for block in response["output"]["message"]["content"])
