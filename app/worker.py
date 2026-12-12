"""Background worker: consumes job ids from Redis and updates SQLite."""

import logging
import signal
import threading
import time

from flask import current_app

from .cleanup import cleanup_expired_files
from .db import get_db
from .jobs import job_params, utcnow
from .processing import (
    PermanentProcessingError,
    TransientProcessingError,
    ai_image_recognize,
    ai_speech_to_text,
    ai_text_generate,
    compress_image,
    synthesize_tts,
    translate_text,
)
from .queue import dequeue_job, enqueue_job
from .realtime import publish_job_update
from .webhooks import deliver_job_webhook


class JobTimeoutError(Exception):
    pass


def _run_with_timeout(function, timeout: int):
    """Run ``function`` in a daemon thread and give up after ``timeout`` seconds.

    Python threads cannot be killed; on timeout the job is marked failed and
    the leftover thread is left to finish (its output is cleaned up by TTL).
    """
    outcome: dict = {}

    def target():
        try:
            outcome["value"] = function()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise JobTimeoutError(f"Job exceeded its {timeout}s time limit")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def process_job(job_id: str, app=None) -> bool:
    """Execute one job. Returns True when it completed successfully."""
    app = app or current_app._get_current_object()
    with app.app_context():
        db = get_db()
        job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None or job["status"] != "queued":
            return False

        now = utcnow()
        claimed = db.execute(
            """
            UPDATE jobs
            SET status = 'processing', attempts = attempts + 1,
                started_at = ?, updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, job_id),
        )
        db.commit()
        if claimed.rowcount != 1:
            return False

        publish_job_update(job_id, "processing")
        attempts = job["attempts"] + 1
        params = job_params(job)
        output_text = None

        try:
            if job["kind"] == "tts":
                output_path, mime, name = _run_with_timeout(
                    lambda: synthesize_tts(
                        params.get("text", ""),
                        params.get("voice", "english"),
                        app.config["TTS_VOICES"],
                        app.config["STORAGE_DIR"],
                        job_id,
                        app.config["TTS_TIMEOUT"],
                    ),
                    app.config["TTS_TIMEOUT"] + 5,
                )
            elif job["kind"] == "compress":
                output_path, mime, name = _run_with_timeout(
                    lambda: compress_image(
                        job["input_path"],
                        app.config["STORAGE_DIR"],
                        job_id,
                        app.config["MAX_IMAGE_PIXELS"],
                        options=params,
                    ),
                    app.config["COMPRESS_TIMEOUT"],
                )
            elif job["kind"] == "translate":
                output_text = _run_with_timeout(
                    lambda: translate_text(
                        params.get("text", ""),
                        params.get("source", ""),
                        params.get("target", ""),
                        app.config["TRANSLATE_PAIRS"],
                    ),
                    app.config["TRANSLATE_TIMEOUT"],
                )
                output_path, mime, name = None, None, None
            elif job["kind"] == "ai_text":
                output_text = _run_with_timeout(
                    lambda: ai_text_generate(
                        app.config,
                        params.get("prompt", ""),
                        model=params.get("model"),
                        max_tokens=int(params.get("max_tokens", 1024)),
                    ),
                    app.config["AI_TIMEOUT"],
                )
                output_path, mime, name = None, None, None
            elif job["kind"] == "ai_stt":
                output_text = _run_with_timeout(
                    lambda: ai_speech_to_text(
                        app.config,
                        job["input_path"],
                        model=params.get("model"),
                        language=params.get("language"),
                    ),
                    app.config["AI_TIMEOUT"],
                )
                output_path, mime, name = None, None, None
            elif job["kind"] == "ai_vision":
                output_text = _run_with_timeout(
                    lambda: ai_image_recognize(
                        app.config,
                        job["input_path"],
                        model=params.get("model"),
                        prompt=params.get("prompt"),
                    ),
                    app.config["AI_TIMEOUT"],
                )
                output_path, mime, name = None, None, None
            else:
                raise PermanentProcessingError("Unknown job type")

            finished = utcnow()
            db.execute(
                """
                UPDATE jobs
                SET status = 'completed', output_path = ?, output_mime = ?,
                    output_name = ?, output_text = ?, error = NULL,
                    finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(output_path) if output_path else None,
                    mime, name, output_text, finished, finished, job_id,
                ),
            )
            db.commit()
            publish_job_update(job_id, "completed")
            updated_job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            deliver_job_webhook(updated_job, app=app)
            app.logger.info("Job %s completed (%s)", job_id, job["kind"])
            return True

        except Exception as exc:  # noqa: BLE001 - any failure must be recorded
            app.logger.exception("Job %s failed", job_id)
            message = (str(exc) or exc.__class__.__name__)[:500]
            retryable = (
                isinstance(exc, TransientProcessingError)
                and not isinstance(exc, PermanentProcessingError)
                and attempts < app.config["JOB_MAX_ATTEMPTS"]
            )
            if retryable:
                db.execute(
                    """
                    UPDATE jobs SET status = 'queued', error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (message, utcnow(), job_id),
                )
                db.commit()
                try:
                    enqueue_job(job_id)
                except Exception:  # noqa: BLE001
                    app.logger.exception("Could not re-enqueue job %s", job_id)
                    db.execute(
                        """
                        UPDATE jobs SET status = 'failed', finished_at = ?,
                                        updated_at = ?
                        WHERE id = ?
                        """,
                        (utcnow(), utcnow(), job_id),
                    )
                    db.commit()
                    publish_job_update(job_id, "failed")
                    updated_job = db.execute(
                        "SELECT * FROM jobs WHERE id = ?", (job_id,)
                    ).fetchone()
                    deliver_job_webhook(updated_job, app=app)
                else:
                    publish_job_update(job_id, "queued")
            else:
                finished = utcnow()
                db.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', error = ?, finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (message, finished, finished, job_id),
                )
                db.commit()
                publish_job_update(job_id, "failed")
                updated_job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                deliver_job_webhook(updated_job, app=app)
            return False


def _worker_loop(app, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            with app.app_context():
                job_id = dequeue_job(timeout=5)
        except Exception:  # noqa: BLE001 - queue hiccup must not kill the worker
            app.logger.exception("Queue unavailable; retrying in 5s")
            stop.wait(5)
            continue
        if job_id:
            try:
                process_job(job_id, app)
            except Exception:  # noqa: BLE001
                app.logger.exception("Unexpected error while processing %s", job_id)


def _cleanup_loop(app, stop: threading.Event) -> None:
    while not stop.wait(3600):
        try:
            with app.app_context():
                removed = cleanup_expired_files()
            if removed:
                app.logger.info("Cleanup removed %s expired file(s)", removed)
        except Exception:  # noqa: BLE001
            app.logger.exception("Scheduled cleanup failed")


def run_worker(concurrency: int | None = None) -> None:
    from . import create_app

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    app = create_app()
    concurrency = max(1, min(2, concurrency or app.config["WORKER_CONCURRENCY"]))
    stop = threading.Event()

    def handle_signal(_signum, _frame):
        stop.set()

    try:
        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)
    except ValueError:
        pass  # Not running in the main thread (tests).

    threads = [
        threading.Thread(
            target=_worker_loop, args=(app, stop), daemon=True, name=f"worker-{i}"
        )
        for i in range(concurrency)
    ]
    threads.append(
        threading.Thread(target=_cleanup_loop, args=(app, stop), daemon=True,
                         name="cleanup")
    )
    for thread in threads:
        thread.start()

    app.logger.info("Worker started (concurrency=%s)", concurrency)
    try:
        while not stop.is_set():
            time.sleep(1)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
