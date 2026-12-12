"""Admin-gated API webhooks: configuration UI, SSRF validation, signed delivery."""

import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import threading
import time
from functools import wraps
from urllib.parse import urlparse

import requests
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from .auth import current_user
from .db import get_db
from .security import rate_limit

bp = Blueprint("webhooks", __name__)

WEBHOOK_SECRET_PREFIX = "whsec_"
MAX_WEBHOOK_URL_LENGTH = 500
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})


def user_has_webhook_access(user) -> bool:
    """Return True if the user is an admin or has admin-granted webhook access."""
    if user is None:
        return False
    return user["role"] == "admin" or bool(user["webhook_enabled"])


def webhook_required(view):
    """Guard Web UI webhook configuration routes behind admin-granted permission."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("auth.login", next=request.path))
        if not user_has_webhook_access(user):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _is_blocked_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_webhook_url(raw_url: str, *, allow_private: bool | None = None) -> str:
    """Validate and normalize a webhook URL, blocking SSRF targets."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Webhook URL is required.")
    if len(url) > MAX_WEBHOOK_URL_LENGTH:
        raise ValueError(f"Webhook URL must be at most {MAX_WEBHOOK_URL_LENGTH} characters.")

    parsed = urlparse(url)
    allowed_schemes = ("https",) if current_app.config.get("PRODUCTION") else ("http", "https")
    if parsed.scheme.lower() not in allowed_schemes:
        if current_app.config.get("PRODUCTION"):
            raise ValueError("Webhook URL must use https://.")
        raise ValueError("Webhook URL must start with http:// or https://.")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("Webhook URL must include a valid hostname.")

    if allow_private is None:
        allow_private = bool(
            current_app.config.get("ALLOW_PRIVATE_WEBHOOKS")
            or current_app.config.get("TESTING")
        )

    if not allow_private:
        if hostname in _BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal")):
            raise ValueError("Webhook URL cannot point to a local or internal host.")
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError("Webhook hostname could not be resolved.") from exc
        if not infos:
            raise ValueError("Webhook hostname could not be resolved.")
        for info in infos:
            ip_str = info[4][0]
            if _is_blocked_ip(ip_str):
                raise ValueError("Webhook URL cannot point to a private or reserved IP.")

    return url


def generate_webhook_secret() -> str:
    return WEBHOOK_SECRET_PREFIX + secrets.token_urlsafe(32)


def sign_webhook_payload(secret: str, timestamp: str, body: bytes) -> str:
    signed = f"{timestamp}.".encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def secret_prefix(secret: str) -> str:
    """Return a masked prefix of a webhook signing secret."""
    if not secret:
        return ""
    return secret[:12]


def save_user_webhook(user: dict, raw_url: str, active: bool) -> dict:
    """Validate and persist webhook settings for a user."""
    raw_url = (raw_url or "").strip()
    if active or raw_url:
        normalized_url = validate_webhook_url(raw_url)
    else:
        normalized_url = ""

    new_secret = None
    secret = user["webhook_secret"]
    if normalized_url and not secret:
        secret = generate_webhook_secret()
        new_secret = secret

    is_active = bool(active and normalized_url)
    db = get_db()
    db.execute(
        """
        UPDATE users
        SET webhook_url = ?, webhook_active = ?, webhook_secret = ?
        WHERE id = ?
        """,
        (normalized_url, int(is_active), secret, user["id"]),
    )
    db.commit()
    return {
        "webhook_url": normalized_url,
        "webhook_active": is_active,
        "secret_prefix": secret_prefix(secret),
        "new_secret": new_secret,
    }


def rotate_user_webhook_secret(user_id: int) -> dict:
    """Generate and persist a fresh webhook signing secret for a user."""
    new_secret = generate_webhook_secret()
    db = get_db()
    db.execute(
        "UPDATE users SET webhook_secret = ? WHERE id = ?",
        (new_secret, user_id),
    )
    db.commit()
    return {
        "secret_prefix": secret_prefix(new_secret),
        "new_secret": new_secret,
    }


def _send_webhook_request(
    url: str, body: bytes, headers: dict[str, str], timeout: float, logger
) -> None:
    try:
        response = requests.post(
            url,
            data=body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if response.status_code >= 400:
            logger.warning(
                "Webhook delivery to %s returned HTTP %s", url, response.status_code
            )
    except requests.RequestException as exc:
        logger.warning("Webhook delivery to %s failed: %s", url, exc)


def deliver_job_webhook(job, app=None) -> bool:
    """Deliver a signed webhook for a completed/failed API job if enabled."""
    app = app or current_app._get_current_object()
    if job is None or job["source"] != "api":
        return False
    if job["status"] not in ("completed", "failed"):
        return False

    db = get_db()
    user = db.execute(
        """
        SELECT id, role, is_dev_allowed, webhook_enabled,
               webhook_url, webhook_secret, webhook_active
        FROM users WHERE id = ?
        """,
        (job["user_id"],),
    ).fetchone()
    if user is None:
        return False

    # Both API access and admin-granted webhook permission must be active.
    if user["role"] != "admin" and not (user["is_dev_allowed"] and user["webhook_enabled"]):
        return False
    if not user["webhook_active"] or not user["webhook_url"]:
        return False

    try:
        url = validate_webhook_url(user["webhook_url"])
    except ValueError as exc:
        app.logger.warning("Skipping invalid webhook URL for user %s: %s", user["id"], exc)
        return False

    event = f"job.{job['status']}"
    job_data = {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "error": job["error"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "finished_at": job["finished_at"],
    }
    if job["status"] == "completed":
        job_data["download_path"] = f"/api/v1/jobs/{job['id']}/download"
        if job["kind"] in ("translate", "ai_text", "ai_stt", "ai_vision"):
            job_data["output_text"] = job["output_text"] or ""

    payload = {"event": event, "job": job_data}
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "PiperStudio-Webhook/1.0",
        "X-Piper-Event": event,
        "X-Piper-Timestamp": timestamp,
    }
    if user["webhook_secret"]:
        headers["X-Piper-Signature"] = sign_webhook_payload(
            user["webhook_secret"], timestamp, body
        )

    timeout = float(app.config.get("WEBHOOK_TIMEOUT", 5))
    if app.config.get("TESTING"):
        _send_webhook_request(url, body, headers, timeout, app.logger)
    else:
        thread = threading.Thread(
            target=_send_webhook_request,
            args=(url, body, headers, timeout, app.logger),
            daemon=True,
        )
        thread.start()
    return True


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------


@bp.get("/webhooks")
@webhook_required
def webhooks_page():
    return render_template(
        "webhooks.html",
        webhook_url=g.user["webhook_url"],
        webhook_active=bool(g.user["webhook_active"]),
        secret_prefix=secret_prefix(g.user["webhook_secret"]),
        new_secret=None,
    )


@bp.post("/webhooks")
@webhook_required
def update_webhook():
    rate_limit("webhooks", identity=f"user:{g.user['id']}")
    raw_url = request.form.get("webhook_url") or ""
    active = request.form.get("webhook_active") == "1"

    try:
        result = save_user_webhook(g.user, raw_url, active)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("webhooks.webhooks_page"))

    if result["new_secret"]:
        flash("Webhook settings saved. Copy your signing secret below.", "success")
        return render_template(
            "webhooks.html",
            webhook_url=result["webhook_url"],
            webhook_active=result["webhook_active"],
            secret_prefix=result["secret_prefix"],
            new_secret=result["new_secret"],
        )

    flash("Webhook settings saved.", "success")
    return redirect(url_for("webhooks.webhooks_page"))


@bp.post("/webhooks/rotate-secret")
@webhook_required
def rotate_webhook_secret():
    rate_limit("webhooks", identity=f"user:{g.user['id']}")
    result = rotate_user_webhook_secret(g.user["id"])
    flash("Signing secret rotated. Copy it now — it will not be shown again.", "success")
    return render_template(
        "webhooks.html",
        webhook_url=g.user["webhook_url"],
        webhook_active=bool(g.user["webhook_active"]),
        secret_prefix=result["secret_prefix"],
        new_secret=result["new_secret"],
    )
