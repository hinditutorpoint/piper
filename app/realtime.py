"""Real-time job updates via Redis Pub/Sub and authenticated WebSockets."""

import json
import os
import time
from urllib.parse import urlparse

from flask import current_app, request, url_for
from flask_sock import Sock
from redis.exceptions import RedisError

from .auth import current_user
from .jobs import get_owned_job
from .queue import get_redis

sock = Sock()

TERMINAL_STATUSES = frozenset({"completed", "failed"})


def job_channel(job_id: str) -> str:
    return f"piper:job_updates:{job_id}"


def publish_job_update(job_id: str, status: str) -> None:
    """Publish a lightweight status notification to Redis Pub/Sub."""
    try:
        get_redis().publish(
            job_channel(job_id),
            json.dumps({"id": job_id, "status": status}),
        )
    except RedisError:
        current_app.logger.warning("Failed to publish update for job %s", job_id)


def image_comparison(job) -> dict | None:
    """Before/after size details for a completed compression job."""
    if (
        job["kind"] != "compress"
        or job["status"] != "completed"
        or not job["input_path"]
        or not job["output_path"]
        or not os.path.isfile(job["input_path"])
        or not os.path.isfile(job["output_path"])
    ):
        return None
    before = os.path.getsize(job["input_path"])
    after = os.path.getsize(job["output_path"])
    return {
        "before_bytes": before,
        "after_bytes": after,
        "saved_bytes": max(0, before - after),
        "percent": round((before - after) / before * 100) if before else 0,
        "original_url": url_for("web.original_job", job_id=job["id"]),
        "result_url": url_for("web.media_job", job_id=job["id"]),
    }


def build_web_job_payload(job) -> dict:
    """Serialize a job row for Web UI polling and WebSocket updates."""
    payload = {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "error": job["error"],
    }
    if job["status"] == "completed":
        payload["download_url"] = url_for("web.download_job", job_id=job["id"])
        if job["kind"] in ("translate", "ai_text", "ai_stt", "ai_vision"):
            payload["translated_text"] = job["output_text"] or ""
        else:
            payload["output_url"] = url_for("web.media_job", job_id=job["id"])
        comparison = image_comparison(job)
        if comparison:
            payload["comparison"] = comparison
    return payload


def is_valid_ws_origin() -> bool:
    """Reject Cross-Site WebSocket Hijacking (CSWSH) via Origin validation."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if current_app.config.get("PRODUCTION") and parsed.scheme != "https":
        return False
    return parsed.netloc.lower() == request.host.lower()


def handle_job_ws(ws, job_id: str) -> None:
    """Stream real-time status updates for a single owner-scoped job."""
    if not is_valid_ws_origin():
        ws.close(1008, "Invalid origin")
        return

    user = current_user()
    if user is None:
        ws.close(1008, "Unauthorized")
        return

    job = get_owned_job(job_id, user["id"])
    if job is None:
        ws.close(1008, "Not found")
        return

    last_status = job["status"]
    ws.send(json.dumps(build_web_job_payload(job)))
    if last_status in TERMINAL_STATUSES:
        ws.close(1000, "Completed")
        return

    pubsub = None
    try:
        pubsub = get_redis().pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(job_channel(job_id))
    except RedisError:
        pubsub = None

    last_db_check = time.monotonic()
    try:
        while ws.connected:
            # Check for client disconnect or ping/pong without blocking long.
            try:
                ws.receive(timeout=0.05)
            except (ConnectionError, OSError):
                # Client disconnected; stop listening.
                break
            except Exception:
                # Non-fatal (e.g. idle read timeout); keep the connection open
                # so pubsub updates can still be delivered.
                continue

            updated = False
            if pubsub is not None:
                try:
                    msg = pubsub.get_message(timeout=0.95)
                    if msg is not None:
                        updated = True
                except RedisError:
                    pubsub = None
            else:
                time.sleep(1.0)

            now = time.monotonic()
            if updated or (now - last_db_check) >= 2.5:
                last_db_check = now
                job = get_owned_job(job_id, user["id"])
                if job is None:
                    ws.close(1008, "Not found")
                    return
                if job["status"] != last_status or job["status"] in TERMINAL_STATUSES:
                    last_status = job["status"]
                    ws.send(json.dumps(build_web_job_payload(job)))
                    if last_status in TERMINAL_STATUSES:
                        ws.close(1000, "Completed")
                        return
    finally:
        if pubsub is not None:
            try:
                pubsub.unsubscribe()
                pubsub.close()
            except RedisError:
                pass


@sock.route("/ws/jobs/<job_id>")
def ws_job_status(ws, job_id: str):
    handle_job_ws(ws, job_id)
