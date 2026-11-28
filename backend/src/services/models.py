"""Server-owned catalog for both chat clients."""
import os

DEFAULT_MODEL = "gpt-oss-120b"
MODELS = {
    DEFAULT_MODEL: ("OpenAI gpt-oss-120b", "openai.gpt-oss-120b-1:0"),
    "gpt-6-luna": ("OpenAI GPT-6 Luna", "us.openai.gpt-6-luna"),
    "claude-sonnet-5-5": ("Anthropic Claude Sonnet 5.5", "us.anthropic.claude-sonnet-5-5"),
}


def enabled_models():
    configured = os.environ.get("CHAT_ENABLED_MODELS", ",".join(MODELS)).split(",")
    enabled = {key.strip() for key in configured}
    return [key for key in MODELS if key == DEFAULT_MODEL or key in enabled]
