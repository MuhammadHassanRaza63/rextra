"""Central configuration, read from environment variables."""
import os


def _env(name: str, default: str | None = None) -> str:
    return os.getenv(name, default) or ""


APP_NAME = _env("APP_NAME", "ReXtra")
SUPPORT_EMAIL = _env("SUPPORT_EMAIL", "support@example.com")

# AI provider: "groq" (default) or "anthropic"
AI_PROVIDER = _env("AI_PROVIDER", "groq").lower()

GROQ_API_KEY = _env("GROQ_API_KEY")
GROQ_MODEL = _env("GROQ_MODEL", "qwen/qwen3.8-27b")   # must be a Groq vision model
GROQ_MAX_IMAGES = int(_env("GROQ_MAX_IMAGES", "3"))
# "none" = instruct mode (fast, follows the JSON template). "low"/"medium" = think first.
GROQ_REASONING_EFFORT = _env("GROQ_REASONING_EFFORT", "none")
# Free tier allows ~8K tokens per minute for this model: an image is ~2K, so keep the answer budget under ~5K.
GROQ_MAX_OUTPUT_TOKENS = int(_env("GROQ_MAX_OUTPUT_TOKENS", "4800"))
# Extra pass that re-reads tables from 3 zoomed strips. More accurate on dense photos, ~3x the tokens.
GROQ_TABLE_PASS = _env("GROQ_TABLE_PASS", "").lower() in ("1", "true", "yes")

ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = _env("ANTHROPIC_MODEL", "claude-haiku-5-5")

# Uploads. Vercel functions reject request bodies over 4.5 MB, so use 4 MB there.
MAX_FILE_MB = int(_env("MAX_FILE_MB", "4" if os.getenv("VERCEL") else "10"))
ALLOWED_TYPES = {
    "application/pdf": "document",
    "image/png": "image",
    "image/jpeg": "image",
    "image/webp": "image",
    "image/gif": "image",
}

# Abuse protection: documents per visitor (IP address) per day.
DAILY_LIMIT_PER_IP = int(_env("DAILY_LIMIT_PER_IP", "25"))
