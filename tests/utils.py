"""Shared helpers for the test suite."""

from app.db import get_db
from app.jobs import utcnow
from app.security import hash_password
from app.tokens import create_api_token

PASSWORD = "correct-horse-9"


def create_user(app, email, password=PASSWORD, role="user", dev=False):
    with app.app_context():
        db = get_db()
        cursor = db.execute(
            """
            INSERT INTO users (email, password_hash, role, is_dev_allowed, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (email, hash_password(password), role, int(dev), utcnow()),
        )
        db.commit()
        return cursor.lastrowid


def issue_token(app, user_id, name="test token"):
    with app.app_context():
        return create_api_token(user_id, name)


def api_headers(raw_token):
    return {"Authorization": f"Bearer {raw_token}"}


def get_csrf(client, path="/login"):
    client.get(path)
    with client.session_transaction() as sess:
        return sess.get("_csrf")


def login(client, email, password=PASSWORD):
    csrf = get_csrf(client, "/login")
    return client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": csrf},
    )
