import json
from types import SimpleNamespace

import pytest

from app.db import get_db
from app.jobs import create_job
from app.realtime import handle_job_ws, is_valid_ws_origin
from app.webhooks import (
    sign_webhook_payload,
    validate_webhook_url,
)
from app.worker import process_job
from tests.utils import api_headers, create_user, get_csrf, issue_token, login


class _FakeWS:
    """Minimal in-memory WebSocket stand-in for testing ws_job_status."""

    def __init__(self, incoming=None):
        self.connected = True
        self.sent = []
        self.closed = None
        self._incoming = list(incoming or [])

    def send(self, data):
        self.sent.append(data)

    def receive(self, timeout=None):
        if self._incoming:
            return self._incoming.pop(0)
        return None

    def close(self, reason=1000, message=""):
        self.closed = (reason, message)
        self.connected = False


# ---------------------------------------------------------------------------
# WebSocket tests
# ---------------------------------------------------------------------------


def test_csp_allows_websocket_connections(client):
    resp = client.get("/login")
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "connect-src 'self' ws: wss:" in csp


def test_ws_rejects_unauthenticated_and_bad_origin(app):
    user_id = create_user(app, "ws-auth@example.com")
    with app.app_context():
        job_id = create_job(user_id, "tts", {"text": "hello", "voice": "english"})

    # Unauthenticated
    ws = _FakeWS()
    with app.test_request_context(f"/ws/jobs/{job_id}", headers={"Host": "localhost"}):
        handle_job_ws(ws, job_id)
    assert ws.closed == (1008, "Unauthorized")
    assert ws.sent == []

    # Cross-site origin rejected
    ws_bad_origin = _FakeWS()
    with app.test_request_context(
        f"/ws/jobs/{job_id}",
        headers={"Host": "localhost", "Origin": "https://evil.example.com"},
    ):
        assert is_valid_ws_origin() is False
        handle_job_ws(ws_bad_origin, job_id)
    assert ws_bad_origin.closed == (1008, "Invalid origin")

    # Production requires https origin
    app.config["PRODUCTION"] = True
    try:
        with app.test_request_context(
            f"/ws/jobs/{job_id}",
            headers={"Host": "localhost", "Origin": "http://localhost"},
        ):
            assert is_valid_ws_origin() is False
    finally:
        app.config["PRODUCTION"] = False


def test_ws_idor_prevents_accessing_other_users_job(app):
    owner_id = create_user(app, "ws-owner@example.com")
    other_id = create_user(app, "ws-other@example.com")
    with app.app_context():
        job_id = create_job(owner_id, "tts", {"text": "secret", "voice": "english"})

    ws = _FakeWS()
    with app.test_request_context(
        f"/ws/jobs/{job_id}",
        headers={"Host": "localhost", "Origin": "http://localhost"},
    ):
        from flask import session

        session["user_id"] = other_id
        handle_job_ws(ws, job_id)

    assert ws.closed == (1008, "Not found")
    assert ws.sent == []


def test_ws_streams_initial_and_pubsub_updates(app):
    user_id = create_user(app, "ws-live@example.com")
    with app.app_context():
        job_id = create_job(user_id, "translate", {"text": "hi", "source": "en", "target": "hi"})
        # Mark completed in DB, then verify WS sends initial completed payload and closes cleanly.
        db = get_db()
        db.execute(
            "UPDATE jobs SET status = 'completed', output_text = 'नमस्ते' WHERE id = ?",
            (job_id,),
        )
        db.commit()

    ws = _FakeWS()
    with app.test_request_context(
        f"/ws/jobs/{job_id}",
        headers={"Host": "localhost", "Origin": "http://localhost"},
    ):
        from flask import session

        session["user_id"] = user_id
        handle_job_ws(ws, job_id)

    assert ws.closed == (1000, "Completed")
    assert len(ws.sent) == 1
    payload = json.loads(ws.sent[0])
    assert payload["id"] == job_id
    assert payload["status"] == "completed"
    assert payload["translated_text"] == "नमस्ते"
    assert payload["download_url"].endswith(f"/jobs/{job_id}/download")


def test_worker_publishes_redis_updates(app, monkeypatch):
    user_id = create_user(app, "ws-pub@example.com")
    with app.app_context():
        job_id = create_job(user_id, "translate", {"text": "hello", "source": "en", "target": "hi"})
        pubsub = app.config["REDIS_CLIENT"].pubsub()
        pubsub.subscribe(f"piper:job_updates:{job_id}")
        # Drain the initial subscribe confirmation
        pubsub.get_message(timeout=0.05)

        monkeypatch.setattr("app.worker.translate_text", lambda *a, **kw: "नमस्ते")
        assert process_job(job_id, app) is True

        messages = []
        while True:
            msg = pubsub.get_message(timeout=0.05)
            if msg is None:
                break
            if msg.get("type") == "message":
                messages.append(json.loads(msg["data"]))
        pubsub.close()

    assert [m["status"] for m in messages] == ["processing", "completed"]


# ---------------------------------------------------------------------------
# Webhook permission, SSRF validation & signed delivery tests
# ---------------------------------------------------------------------------


def test_webhook_routes_require_admin_permission(app, client):
    create_user(app, "nowebhook@example.com", dev=True)
    login(client, "nowebhook@example.com")

    assert client.get("/webhooks").status_code == 403
    csrf = get_csrf(client, "/profile")
    assert (
        client.post(
            "/webhooks",
            data={"webhook_url": "https://example.com/hook", "csrf_token": csrf},
        ).status_code
        == 403
    )
    assert (
        client.post("/webhooks/rotate-secret", data={"csrf_token": csrf}).status_code == 403
    )


def test_admin_can_grant_and_revoke_webhook_permission(app, client):
    create_user(app, "admin-wh@example.com", role="admin", dev=True)
    user_id = create_user(app, "dev-wh@example.com", dev=True)

    login(client, "admin-wh@example.com")
    csrf = get_csrf(client, "/admin")
    resp = client.post(
        f"/admin/users/{user_id}/webhook-access",
        data={"allowed": "1", "csrf_token": csrf},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    with app.app_context():
        row = get_db().execute(
            "SELECT webhook_enabled FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        assert row["webhook_enabled"] == 1

    # User can now configure webhook and gets a one-time signing secret
    client.post("/logout", data={"csrf_token": get_csrf(client, "/admin")})
    login(client, "dev-wh@example.com")
    assert client.get("/webhooks").status_code == 200
    csrf = get_csrf(client, "/webhooks")
    resp = client.post(
        "/webhooks",
        data={
            "webhook_url": "https://hooks.example.com/piper",
            "webhook_active": "1",
            "csrf_token": csrf,
        },
    )
    assert resp.status_code == 200
    assert b"whsec_" in resp.data


def test_webhook_ssrf_validation(app):
    with app.app_context():
        for bad_url in (
            "",
            "ftp://example.com/hook",
            "http://localhost/hook",
            "http://127.0.0.1:8080/hook",
            "http://169.254.169.254/latest/meta-data",
            "http://service.internal/hook",
        ):
            with pytest.raises(ValueError):
                validate_webhook_url(bad_url, allow_private=False)

        app.config["PRODUCTION"] = True
        try:
            with pytest.raises(ValueError):
                validate_webhook_url("http://example.com/hook", allow_private=False)
        finally:
            app.config["PRODUCTION"] = False


def test_webhook_delivered_only_for_api_jobs_when_enabled(app, client, monkeypatch):
    user_id = create_user(app, "wh-api@example.com", dev=True)
    with app.app_context():
        db = get_db()
        db.execute(
            """
            UPDATE users
            SET webhook_enabled = 1,
                webhook_url = 'https://receiver.example.com/hook',
                webhook_secret = 'whsec_test_secret_123',
                webhook_active = 1
            WHERE id = ?
            """,
            (user_id,),
        )
        db.commit()

    token = issue_token(app, user_id)
    monkeypatch.setattr("app.worker.translate_text", lambda *a, **kw: "hola")
    monkeypatch.setattr(
        "app.api.translate_capabilities",
        lambda _pairs: {"pairs": ["en-es"], "languages": ["en", "es"]},
    )

    delivered = []

    def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
        delivered.append(
            {
                "url": url,
                "data": data,
                "headers": headers,
                "allow_redirects": allow_redirects,
            }
        )
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.webhooks.requests.post", fake_post)

    # 1. API job triggers signed webhook
    resp = client.post(
        "/api/v1/translate",
        headers=api_headers(token),
        json={"text": "hello", "source": "en", "target": "es"},
    )
    assert resp.status_code == 202
    api_job_id = resp.get_json()["job_id"]
    assert process_job(api_job_id, app) is True

    assert len(delivered) == 1
    call = delivered[0]
    assert call["url"] == "https://receiver.example.com/hook"
    assert call["allow_redirects"] is False
    assert call["headers"]["X-Piper-Event"] == "job.completed"
    ts = call["headers"]["X-Piper-Timestamp"]
    expected_sig = sign_webhook_payload("whsec_test_secret_123", ts, call["data"])
    assert call["headers"]["X-Piper-Signature"] == expected_sig
    body = json.loads(call["data"].decode("utf-8"))
    assert body["event"] == "job.completed"
    assert body["job"]["id"] == api_job_id
    assert body["job"]["output_text"] == "hola"

    # 2. Web UI job does NOT trigger API webhook
    with app.app_context():
        web_job_id = create_job(
            user_id, "translate", {"text": "hello", "source": "en", "target": "es"}, source="web"
        )
    assert process_job(web_job_id, app) is True
    assert len(delivered) == 1

    # 3. Revoking admin webhook_enabled immediately stops webhook delivery
    with app.app_context():
        db = get_db()
        db.execute("UPDATE users SET webhook_enabled = 0 WHERE id = ?", (user_id,))
        db.commit()
    resp2 = client.post(
        "/api/v1/translate",
        headers=api_headers(token),
        json={"text": "world", "source": "en", "target": "es"},
    )
    assert resp2.status_code == 202
    assert process_job(resp2.get_json()["job_id"], app) is True
    assert len(delivered) == 1
