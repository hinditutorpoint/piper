"""Passwords, CSRF, security headers and Redis-backed rate limiting."""

import hmac
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from flask import abort, current_app, request, session
from redis.exceptions import RedisError

from .queue import get_redis

# Argon2id (argon2-cffi's default type) with an explicit, strong cost profile.
_hasher = PasswordHasher(
    time_cost=3, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16
)

# Used to keep login timing similar whether or not the account exists.
DUMMY_HASH = _hasher.hash("dummy-password-for-timing")

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 1024


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_password_or_dummy(password_hash: str | None, password: str) -> bool:
    """Always spend one Argon2 verification to avoid user-enumeration timing."""
    candidate = password_hash or DUMMY_HASH
    valid = verify_password(candidate, password)
    return bool(password_hash) and valid


def validate_password(password: str) -> str | None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return "Password is too long."
    return None


# ---------------------------------------------------------------------------
# CSRF protection (session token, checked on every state-changing web route)
# ---------------------------------------------------------------------------

CSRF_SESSION_KEY = "_csrf"


def get_csrf_token() -> str:
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def _csrf_exempt() -> bool:
    # The JSON API authenticates with Bearer tokens and never cookies.
    return request.path.startswith("/api/v1/")


def validate_csrf() -> None:
    if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"} or _csrf_exempt():
        return
    expected = session.get(CSRF_SESSION_KEY)
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if (
        not expected
        or not supplied
        or not hmac.compare_digest(str(expected), str(supplied))
    ):
        abort(400, description="CSRF validation failed.")


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------

CSP = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def apply_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = CSP
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if current_app.config.get("PRODUCTION"):
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    return response


# ---------------------------------------------------------------------------
# Rate limiting (fixed window counters in Redis)
# ---------------------------------------------------------------------------


def rate_limit(bucket: str, identity: str | None = None) -> None:
    limits = current_app.config.get("RATE_LIMITS", {})
    if bucket not in limits:
        return
    limit, window = limits[bucket]
    identity = identity or request.remote_addr or "unknown"
    window_index = int(time.time() // window)
    key = f"rl:{bucket}:{identity}:{window_index}"

    try:
        client = get_redis()
        count = client.incr(key)
        if count == 1:
            client.expire(key, window)
    except RedisError:
        current_app.logger.warning("Rate limiter unavailable (Redis error)")
        if current_app.config.get("PRODUCTION"):
            abort(503, description="Service temporarily unavailable.")
        return  # Development: fail open rather than blocking all requests.

    if count > limit:
        retry_after = window - (int(time.time()) % window)
        abort(
            429,
            description=f"Too many requests. Retry in {retry_after} seconds.",
        )


def register_security(app) -> None:
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.before_request
    def _protect_against_csrf():
        validate_csrf()

    @app.after_request
    def _security_headers(response):
        return apply_security_headers(response)
