from app.db import get_db
from app.jobs import create_job
from app.security import hash_password, verify_password
from tests.utils import (
    PASSWORD,
    api_headers,
    create_user,
    get_csrf,
    issue_token,
    login,
)


def test_workspace_renders_ajax_compress_ui(app, client):
    create_user(app, "ui@example.com")
    login(client, "ui@example.com")

    response = client.get("/compress")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'x-data="compressForm"' in html
    assert 'name="resize_mode"' in html
    assert 'name="keep_metadata"' in html
    assert "style.css" in html
    assert "vendor/axios.min.js" in html
    assert "vendor/alpine-csp.min.js" in html
    assert "compress.js" in html
    # The Alpine CSP build starts as soon as it executes, so the component
    # registration script must come first.
    assert html.index("compress.js") < html.index("vendor/alpine-csp.min.js")

    for asset in (
        "/static/style.css",
        "/static/vendor/axios.min.js",
        "/static/vendor/alpine-csp.min.js",
        "/static/compress.js",
        "/static/ui.js",
    ):
        assert client.get(asset).status_code == 200


def test_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_password_hashing_is_argon2id():
    hashed = hash_password("a-long-password")
    assert hashed.startswith("$argon2id$")
    assert verify_password(hashed, "a-long-password")
    assert not verify_password(hashed, "wrong-password")


def test_register_forbidden_when_disabled(app, client):
    app.config["ALLOW_REGISTRATION"] = False

    assert client.get("/register").status_code == 403

    csrf = get_csrf(client, "/login")
    response = client.post(
        "/register",
        data={"email": "new@example.com", "password": PASSWORD, "csrf_token": csrf},
    )
    assert response.status_code == 403


def test_register_creates_regular_user(app, client):
    csrf = get_csrf(client, "/register")
    response = client.post(
        "/register",
        data={"email": "new@example.com", "password": PASSWORD, "csrf_token": csrf},
    )
    assert response.status_code == 302

    with app.app_context():
        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?", ("new@example.com",)
        ).fetchone()
    assert user is not None
    assert user["role"] == "user"
    assert user["is_dev_allowed"] == 0


def test_registration_rejects_weak_password(app, client):
    csrf = get_csrf(client, "/register")
    response = client.post(
        "/register",
        data={"email": "weak@example.com", "password": "short", "csrf_token": csrf},
    )
    assert response.status_code == 200
    assert b"at least 10 characters" in response.data


def test_state_changing_form_requires_csrf(app, client):
    create_user(app, "csrf@example.com", dev=True)
    login(client, "csrf@example.com")

    response = client.post("/tts", data={"text": "hello", "voice": "english"})
    assert response.status_code == 400


def test_non_dev_user_cannot_create_tokens_or_call_api(app, client):
    user_id = create_user(app, "nodev@example.com", dev=False)
    login(client, "nodev@example.com")

    assert client.get("/tokens").status_code == 403

    csrf = get_csrf(client, "/")
    assert (
        client.post(
            "/tokens", data={"name": "blocked", "csrf_token": csrf}
        ).status_code
        == 403
    )

    # Even a token inserted out-of-band must be rejected for non-dev users.
    raw_token = issue_token(app, user_id)
    response = client.get("/api/v1/jobs/nope", headers=api_headers(raw_token))
    assert response.status_code == 403


def test_revoked_token_returns_401_immediately(app, client):
    user_id = create_user(app, "dev@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    with app.app_context():
        db = get_db()
        db.execute(
            "UPDATE api_tokens SET revoked_at = '2026-01-01T00:00:00+00:00'"
        )
        db.commit()

    response = client.get("/api/v1/jobs/nope", headers=api_headers(raw_token))
    assert response.status_code == 401


def test_unknown_token_returns_401(client):
    response = client.get(
        "/api/v1/jobs/nope", headers=api_headers("tts_live_" + "x" * 40)
    )
    assert response.status_code == 401


def test_user_a_cannot_read_or_download_user_b_job(app, client):
    owner_id = create_user(app, "owner@example.com", dev=True)
    create_user(app, "attacker@example.com", dev=True)

    with app.app_context():
        job_id = create_job(owner_id, "tts", {"text": "secret", "voice": "english"})

    attacker_token = issue_token(
        app,
        get_db_user_id(app, "attacker@example.com"),
    )
    assert (
        client.get(
            f"/api/v1/jobs/{job_id}", headers=api_headers(attacker_token)
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/jobs/{job_id}/download", headers=api_headers(attacker_token)
        ).status_code
        == 404
    )

    with app.app_context():
        compress_id = create_job(
            owner_id, "compress", {}, input_path="/nonexistent.jpg"
        )

    assert (
        client.get(
            f"/api/v1/jobs/{compress_id}/download",
            headers=api_headers(attacker_token),
        ).status_code
        == 404
    )

    login(client, "attacker@example.com")
    assert client.get(f"/jobs/{job_id}").status_code == 404
    assert client.get(f"/jobs/{job_id}/download").status_code == 404
    assert client.get(f"/jobs/{job_id}/original").status_code == 404
    assert client.get(f"/jobs/{compress_id}/original").status_code == 404


def test_security_headers(client):
    response = client.get("/login")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]


def test_login_errors_are_generic(app, client):
    create_user(app, "known@example.com")

    csrf = get_csrf(client, "/login")
    known = client.post(
        "/login",
        data={
            "email": "known@example.com",
            "password": "wrong-password",
            "csrf_token": csrf,
        },
    )

    csrf = get_csrf(client, "/login")
    missing = client.post(
        "/login",
        data={
            "email": "missing@example.com",
            "password": "wrong-password",
            "csrf_token": csrf,
        },
    )

    assert known.status_code == missing.status_code == 401
    assert b"Invalid credentials" in known.data
    assert b"Invalid credentials" in missing.data


def test_login_is_rate_limited(app, client):
    app.config["RATE_LIMITS"]["login"] = (2, 300)
    create_user(app, "rate@example.com")

    for _ in range(2):
        csrf = get_csrf(client, "/login")
        client.post(
            "/login",
            data={
                "email": "rate@example.com",
                "password": "wrong-password",
                "csrf_token": csrf,
            },
        )

    csrf = get_csrf(client, "/login")
    response = client.post(
        "/login",
        data={
            "email": "rate@example.com",
            "password": "wrong-password",
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 429


def get_db_user_id(app, email):
    with app.app_context():
        return get_db().execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()["id"]
