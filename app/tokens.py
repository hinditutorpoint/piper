"""Personal API tokens: UI management and Bearer authentication."""

import hashlib
import hmac
import secrets
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .auth import dev_required
from .db import get_db
from .jobs import utcnow

bp = Blueprint("tokens", __name__)

TOKEN_PREFIX = "tts_live_"
PREFIX_LENGTH = 16  # "tts_live_" + 7 chars, enough to look up without storing secrets
MAX_TOKEN_LENGTH = 128
DUMMY_TOKEN_HASH = hashlib.sha256(b"dummy-token-for-timing").hexdigest()


class TokenLimitError(Exception):
    pass


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_api_token(user_id: int, name: str) -> str:
    """Create a token and return the plaintext (shown to the user exactly once)."""
    db = get_db()
    active = db.execute(
        "SELECT COUNT(*) FROM api_tokens WHERE user_id = ? AND revoked_at IS NULL",
        (user_id,),
    ).fetchone()[0]
    if active >= current_app.config["MAX_TOKENS_PER_USER"]:
        raise TokenLimitError

    raw_token = TOKEN_PREFIX + secrets.token_urlsafe(32)  # 32 bytes of entropy
    db.execute(
        """
        INSERT INTO api_tokens (user_id, name, token_prefix, token_hash, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (user_id, name, raw_token[:PREFIX_LENGTH], hash_token(raw_token), utcnow()),
    )
    db.commit()
    return raw_token


def _token_rows(user_id: int):
    return get_db().execute(
        """
        SELECT id, name, token_prefix, created_at, last_used_at, revoked_at
        FROM api_tokens WHERE user_id = ? ORDER BY created_at DESC
        """,
        (user_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------


@bp.get("/tokens")
@dev_required
def tokens_page():
    return render_template("tokens.html", tokens=_token_rows(g.user["id"]),
                           new_token=None)


@bp.post("/tokens")
@dev_required
def create_token():
    name = (request.form.get("name") or "").strip()
    if not name or len(name) > 64:
        flash("Token name must be between 1 and 64 characters.", "error")
        return redirect(url_for("tokens.tokens_page"))

    try:
        raw_token = create_api_token(g.user["id"], name)
    except TokenLimitError:
        flash(
            f"Token limit reached ({current_app.config['MAX_TOKENS_PER_USER']} "
            "active tokens). Revoke one first.",
            "error",
        )
        return redirect(url_for("tokens.tokens_page"))

    # Rendered directly (not via flash/session) so the plaintext never leaves
    # this single response.
    return render_template("tokens.html", tokens=_token_rows(g.user["id"]),
                           new_token=raw_token)


@bp.post("/tokens/<int:token_id>/revoke")
@dev_required
def revoke_token(token_id: int):
    db = get_db()
    db.execute(
        """
        UPDATE api_tokens SET revoked_at = ?
        WHERE id = ? AND user_id = ? AND revoked_at IS NULL
        """,
        (utcnow(), token_id, g.user["id"]),
    )
    db.commit()
    flash("Token revoked.", "success")
    return redirect(url_for("tokens.tokens_page"))


# ---------------------------------------------------------------------------
# Bearer authentication for /api/v1/*
# ---------------------------------------------------------------------------


def api_token_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        raw_token = header[7:].strip() if header.startswith("Bearer ") else ""

        if (
            not raw_token
            or len(raw_token) > MAX_TOKEN_LENGTH
            or not raw_token.startswith(TOKEN_PREFIX)
        ):
            return jsonify(error="Unauthorized"), 401

        db = get_db()
        token_row = db.execute(
            """
            SELECT * FROM api_tokens
            WHERE token_prefix = ? AND revoked_at IS NULL
            """,
            (raw_token[:PREFIX_LENGTH],),
        ).fetchone()

        supplied_hash = hash_token(raw_token)
        if token_row is None:
            hmac.compare_digest(DUMMY_TOKEN_HASH, supplied_hash)
            return jsonify(error="Unauthorized"), 401
        if not hmac.compare_digest(token_row["token_hash"], supplied_hash):
            return jsonify(error="Unauthorized"), 401

        user = db.execute(
            "SELECT * FROM users WHERE id = ?", (token_row["user_id"],)
        ).fetchone()
        if user is None:
            return jsonify(error="Unauthorized"), 401
        # Revoking dev access immediately blocks all API calls.
        if user["role"] != "admin" and not user["is_dev_allowed"]:
            return jsonify(error="Forbidden"), 403

        db.execute(
            "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
            (utcnow(), token_row["id"]),
        )
        db.commit()

        g.api_user = user
        g.api_token = token_row
        return view(*args, **kwargs)

    return wrapped
