"""Central configuration, read from environment variables."""
import os


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value or ""


APP_NAME = _env("APP_NAME", "ReXtra")

# Supabase
SUPABASE_URL = _env("SUPABASE_URL").rstrip("/")
SUPABASE_ANON_KEY = _env("SUPABASE_ANON_KEY")          # public, sent to browser
SUPABASE_SERVICE_ROLE_KEY = _env("SUPABASE_SERVICE_ROLE_KEY")  # secret, server only

# AI provider: "groq" (default) or "anthropic"
AI_PROVIDER = _env("AI_PROVIDER", "groq").lower()

GROQ_API_KEY = _env("GROQ_API_KEY")
GROQ_MODEL = _env("GROQ_MODEL", "qwen/qwen3.8-27b")   # must be a Groq vision model
GROQ_MAX_IMAGES = int(_env("GROQ_MAX_IMAGES", "3"))

ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = _env("ANTHROPIC_MODEL", "claude-haiku-5-5")

# Upload limits
# Vercel functions reject request bodies over 4.5 MB, so use 4 MB there.
MAX_FILE_MB = int(_env("MAX_FILE_MB", "4" if os.getenv("VERCEL") else "10"))
ALLOWED_TYPES = {
    "application/pdf": "document",
    "image/png": "image",
    "image/jpeg": "image",
    "image/webp": "image",
    "image/gif": "image",
}

# Monthly document limits per plan
PLAN_LIMITS = {
    "free": int(_env("LIMIT_FREE", "10")),
    "starter": int(_env("LIMIT_STARTER", "200")),
    "pro": int(_env("LIMIT_PRO", "1000")),
}

# Optional: payment links shown on pricing page (e.g. Lemon Squeezy checkout URLs)
CHECKOUT_URL_STARTER = _env("CHECKOUT_URL_STARTER")
CHECKOUT_URL_PRO = _env("CHECKOUT_URL_PRO")
SUPPORT_EMAIL = _env("SUPPORT_EMAIL", "support@example.com")
