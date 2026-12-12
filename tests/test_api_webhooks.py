from app.db import get_db
from app.jobs import utcnow
from app.security import hash_password
from app.tokens import create_api_token


def _create_dev_user(app, email: str, *, webhook_enabled: int = 0) -> str:
    with app.app_context():
        db = get_db()
        cursor = db.execute(
            """
            INSERT INTO users (
                email, password_hash, role, is_dev_allowed, webhook_enabled, created_at
            )
            VALUES (?, ?, 'user', 1, ?, ?)
            """,
            (email, hash_password("StrongPass123!"), webhook_enabled, utcnow()),
        )
        db.commit()
        return create_api_token(cursor.lastrowid, "api-token")


def test_api_webhooks_requires_webhook_permission(app, client):
    token = _create_dev_user(app, "nowebhook@example.com", webhook_enabled=0)
    headers = {"Authorization": f"Bearer {token}"}

    assert client.get("/api/v1/webhooks", headers=headers).status_code == 403
    assert (
        client.post(
            "/api/v1/webhooks",
            headers=headers,
            json={"webhook_url": "https://example.com/hook"},
        ).status_code
        == 403
    )
    assert (
        client.post("/api/v1/webhooks/rotate-secret", headers=headers).status_code
        == 403
    )


def test_api_webhooks_register_get_and_rotate(app, client):
    token = _create_dev_user(app, "webhookdev@example.com", webhook_enabled=1)
    headers = {"Authorization": f"Bearer {token}"}

    bad = client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={"webhook_url": "ftp://example.com/hook"},
    )
    assert bad.status_code == 400

    created = client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={"webhook_url": "https://example.com/hook", "webhook_active": True},
    )
    assert created.status_code == 200
    body = created.get_json()
    assert body["webhook_url"] == "https://example.com/hook"
    assert body["webhook_active"] is True
    assert body["webhook_secret"].startswith("whsec_")
    assert body["secret_prefix"] == body["webhook_secret"][:12]

    fetched = client.get("/api/v1/webhooks", headers=headers)
    assert fetched.status_code == 200
    fetched_body = fetched.get_json()
    assert fetched_body["webhook_url"] == "https://example.com/hook"
    assert fetched_body["webhook_active"] is True
    assert fetched_body["secret_prefix"] == body["secret_prefix"]
    assert "webhook_secret" not in fetched_body

    rotated = client.post("/api/v1/webhooks/rotate-secret", headers=headers)
    assert rotated.status_code == 200
    rotated_body = rotated.get_json()
    assert rotated_body["webhook_secret"].startswith("whsec_")
    assert rotated_body["webhook_secret"] != body["webhook_secret"]
    assert rotated_body["secret_prefix"] == rotated_body["webhook_secret"][:12]
