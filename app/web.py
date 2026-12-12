"""HTML UI: dashboard, job submission, job pages, admin settings."""

import os
import sqlite3
import uuid
from pathlib import Path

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
    Response,
    send_file,
    session,
    url_for,
)

from .auth import (
    EMAIL_RE,
    MAX_EMAIL_LENGTH,
    admin_required,
    ai_enabled,
    login_required,
    registration_allowed,
)
from .db import get_db
from .jobs import (
    JOB_KINDS,
    JOB_SOURCES,
    JOB_STATUSES,
    create_job,
    enqueue_or_fail,
    get_owned_job,
    job_params,
    job_stats,
    list_jobs,
    query_jobs,
)
from .processing import (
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
from .realtime import build_web_job_payload, image_comparison
from .security import (
    hash_password,
    rate_limit,
    validate_password,
    verify_password,
)

bp = Blueprint("web", __name__)


def _wants_json() -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


def _compress_failure(message: str, status: int = 400):
    if _wants_json():
        return jsonify(error=message), status
    flash(message, "error")
    return redirect(url_for("web.index"))


def admin_overview() -> dict:
    """Workspace-wide numbers shown only on the administrator dashboard."""
    db = get_db()
    counts = {
        row["status"]: row["n"]
        for row in db.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
    }
    return {
        "users": db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"],
        "tokens": db.execute(
            "SELECT COUNT(*) AS n FROM api_tokens WHERE revoked_at IS NULL"
        ).fetchone()["n"],
        "jobs": sum(counts.values()),
        "completed": counts.get("completed", 0),
        "active": counts.get("queued", 0) + counts.get("processing", 0),
        "failed": counts.get("failed", 0),
        "recent": db.execute(
            """
            SELECT j.id, j.kind, j.status, j.created_at, u.email
            FROM jobs j JOIN users u ON u.id = j.user_id
            ORDER BY j.created_at DESC LIMIT 5
            """
        ).fetchall(),
        "registration": registration_allowed(),
    }


@bp.get("/")
@login_required
def index():
    return render_template(
        "index.html",
        overview=admin_overview() if g.user["role"] == "admin" else None,
        jobs=list_jobs(g.user["id"]),
        stats=job_stats(g.user["id"]),
        voices=sorted(current_app.config["TTS_VOICES"]),
        max_chars=current_app.config["MAX_INPUT_CHARS"],
        max_upload_mb=current_app.config["MAX_UPLOAD_BYTES"] // (1024 * 1024),
        translate_pairs=_translate_capabilities()["pairs"],
    )


def _translate_capabilities() -> dict:
    return translate_capabilities(current_app.config["TRANSLATE_PAIRS"])


@bp.get("/tts")
@login_required
def tts_page():
    return render_template(
        "tts.html",
        voices=sorted(current_app.config["TTS_VOICES"]),
        max_chars=current_app.config["MAX_INPUT_CHARS"],
    )


@bp.get("/compress")
@login_required
def compress_page():
    return render_template(
        "compress.html",
        max_upload_mb=current_app.config["MAX_UPLOAD_BYTES"] // (1024 * 1024),
        resize_modes=sorted(ALLOWED_RESIZE_MODES),
        output_formats=[
            "original",
            *sorted(ALLOWED_OUTPUT_FORMATS - {"original"}),
        ],
    )


@bp.get("/translate")
@login_required
def translate_page():
    capabilities = _translate_capabilities()
    return render_template(
        "translate.html",
        pairs=capabilities["pairs"],
        languages=capabilities["languages"],
        max_chars=current_app.config["MAX_TRANSLATE_CHARS"],
    )


@bp.post("/translate")
@login_required
def submit_translate():
    rate_limit("translate", identity=f"user:{g.user['id']}")
    try:
        params = parse_translate_options(
            request.form,
            current_app.config["MAX_TRANSLATE_CHARS"],
            current_app.config["TRANSLATE_PAIRS"],
        )
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("web.translate_page"))

    pair = f"{params['source']}-{params['target']}"
    if pair not in _translate_capabilities()["pairs"]:
        flash(f"Translation model {pair} is not installed.", "error")
        return redirect(url_for("web.translate_page"))

    job_id = create_job(g.user["id"], "translate", params)
    if not enqueue_or_fail(job_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


# ---------------------------------------------------------------------------
# AI (Groq cloud)
# ---------------------------------------------------------------------------


def _ai_enabled_for_user() -> bool:
    return bool(g.user["ai_enabled"])


@bp.route("/ai/settings", methods=["GET", "POST"])
@login_required
def ai_settings():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))

    if request.method == "POST":
        rate_limit("ai_settings", identity=f"user:{g.user['id']}")
        enabled = request.form.get("ai_enabled") == "1"
        db = get_db()
        db.execute(
            "UPDATE users SET ai_enabled = ? WHERE id = ?",
            (int(enabled), g.user["id"]),
        )
        db.commit()
        flash(
            "AI features are now " + ("enabled." if enabled else "disabled."),
            "success",
        )
        return redirect(url_for("web.ai_settings"))

    return render_template(
        "ai_settings.html",
        capabilities=ai_capabilities(current_app.config),
        enabled=bool(g.user["ai_enabled"]),
    )


@bp.get("/ai/text")
@login_required
def ai_text_page():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))
    return render_template(
        "ai_text.html",
        model=current_app.config["GROQ_TEXT_MODEL"],
        max_chars=current_app.config["MAX_AI_CHARS"],
    )


@bp.post("/ai/text")
@login_required
def submit_ai_text():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))

    rate_limit("ai_text", identity=f"user:{g.user['id']}")

    prompt = (request.form.get("prompt") or "").strip()
    model = request.form.get("model") or current_app.config["GROQ_TEXT_MODEL"]
    if not prompt:
        flash("Enter a prompt.", "error")
        return redirect(url_for("web.ai_text_page"))
    if len(prompt) > current_app.config["MAX_AI_CHARS"]:
        flash(
            f"Prompt exceeds {current_app.config['MAX_AI_CHARS']} characters.",
            "error",
        )
        return redirect(url_for("web.ai_text_page"))

    job_id = create_job(
        g.user["id"],
        "ai_text",
        {"prompt": prompt, "model": model},
    )
    if not enqueue_or_fail(job_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


@bp.get("/ai/stt")
@login_required
def ai_stt_page():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))
    return render_template(
        "ai_stt.html",
        model=current_app.config["GROQ_STT_MODEL"],
        max_upload_mb=current_app.config["MAX_UPLOAD_BYTES"] // (1024 * 1024),
    )


@bp.post("/ai/stt")
@login_required
def submit_ai_stt():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))

    rate_limit("ai_stt", identity=f"user:{g.user['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        flash("Choose an audio file to transcribe.", "error")
        return redirect(url_for("web.ai_stt_page"))

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        flash("Audio file exceeds the upload limit.", "error")
        return redirect(url_for("web.ai_stt_page"))
    if not data:
        flash("The uploaded file is empty.", "error")
        return redirect(url_for("web.ai_stt_page"))

    filename = f"{uuid.uuid4().hex}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    language = request.form.get("language") or None
    model = request.form.get("model") or current_app.config["GROQ_STT_MODEL"]

    try:
        job_id = create_job(
            g.user["id"],
            "ai_stt",
            {"model": model, "language": language},
            input_path=str(input_path),
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    if not enqueue_or_fail(job_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


@bp.get("/ai/vision")
@login_required
def ai_vision_page():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))
    return render_template(
        "ai_vision.html",
        model=current_app.config["GROQ_VISION_MODEL"],
        max_upload_mb=current_app.config["MAX_UPLOAD_BYTES"] // (1024 * 1024),
    )


@bp.post("/ai/vision")
@login_required
def submit_ai_vision():
    if not ai_enabled():
        flash("AI features are disabled on this server.", "error")
        return redirect(url_for("web.index"))
    if not g.user["ai_enabled"]:
        flash("Enable AI features in your settings first.", "error")
        return redirect(url_for("web.ai_settings"))

    rate_limit("ai_vision", identity=f"user:{g.user['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        flash("Choose an image to analyze.", "error")
        return redirect(url_for("web.ai_vision_page"))

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        flash("Image exceeds the upload limit.", "error")
        return redirect(url_for("web.ai_vision_page"))
    if not data:
        flash("The uploaded file is empty.", "error")
        return redirect(url_for("web.ai_vision_page"))

    image_format, extension = detect_image_type(data[:16])
    if image_format is None:
        flash("Only JPEG, PNG and WEBP images are accepted.", "error")
        return redirect(url_for("web.ai_vision_page"))

    filename = f"{uuid.uuid4().hex}{extension}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    prompt = request.form.get("prompt") or None
    model = request.form.get("model") or current_app.config["GROQ_VISION_MODEL"]

    try:
        job_id = create_job(
            g.user["id"],
            "ai_vision",
            {"model": model, "prompt": prompt},
            input_path=str(input_path),
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    if not enqueue_or_fail(job_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


# ---------------------------------------------------------------------------
# Profile & account security
# ---------------------------------------------------------------------------


@bp.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        rate_limit("password", identity=f"user:{g.user['id']}")
        current = request.form.get("current_password") or ""
        new = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""

        if not verify_password(g.user["password_hash"], current):
            flash("Current password is incorrect.", "error")
        elif new != confirm:
            flash("New passwords do not match.", "error")
        else:
            problem = validate_password(new)
            if problem:
                flash(problem, "error")
            else:
                db = get_db()
                db.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (hash_password(new), g.user["id"]),
                )
                db.commit()
                # Rotate the session after a credential change.
                session.clear()
                session["user_id"] = g.user["id"]
                session.permanent = True
                flash("Your password has been updated.", "success")
                return redirect(url_for("web.profile"))
        return redirect(url_for("web.profile"))

    db = get_db()
    active_tokens = db.execute(
        """
        SELECT COUNT(*) AS n FROM api_tokens
        WHERE user_id = ? AND revoked_at IS NULL
        """,
        (g.user["id"],),
    ).fetchone()["n"]
    return render_template(
        "profile.html",
        stats=job_stats(g.user["id"]),
        active_tokens=active_tokens,
    )


@bp.route("/account/edit", methods=["GET", "POST"])
@login_required
def account_edit():
    if request.method == "POST":
        rate_limit("account", identity=f"user:{g.user['id']}")
        name = (request.form.get("display_name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        error = None
        if len(name) > 80:
            error = "Display name must be 80 characters or fewer."
        elif not email or len(email) > MAX_EMAIL_LENGTH or not EMAIL_RE.match(email):
            error = "Enter a valid email address."

        if error is None:
            db = get_db()
            try:
                db.execute(
                    "UPDATE users SET display_name = ?, email = ? WHERE id = ?",
                    (name, email, g.user["id"]),
                )
                db.commit()
            except sqlite3.IntegrityError:
                error = "An account with that email already exists."
            else:
                flash("Your account details have been updated.", "success")
                return redirect(url_for("web.profile"))
        flash(error, "error")

    return render_template("account_edit.html")


# ---------------------------------------------------------------------------
# Submissions (create a SQLite job, push its id to Redis, return immediately)
# ---------------------------------------------------------------------------


@bp.post("/tts")
@login_required
def submit_tts():
    rate_limit("tts", identity=f"user:{g.user['id']}")

    text = (request.form.get("text") or "").strip()
    voice = request.form.get("voice") or "english"

    if not text:
        flash("Enter some text to synthesize.", "error")
        return redirect(url_for("web.index"))
    if len(text) > current_app.config["MAX_INPUT_CHARS"]:
        flash(
            f"Text exceeds {current_app.config['MAX_INPUT_CHARS']} characters.",
            "error",
        )
        return redirect(url_for("web.index"))
    if voice not in current_app.config["TTS_VOICES"]:
        abort(400)

    job_id = create_job(g.user["id"], "tts", {"text": text, "voice": voice})
    if not enqueue_or_fail(job_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


@bp.post("/jobs/<job_id>/regenerate")
@login_required
def regenerate_tts(job_id: str):
    """Re-synthesize an existing TTS job with a different voice."""
    job = get_owned_job(job_id, g.user["id"])
    if job is None or job["kind"] != "tts":
        abort(404)

    rate_limit("tts", identity=f"user:{g.user['id']}")
    text = job_params(job).get("text") or ""
    if not text or len(text) > current_app.config["MAX_INPUT_CHARS"]:
        abort(400)

    voice = request.form.get("voice") or ""
    if voice not in current_app.config["TTS_VOICES"]:
        abort(400)

    params = {"text": text, "voice": voice, "regenerated_from": job_id}
    new_id = create_job(g.user["id"], "tts", params)
    if not enqueue_or_fail(new_id):
        flash("The job queue is unavailable. Try again shortly.", "error")
    else:
        flash(f"Regenerating with the {voice} voice.", "success")
    return redirect(url_for("web.job_detail", job_id=new_id))


@bp.post("/compress")
@login_required
def submit_compress():
    rate_limit("compress", identity=f"user:{g.user['id']}")

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _compress_failure("Choose an image to compress.")

    max_bytes = current_app.config["MAX_UPLOAD_BYTES"]
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        return _compress_failure("Image exceeds the upload limit.", 413)
    if not data:
        return _compress_failure("The uploaded file is empty.")

    image_format, extension = detect_image_type(data[:16])
    if image_format is None:
        return _compress_failure("Only JPEG, PNG and WEBP images are accepted.")

    try:
        options = parse_compress_options(request.form)
    except ValueError as exc:
        return _compress_failure(str(exc))

    filename = f"{uuid.uuid4().hex}{extension}"
    input_path = Path(current_app.config["STORAGE_DIR"]) / filename
    input_path.write_bytes(data)

    try:
        job_id = create_job(
            g.user["id"],
            "compress",
            {"original_name": os.path.basename(upload.filename)[:100], **options},
            input_path=str(input_path),
        )
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    queued = enqueue_or_fail(job_id)
    if _wants_json():
        if not queued:
            return (
                jsonify(
                    error="The job queue is unavailable. Try again shortly.",
                    job_id=job_id,
                ),
                503,
            )
        return (
            jsonify(
                job_id=job_id,
                status="queued",
                status_url=url_for("web.job_status", job_id=job_id),
                job_url=url_for("web.job_detail", job_id=job_id),
            ),
            202,
        )

    if not queued:
        flash("The job queue is unavailable. Try again shortly.", "error")
    return redirect(url_for("web.job_detail", job_id=job_id))


# ---------------------------------------------------------------------------
# Job pages (always owner-scoped)
# ---------------------------------------------------------------------------


def _int_arg(name: str, default: int) -> int:
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@bp.get("/jobs")
@login_required
def jobs_page():
    result = query_jobs(
        g.user["id"],
        q=request.args.get("q", ""),
        kind=request.args.get("kind", ""),
        status=request.args.get("status", ""),
        source=request.args.get("source", ""),
        sort=request.args.get("sort", "created_at"),
        order=request.args.get("order", "desc"),
        page=_int_arg("page", 1),
        per_page=_int_arg("per_page", 15),
    )

    def jobs_url(**overrides):
        params = {
            "q": result["q"],
            "kind": result["kind"],
            "status": result["status"],
            "source": result["source"],
            "sort": result["sort"],
            "order": result["order"],
            "per_page": result["per_page"],
            "page": result["page"],
        }
        params.update(overrides)
        cleaned = {k: v for k, v in params.items() if v not in ("", None)}
        return url_for("web.jobs_page", **cleaned)

    return render_template(
        "jobs.html",
        result=result,
        jobs=result["items"],
        kinds=JOB_KINDS,
        statuses=JOB_STATUSES,
        sources=JOB_SOURCES,
        jobs_url=jobs_url,
    )


@bp.get("/jobs/<job_id>")
@login_required
def job_detail(job_id: str):
    job = get_owned_job(job_id, g.user["id"])
    if job is None:
        abort(404)
    params = job_params(job)
    regen_voices = None
    if job["kind"] == "tts":
        voices = sorted(current_app.config["TTS_VOICES"])
        current_voice = params.get("voice")
        regen_voices = (
            [voice for voice in voices if voice != current_voice]
            + [voice for voice in voices if voice == current_voice]
        )
    return render_template(
        "job.html",
        job=job,
        params=params,
        comparison=image_comparison(job),
        regen_voices=regen_voices,
    )


@bp.get("/jobs/<job_id>/status.json")
@login_required
def job_status(job_id: str):
    """Small JSON endpoint used by the AJAX uploader to poll a job."""
    job = get_owned_job(job_id, g.user["id"])
    if job is None:
        abort(404)
    return jsonify(build_web_job_payload(job))


def _completed_job_or_404(job_id: str):
    job = get_owned_job(job_id, g.user["id"])
    if (
        job is None
        or job["status"] != "completed"
        or not job["output_path"]
        or not os.path.isfile(job["output_path"])
    ):
        abort(404)
    return job


@bp.get("/jobs/<job_id>/download")
@login_required
def download_job(job_id: str):
    job = get_owned_job(job_id, g.user["id"])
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
    if (not job["output_path"] or not os.path.isfile(job["output_path"])):
        abort(404)
    return send_file(
        job["output_path"],
        mimetype=job["output_mime"] or "application/octet-stream",
        as_attachment=True,
        download_name=job["output_name"] or os.path.basename(job["output_path"]),
    )


@bp.get("/jobs/<job_id>/original")
@login_required
def original_job(job_id: str):
    """Inline preview of the uploaded source image (owner-scoped)."""
    job = get_owned_job(job_id, g.user["id"])
    if (
        job is None
        or job["kind"] != "compress"
        or not job["input_path"]
        or not os.path.isfile(job["input_path"])
    ):
        abort(404)
    mime = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(os.path.splitext(job["input_path"])[1].lower(), "application/octet-stream")
    return send_file(
        job["input_path"],
        mimetype=mime,
        as_attachment=False,
        download_name=os.path.basename(job["input_path"]),
    )


@bp.get("/jobs/<job_id>/media")
@login_required
def media_job(job_id: str):
    """Inline variant of the download route so <audio> can play it."""
    job = _completed_job_or_404(job_id)
    return send_file(
        job["output_path"],
        mimetype=job["output_mime"] or "application/octet-stream",
        as_attachment=False,
        download_name=job["output_name"] or os.path.basename(job["output_path"]),
    )


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


@bp.get("/admin")
@admin_required
def admin():
    users = get_db().execute(
        """
        SELECT id, email, role, is_dev_allowed, webhook_enabled, created_at
        FROM users ORDER BY created_at
        """
    ).fetchall()
    return render_template(
        "admin.html", users=users, registration_allowed=registration_allowed()
    )


@bp.post("/admin/registration")
@admin_required
def admin_registration():
    value = "1" if request.form.get("allow") == "1" else "0"
    db = get_db()
    db.execute(
        """
        INSERT INTO settings (key, value) VALUES ('allow_registration', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (value,),
    )
    db.commit()
    flash(
        "Registration is now " + ("open." if value == "1" else "closed."),
        "success",
    )
    return redirect(url_for("web.admin"))


@bp.post("/admin/ai")
@admin_required
def admin_ai():
    value = "1" if request.form.get("allow") == "1" else "0"
    db = get_db()
    db.execute(
        """
        INSERT INTO settings (key, value) VALUES ('ai_enabled', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (value,),
    )
    db.commit()
    flash(
        "AI features are now " + ("enabled." if value == "1" else "disabled."),
        "success",
    )
    return redirect(url_for("web.admin"))


@bp.post("/admin/users/<int:user_id>/dev-access")
@admin_required
def admin_dev_access(user_id: int):
    allowed = 1 if request.form.get("allowed") == "1" else 0
    db = get_db()
    db.execute("UPDATE users SET is_dev_allowed = ? WHERE id = ?", (allowed, user_id))
    db.commit()
    flash("Developer access updated.", "success")
    return redirect(url_for("web.admin"))


@bp.post("/admin/users/<int:user_id>/webhook-access")
@admin_required
def admin_webhook_access(user_id: int):
    allowed = 1 if request.form.get("allowed") == "1" else 0
    db = get_db()
    db.execute("UPDATE users SET webhook_enabled = ? WHERE id = ?", (allowed, user_id))
    db.commit()
    flash("Webhook access updated.", "success")
    return redirect(url_for("web.admin"))


@bp.post("/admin/users/<int:user_id>/ai-access")
@admin_required
def admin_user_ai(user_id: int):
    allowed = 1 if request.form.get("allowed") == "1" else 0
    db = get_db()
    db.execute("UPDATE users SET ai_enabled = ? WHERE id = ?", (allowed, user_id))
    db.commit()
    flash("AI access updated.", "success")
    return redirect(url_for("web.admin"))
