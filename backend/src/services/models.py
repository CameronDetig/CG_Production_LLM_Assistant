"""Server-owned catalog for both chat clients."""
import os

DEFAULT_MODEL = "gpt-oss-120b"
MODELS = {
    DEFAULT_MODEL: ("OpenAI gpt-oss-120b", "openai.gpt-oss-120b-1:0"),
    "gpt-oss-20b": ("OpenAI gpt-oss-20b", "openai.gpt-oss-20b-1:0"),
    "claude-haiku-4-5": ("Anthropic Claude Haiku 4.5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
}


def enabled_models():
    configured = os.environ.get("CHAT_ENABLED_MODELS", ",".join(MODELS)).split(",")
    enabled = {key.strip() for key in configured}
    return [key for key in MODELS if key == DEFAULT_MODEL or key in enabled]
