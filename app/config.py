"""Configuration loaded from the environment at application-factory time."""

import os
import secrets
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from ``.env`` without overriding real env vars."""
    if (
        os.environ.get("APP_ENV", "").strip().lower() == "testing"
        or "PYTEST_CURRENT_TEST" in os.environ
        or not env_path.is_file()
    ):
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _language_pairs(raw: str | None) -> list[str]:
    """Parse an optional comma-separated allowlist such as ``en-hi,hi-en``."""
    pairs = []
    for part in (raw or "").split(","):
        part = part.strip().lower()
        if part.count("-") == 1:
            source, target = part.split("-", 1)
            if source and target:
                pairs.append(f"{source}-{target}")
    return pairs


def load_config() -> dict:
    """Build configuration for a new app instance.

    Reads the environment on every call (rather than at import time) so tests
    and multiple app instances can use different settings.
    """
    _load_dotenv(BASE_DIR / ".env")
    env_name = os.environ.get("APP_ENV", "development").strip().lower()
    production = env_name == "production"

    data_dir = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
    models_dir = Path(os.environ.get("PIPER_MODELS_DIR", BASE_DIR / "models"))

    secret_key = os.environ.get("SECRET_KEY")
    if not secret_key:
        if production:
            raise RuntimeError("SECRET_KEY must be set in production")
        # Development-only ephemeral key: sessions reset when the process restarts.
        secret_key = secrets.token_hex(32)

    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        if production:
            raise RuntimeError("REDIS_URL must be set in production")
        redis_url = "redis://localhost:6379/0"

    return {
        "APP_ENV": env_name,
        "PRODUCTION": production,
        "SECRET_KEY": secret_key,
        # Storage
        "DATA_DIR": str(data_dir),
        "STORAGE_DIR": str(data_dir / "storage"),
        "DATABASE": os.environ.get("DATABASE_PATH", str(data_dir / "app.db")),
        "REDIS_URL": redis_url,
        "REDIS_CLIENT": None,
        # Access control
        "WEB_UI": _bool("WEB_UI", True),
        "ALLOW_REGISTRATION": _bool("ALLOW_REGISTRATION", False),
        "ADMIN_EMAIL": os.environ.get("ADMIN_EMAIL"),
        "ADMIN_PASSWORD": os.environ.get("ADMIN_PASSWORD"),
        "MAX_TOKENS_PER_USER": 5,
        # TTS / image limits
        "MAX_INPUT_CHARS": int(os.environ.get("MAX_INPUT_CHARS", "5000")),
        "MAX_UPLOAD_BYTES": 10 * 1024 * 1024,
        # Flask caps the whole request body (multipart boundaries included),
        # so leave headroom above the per-file limit enforced in the handlers.
        "MAX_CONTENT_LENGTH": 10 * 1024 * 1024 + 64 * 1024,
        "MAX_IMAGE_PIXELS": 25_000_000,
        "TTS_VOICES": {
            "english": str(models_dir / "en_US" / "en_US-lessac-medium.onnx"),
            "hindi": str(models_dir / "hi_IN" / "hi_IN-pratham-medium.onnx"),
            "hindi-priyamvada": str(
                models_dir / "hi_IN" / "hi_IN-priyamvada-medium.onnx"
            ),
            "hindi-rohan": str(models_dir / "hi_IN" / "hi_IN-rohan-medium.onnx"),
        },
        # Background processing
        "FILE_TTL_HOURS": float(os.environ.get("FILE_TTL_HOURS", "6")),
        "WORKER_CONCURRENCY": max(
            1, min(2, int(os.environ.get("WORKER_CONCURRENCY", "1")))
        ),
        "TTS_TIMEOUT": 180,
        "COMPRESS_TIMEOUT": 30,
        "TRANSLATE_TIMEOUT": int(os.environ.get("TRANSLATE_TIMEOUT", "120")),
        "JOB_MAX_ATTEMPTS": 2,  # first run + one retry
        # Translation (Argos). An empty pair allowlist means "use every
        # language package installed on this server".
        "MAX_TRANSLATE_CHARS": int(os.environ.get("MAX_TRANSLATE_CHARS", "5000")),
        "TRANSLATE_PAIRS": _language_pairs(os.environ.get("TRANSLATE_PAIRS")),
        # Sessions
        "SESSION_COOKIE_NAME": "piper_session",
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": production,
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=12),
        # Rate limits: bucket -> (max requests, window seconds)
        "RATE_LIMITS": {
            "login": (10, 300),
            "register": (5, 3600),
            "password": (5, 3600),
            "account": (10, 3600),
            "tts": (30, 60),
            "compress": (30, 60),
            "translate": (30, 60),
            "ai_text": (30, 60),
            "ai_stt": (30, 60),
            "ai_vision": (30, 60),
            "ai_settings": (10, 3600),
            "webhooks": (20, 3600),
        },
        # Webhooks
        "WEBHOOK_TIMEOUT": float(os.environ.get("WEBHOOK_TIMEOUT", "5")),
        "ALLOW_PRIVATE_WEBHOOKS": _bool("ALLOW_PRIVATE_WEBHOOKS", False),
        # AI (Groq cloud) — only used when AI_ENABLED=true
        "AI_ENABLED": _bool("AI_ENABLED", False),
        "GROQ_API_KEY": os.environ.get("GROQ_API_KEY"),
        "GROQ_TEXT_MODEL": os.environ.get("GROQ_TEXT_MODEL", "llama-3.1-8b-instant"),
        "GROQ_STT_MODEL": os.environ.get("GROQ_STT_MODEL", "whisper-large-v3"),
        "GROQ_VISION_MODEL": os.environ.get(
            "GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"
        ),
        "AI_TIMEOUT": int(os.environ.get("AI_TIMEOUT", "120")),
        "MAX_AI_CHARS": int(os.environ.get("MAX_AI_CHARS", "5000")),
    }
