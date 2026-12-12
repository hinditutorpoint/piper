import fakeredis
import pytest

from app import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    application = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DATA_DIR": str(tmp_path / "data"),
            "STORAGE_DIR": str(tmp_path / "data" / "storage"),
            "DATABASE": str(tmp_path / "data" / "app.db"),
            "ALLOW_REGISTRATION": True,
            "REDIS_CLIENT": fakeredis.FakeRedis(decode_responses=True),
            "ADMIN_EMAIL": None,
            "ADMIN_PASSWORD": None,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    yield application


@pytest.fixture
def client(app):
    return app.test_client()
