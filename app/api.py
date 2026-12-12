"""JSON API under /api/v1 (Bearer tokens only, never cookies)."""

import os
import uuid
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    jsonify,
    request,
    Response,
    send_file,
    url_for,
)

from .auth import ai_enabled
from .db import get_db
from .jobs import create_job, enqueue_or_fail, get_owned_job
from .processing import (
    ALLOWED_IMAGE_FORMATS,
    ALLOWED_OUTPUT_FORMATS,
    ALLOWED_RESIZE_MODES,
    ai_capabilities,
    ai_image_recognize,
    ai_speech_to_text,
    ai_text_generate,
    detect_image_type,
    parse_compress_options,
    parse_translate_options,
    translate_capabilities,
)
from .security import rate_limit
from .tokens import api_token_required
from .webhooks import (
    rotate_user_webhook_secret,
    save_user_webhook,
    secret_prefix,
    user_has_webhook_access,
)

bp = Blueprint("api", __name__, url_prefix="/api/v1")


def _job_payload(job) -> dict:
    payload = {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "error": job["error"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "finished_at": job["finished_at"],
    }
    if job["status"] == "completed":
        payload["download_url"] = url_for("api.download_job", job_id=job["id"])
        if job["kind"] in ("translate", "ai_text", "ai_stt", "ai_vision"):
            payload["translated_text"] = job["output_text"] or ""
    return payload


@bp.get("/models")
@api_token_required
def list_models():
    """Capabilities a client can use: voices, image formats and limits."""
    capabilities = translate_capabilities(current_app.config["TRANSLATE_PAIRS"])
    return jsonify(
        tts_voices=sorted(current_app.config["TTS_VOICES"]),
        image_formats=sorted(ALLOWED_IMAGE_FORMATS),
        output_formats=["original", *sorted(ALLOWED_OUTPUT_FORMATS - {"original"})],
        resize_modes=sorted(ALLOWED_RESIZE_MODES),
        compress_options=[
            "quality", "max_width", "max_height", "output_format", "resize_mode",
            "auto_rotate", "grayscale", "sharpen", "keep_metadata",
        ],
        max_input_chars=current_app.config["MAX_INPUT_CHARS"],
        max_upload_bytes=current_app.config["MAX_UPLOAD_BYTES"],
        translate_pairs=capabilities["pairs"],
        translate_languages=capabilities["languages"],
        max_translate_chars=current_app.config["MAX_TRANSLATE_CHARS"],
    )


@bp.post("/tts")
@api_token_required
def tts():
    rate_limit("tts", identity=f"token:{g.api_token['id']}")

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON payload"), 400

    text = data.get("input")
    if not isinstance(text, str):
        return jsonify(error="Input text must be a string"), 400
    text = text.strip()
    if not text:
        return jsonify(error="Input text cannot be empty"), 400
    if len(text) > current_app.config["MAX_INPUT_CHARS"]:
        return (
            jsonify(
                error=(
                    f"Input text exceeds {current_app.config['MAX_INPUT_CHARS']} "
                    "characters"
                )
            ),
            413,
        )

    voice = data.get("voice", "english")
    if not isinstance(voice, str) or voice not in current_app.config["TTS_VOICES"]:
        return jsonify(error="Unknown voice"), 400

    job_id = create_job(
        g.api_user["id"], "tts", {"text": text, "voice": voice}, source="api"
    )
    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


@bp.post("/compress")
@api_token_required
def compress():
    rate_limit("compress", identity=f"token:{g.api_token['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="Missing 'file' upload"), 400

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        return jsonify(error="File exceeds the upload limit"), 413
    if not data:
        return jsonify(error="Empty upload"), 400

    image_format, extension = detect_image_type(data[:16])
    if image_format is None:
        return jsonify(error="Only JPEG, PNG and WEBP images are accepted"), 400

    try:
        options = parse_compress_options(request.form)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    filename = f"{uuid.uuid4().hex}{extension}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    try:
        job_id = create_job(
            g.api_user["id"],
            "compress",
            {"original_name": os.path.basename(upload.filename)[:100], **options},
            input_path=str(input_path),
            source="api",
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


@bp.post("/translate")
@api_token_required
def translate():
    rate_limit("translate", identity=f"token:{g.api_token['id']}")

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON payload"), 400

    try:
        params = parse_translate_options(
            data,
            current_app.config["MAX_TRANSLATE_CHARS"],
            current_app.config["TRANSLATE_PAIRS"],
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    pair = f"{params['source']}-{params['target']}"
    if pair not in translate_capabilities(
        current_app.config["TRANSLATE_PAIRS"]
    )["pairs"]:
        return jsonify(error=f"Translation model {pair} is not installed"), 400

    job_id = create_job(g.api_user["id"], "translate", params, source="api")
    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


# ---------------------------------------------------------------------------
# AI (Groq cloud)
# ---------------------------------------------------------------------------


def _require_ai() -> None:
    if not ai_enabled():
        return jsonify(error="AI features are disabled on this server"), 403
    if not g.api_user.get("ai_enabled"):
        return jsonify(error="AI features are disabled for your account"), 403


@bp.get("/ai/settings")
@api_token_required
def ai_settings_get():
    """Return whether AI is globally enabled and for this token's user."""
    return jsonify(
        ai_enabled=ai_enabled(),
        user_ai_enabled=bool(g.api_user.get("ai_enabled")),
        capabilities=ai_capabilities(current_app.config),
    )


@bp.post("/ai/settings")
@api_token_required
def ai_settings_post():
    """Enable/disable AI for the token's user."""
    rate_limit("ai_settings", identity=f"token:{g.api_token['id']}")

    if not ai_enabled():
        return jsonify(error="AI features are disabled on this server"), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON payload"), 400

    enabled = bool(data.get("ai_enabled", False))
    db = get_db()
    db.execute(
        "UPDATE users SET ai_enabled = ? WHERE id = ?",
        (int(enabled), g.api_user["id"]),
    )
    db.commit()
    return jsonify(
        ai_enabled=enabled,
        message=f"AI features are now {'enabled' if enabled else 'disabled'} for your account.",
    )


@bp.post("/ai/text")
@api_token_required
def ai_text():
    error = _require_ai()
    if error:
        return error
    rate_limit("ai_text", identity=f"token:{g.api_token['id']}")

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON payload"), 400

    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify(error="Prompt must be a non-empty string"), 400
    prompt = prompt.strip()
    if len(prompt) > current_app.config["MAX_AI_CHARS"]:
        return (
            jsonify(
                error=f"Prompt exceeds {current_app.config['MAX_AI_CHARS']} characters"
            ),
            413,
        )

    model = data.get("model") or current_app.config["GROQ_TEXT_MODEL"]
    max_tokens = int(data.get("max_tokens", 1024))

    job_id = create_job(
        g.api_user["id"],
        "ai_text",
        {"prompt": prompt, "model": model, "max_tokens": max_tokens},
        source="api",
    )
    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


@bp.post("/ai/stt")
@api_token_required
def ai_stt():
    error = _require_ai()
    if error:
        return error
    rate_limit("ai_stt", identity=f"token:{g.api_token['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="Missing 'file' upload"), 400

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        return jsonify(error="File exceeds the upload limit"), 413
    if not data:
        return jsonify(error="Empty upload"), 400

    filename = f"{uuid.uuid4().hex}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    language = request.form.get("language") or None
    model = request.form.get("model") or current_app.config["GROQ_STT_MODEL"]

    try:
        job_id = create_job(
            g.api_user["id"],
            "ai_stt",
            {"model": model, "language": language},
            input_path=str(input_path),
            source="api",
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


@bp.post("/ai/vision")
@api_token_required
def ai_vision():
    error = _require_ai()
    if error:
        return error
    rate_limit("ai_vision", identity=f"token:{g.api_token['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="Missing 'file' upload"), 400

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        return jsonify(error="File exceeds the upload limit"), 413
    if not data:
        return jsonify(error="Empty upload"), 400

    image_format, extension = detect_image_type(data[:16])
    if image_format is None:
        return jsonify(error="Only JPEG, PNG and WEBP images are accepted"), 400

    filename = f"{uuid.uuid4().hex}{extension}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    prompt = request.form.get("prompt") or None
    model = request.form.get("model") or current_app.config["GROQ_VISION_MODEL"]

    try:
        job_id = create_job(
            g.api_user["id"],
            "ai_vision",
            {"model": model, "prompt": prompt},
            input_path=str(input_path),
            source="api",
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    if not enqueue_or_fail(job_id):
        return jsonify(error="Job queue unavailable"), 503

    return (
        jsonify(
            job_id=job_id,
            status="queued",
            status_url=url_for("api.job_status", job_id=job_id),
        ),
        202,
    )


@bp.get("/jobs/<job_id>")
@api_token_required
def job_status(job_id: str):
    job = get_owned_job(job_id, g.api_user["id"])
    if job is None:
        return jsonify(error="Job not found"), 404
    return jsonify(_job_payload(job))


@bp.get("/jobs/<job_id>/download")
@api_token_required
def download_job(job_id: str):
    job = get_owned_job(job_id, g.api_user["id"])
    if job is None or job["status"] != "completed":
        abort(404)
    if job["kind"] in ("translate", "ai_text", "ai_stt", "ai_vision"):
        if not job["output_text"]:
            abort(404)
        kind_name = job["kind"].replace("ai_", "").replace("_", "-")
        return Response(
            job["output_text"] + "\n",
            mimetype="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{kind_name}-{job_id}.txt"'
            },
        )
    if not job["output_path"] or not os.path.isfile(job["output_path"]):
        abort(404)
    return send_file(
        job["output_path"],
        mimetype=job["output_mime"] or "application/octet-stream",
        as_attachment=True,
        download_name=job["output_name"] or os.path.basename(job["output_path"]),
    )


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


def _require_webhook_access():
    if not user_has_webhook_access(g.api_user):
        return jsonify(error="Webhook access is not enabled for your account"), 403
    return None


@bp.get("/webhooks")
@api_token_required
def get_webhooks():
    """Return current user's webhook configuration (signing secret masked)."""
    error = _require_webhook_access()
    if error:
        return error
    return jsonify(
        webhook_url=g.api_user["webhook_url"] or "",
        webhook_active=bool(g.api_user["webhook_active"]),
        secret_prefix=secret_prefix(g.api_user["webhook_secret"]),
    )


@bp.post("/webhooks")
@api_token_required
def update_webhooks():
    """Register or update the authenticated user's webhook URL."""
    error = _require_webhook_access()
    if error:
        return error
    rate_limit("webhooks", identity=f"token:{g.api_token['id']}")

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON payload"), 400

    raw_url = data.get("webhook_url", "")
    if not isinstance(raw_url, str):
        return jsonify(error="webhook_url must be a string"), 400

    active = bool(data.get("webhook_active", bool(raw_url.strip())))
    try:
        result = save_user_webhook(g.api_user, raw_url, active)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    payload = {
        "webhook_url": result["webhook_url"],
        "webhook_active": result["webhook_active"],
        "secret_prefix": result["secret_prefix"],
    }
    if result["new_secret"]:
        payload["webhook_secret"] = result["new_secret"]
    return jsonify(payload)


@bp.post("/webhooks/rotate-secret")
@api_token_required
def rotate_webhooks_secret():
    """Rotate the authenticated user's webhook signing secret."""
    error = _require_webhook_access()
    if error:
        return error
    rate_limit("webhooks", identity=f"token:{g.api_token['id']}")

    result = rotate_user_webhook_secret(g.api_user["id"])
    return jsonify(
        secret_prefix=result["secret_prefix"],
        webhook_secret=result["new_secret"],
    )
