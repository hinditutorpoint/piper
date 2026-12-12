"""Tests for Argos Translate (web UI + API) and TTS regenerate."""

from app.jobs import create_job
from tests.utils import api_headers, create_user, get_csrf, issue_token, login


def test_translate_page_renders_gracefully(app, client):
    """When no Argos models are installed, the page still renders (200)."""
    create_user(app, "translate@example.com", dev=True)
    login(client, "translate@example.com")

    response = client.get("/translate")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Translation" in html
    assert "style.css" in html
    assert "bulma" not in html


def test_translate_api_requires_valid_pair(app, client):
    """Translation requests must use an allowed source/target pair."""
    user_id = create_user(app, "translate-api@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    # en-hi IS installed, so this succeeds (queued).
    response = client.post(
        "/api/v1/translate",
        headers=api_headers(raw_token),
        json={"input": "hello", "source": "en", "target": "hi"},
    )
    assert response.status_code == 202

    # An uninstalled pair is rejected.
    response = client.post(
        "/api/v1/translate",
        headers=api_headers(raw_token),
        json={"input": "hello", "source": "en", "target": "de"},
    )
    assert response.status_code == 400
    assert "not installed" in response.get_json()["error"]


def test_translate_api_rejects_bad_input(app, client):
    user_id = create_user(app, "translate-bad@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = client.post(
        "/api/v1/translate",
        headers=api_headers(raw_token),
        json={"input": "", "source": "en", "target": "hi"},
    )
    assert response.status_code == 400
    assert "cannot be empty" in response.get_json()["error"]


def test_translate_web_submits_job(app, client):
    """Submitting translation via web creates a queued job."""
    create_user(app, "translate-web@example.com", dev=True)
    login(client, "translate-web@example.com")
    csrf = get_csrf(client, "/translate")

    response = client.post(
        "/translate",
        data={
            "csrf_token": csrf,
            "source": "en",
            "target": "hi",
            "input": "Hello world.",
        },
        content_type="multipart/form-data",
    )
    # The en-hi model is installed, so submission creates a job and redirects
    # to the job page.
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/jobs/")


def test_regenerate_tts_creates_new_job(app, client):
    """Regenerating a TTS job creates a new job with a different voice."""
    user_id = create_user(app, "regenerate@example.com", dev=True)
    login(client, "regenerate@example.com")

    with app.app_context():
        original_id = create_job(
            user_id, "tts", {"text": "Hello again.", "voice": "english"}
        )

    csrf = get_csrf(client, "/")
    response = client.post(
        f"/jobs/{original_id}/regenerate",
        data={"csrf_token": csrf, "voice": "hindi-priyamvada"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    new_id = response.headers["Location"].rsplit("/", 1)[-1]

    # The original job still exists; the new one points to it as source.
    with app.app_context():
        from app.db import get_db

        original = get_db().execute(
            "SELECT * FROM jobs WHERE id = ?", (original_id,)
        ).fetchone()
        new = get_db().execute(
            "SELECT * FROM jobs WHERE id = ?", (new_id,)
        ).fetchone()
    assert original is not None
    assert new is not None
    assert new["kind"] == "tts"
    import json

    new_params = json.loads(new["params"])
    assert new_params["voice"] == "hindi-priyamvada"
    assert new_params["regenerated_from"] == original_id


def test_regenerate_rejects_unknown_voice(app, client):
    user_id = create_user(app, "regenerate-bad@example.com", dev=True)
    login(client, "regenerate-bad@example.com")

    with app.app_context():
        job_id = create_job(
            user_id, "tts", {"text": "Hello again.", "voice": "english"}
        )

    csrf = get_csrf(client, "/")
    response = client.post(
        f"/jobs/{job_id}/regenerate",
        data={"csrf_token": csrf, "voice": "not-a-voice"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400


def test_regenerate_only_for_tts_jobs(app, client):
    user_id = create_user(app, "regenerate-compress@example.com", dev=True)
    login(client, "regenerate-compress@example.com")

    with app.app_context():
        job_id = create_job(user_id, "compress", {})

    csrf = get_csrf(client, "/")
    response = client.post(
        f"/jobs/{job_id}/regenerate",
        data={"csrf_token": csrf, "voice": "english"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 404


def test_translate_job_page_shows_result(app, client):
    """A completed translate job page shows the translated text."""
    user_id = create_user(app, "translate-job@example.com", dev=True)
    login(client, "translate-job@example.com")

    with app.app_context():
        job_id = create_job(
            user_id,
            "translate",
            {"source": "en", "target": "hi", "text": "Hello"},
        )
        from app.db import get_db

        get_db().execute(
            "UPDATE jobs SET status = 'completed', output_text = 'नमस्ते' WHERE id = ?",
            (job_id,),
        )
        get_db().commit()

    response = client.get(f"/jobs/{job_id}")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "नमस्ते" in html


def test_translate_api_download_returns_text(app, client):
    """Downloading a completed translate job returns the text as a file."""
    user_id = create_user(app, "translate-download@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    with app.app_context():
        from app.db import get_db

        job_id = create_job(
            user_id,
            "translate",
            {"source": "en", "target": "hi", "text": "Hello"},
        )
        get_db().execute(
            "UPDATE jobs SET status = 'completed', output_text = 'नमस्ते' WHERE id = ?",
            (job_id,),
        )
        get_db().commit()

    response = client.get(
        f"/api/v1/jobs/{job_id}/download", headers=api_headers(raw_token)
    )
    assert response.status_code == 200
    assert response.data.strip().endswith("नमस्ते".encode())


def test_translate_job_status_includes_text(app, client):
    """The translate job status JSON includes translated_text."""
    user_id = create_user(app, "translate-status@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    with app.app_context():
        from app.db import get_db

        job_id = create_job(
            user_id,
            "translate",
            {"source": "en", "target": "hi", "text": "Hello"},
        )
        get_db().execute(
            "UPDATE jobs SET status = 'completed', output_text = 'नमस्ते' WHERE id = ?",
            (job_id,),
        )
        get_db().commit()

    response = client.get(
        f"/api/v1/jobs/{job_id}", headers=api_headers(raw_token)
    )
    payload = response.get_json()
    assert payload["kind"] == "translate"
    assert payload["translated_text"] == "नमस्ते"


def test_models_endpoint_exposes_translate(app, client):
    """The /api/v1/models endpoint lists translate pairs and languages."""
    user_id = create_user(app, "models-translate@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = client.get("/api/v1/models", headers=api_headers(raw_token))
    assert response.status_code == 200
    payload = response.get_json()
    assert "translate_pairs" in payload
    assert "translate_languages" in payload
    assert "max_translate_chars" in payload
