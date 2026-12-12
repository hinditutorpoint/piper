"""Smoke tests for the redesigned web UI templates."""

from app.db import get_db
from app.jobs import create_job
from app.security import verify_password
from tests.utils import PASSWORD, create_user, get_csrf, login


def _assert_clean_page(response, path):
    assert response.status_code == 200, path
    html = response.get_data(as_text=True)
    # Inline styles and the old framework are both absent.
    assert "style=" not in html
    assert "bulma" not in html
    assert "style.css" in html
    assert "Content-Security-Policy" in response.headers
    assert "Piper Studio" in html
    return html


def test_dashboard_and_tool_pages_render(app, client):
    user_id = create_user(app, "ui-admin@example.com", role="admin", dev=True)
    login(client, "ui-admin@example.com")

    for path in (
        "/", "/profile", "/account/edit", "/tokens", "/admin", "/tts", "/compress",
        "/translate",
    ):
        _assert_clean_page(client.get(path), path)

    admin_html = _assert_clean_page(client.get("/"), "admin dashboard")
    assert "Workspace control" in admin_html
    assert "All recent jobs" not in admin_html

    with app.app_context():
        job_id = create_job(user_id, "tts", {"text": "hello"})
    assert "All recent jobs" in _assert_clean_page(client.get("/"), "admin dashboard")
    _assert_clean_page(client.get(f"/jobs/{job_id}"), "job detail")


def test_dashboard_is_role_aware(app, client):
    create_user(app, "member@example.com")
    login(client, "member@example.com")
    html = _assert_clean_page(client.get("/"), "member dashboard")
    assert "Workspace control" not in html
    assert "New here?" in html


def test_account_edit_updates_name_and_email(app, client):
    create_user(app, "before@example.com")
    login(client, "before@example.com")
    html = _assert_clean_page(client.get("/account/edit"), "account edit")
    assert 'name="display_name"' in html

    csrf = get_csrf(client, "/account/edit")
    response = client.post(
        "/account/edit",
        data={
            "display_name": "Alex Morgan",
            "email": "after@example.com",
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 302

    with app.app_context():
        row = get_db().execute(
            "SELECT email, display_name FROM users WHERE email = ?",
            ("after@example.com",),
        ).fetchone()
    assert row["display_name"] == "Alex Morgan"

    html = _assert_clean_page(client.get("/"), "updated dashboard")
    assert "Alex Morgan" in html


def test_profile_menu_and_password_change(app, client):
    create_user(app, "profile@example.com")
    login(client, "profile@example.com")

    html = _assert_clean_page(client.get("/profile"), "/profile")
    assert "user-menu" in html
    assert "Change password" in html

    csrf = get_csrf(client, "/profile")
    response = client.post(
        "/profile",
        data={
            "current_password": PASSWORD,
            "new_password": "updated-passphrase-42",
            "confirm_password": "updated-passphrase-42",
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 302

    with app.app_context():
        row = get_db().execute(
            "SELECT password_hash FROM users WHERE email = ?",
            ("profile@example.com",),
        ).fetchone()
    assert verify_password(row["password_hash"], "updated-passphrase-42")
    assert not verify_password(row["password_hash"], PASSWORD)


def test_profile_rejects_wrong_current_password(app, client):
    create_user(app, "wrongpass@example.com")
    login(client, "wrongpass@example.com")
    csrf = get_csrf(client, "/profile")
    response = client.post(
        "/profile",
        data={
            "current_password": "not-the-password",
            "new_password": "updated-passphrase-42",
            "confirm_password": "updated-passphrase-42",
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 302
    with app.app_context():
        row = get_db().execute(
            "SELECT password_hash FROM users WHERE email = ?",
            ("wrongpass@example.com",),
        ).fetchone()
    assert verify_password(row["password_hash"], PASSWORD)


def test_auth_and_error_pages_render(app, client):
    for path in ("/login", "/register", "/this-page-does-not-exist"):
        response = client.get(path)
        html = response.get_data(as_text=True)
        assert "style=" not in html
        assert "bulma" not in html
        assert "style.css" in html
        assert "Content-Security-Policy" in response.headers
        assert html
