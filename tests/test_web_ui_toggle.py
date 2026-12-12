import fakeredis

from app import create_app
from app.db import get_db
from app.jobs import utcnow
from app.security import hash_password
from app.tokens import create_api_token


def test_web_ui_disabled_serves_api_and_health_only(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("WEB_UI", "false")

    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DATA_DIR": str(tmp_path / "data"),
            "STORAGE_DIR": str(tmp_path / "data" / "storage"),
            "DATABASE": str(tmp_path / "data" / "app.db"),
            "REDIS_CLIENT": fakeredis.FakeRedis(decode_responses=True),
            "ADMIN_EMAIL": None,
            "ADMIN_PASSWORD": None,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    assert app.config["WEB_UI"] is False

    client = app.test_client()

    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json() == {"status": "ok"}

    for path in ("/", "/login", "/register", "/tokens", "/webhooks"):
        resp = client.get(path)
        assert resp.status_code == 404
        assert resp.is_json

    unauth_api = client.get("/api/v1/models")
    assert unauth_api.status_code == 401
    assert unauth_api.is_json

    with app.app_context():
        db = get_db()
        cursor = db.execute(
            """
            INSERT INTO users (email, password_hash, role, is_dev_allowed, created_at)
            VALUES (?, ?, 'user', 1, ?)
            """,
            ("dev@example.com", hash_password("StrongPass123!"), utcnow()),
        )
        db.commit()
        token = create_api_token(cursor.lastrowid, "cli-token")

    auth_api = client.get(
        "/api/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    assert auth_api.status_code == 200
    assert auth_api.is_json
