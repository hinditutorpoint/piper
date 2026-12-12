import io
import os
import time
from pathlib import Path

from PIL import Image

from app.cleanup import cleanup_expired_files
from app.db import get_db
from app.jobs import create_job
from app.queue import DEQUEUE_TIMEOUT, QUEUE_KEY, SOCKET_TIMEOUT
from app.worker import process_job
from tests.utils import api_headers, create_user, get_csrf, issue_token, login


def make_image_buffer(image_format="PNG", size=(64, 64), color="red", exif=None):
    buffer = io.BytesIO()
    image = Image.new("RGB", size, color)
    if exif is None:
        image.save(buffer, image_format)
    else:
        image.save(buffer, image_format, exif=exif)
    buffer.seek(0)
    return buffer


def upload_image(client, raw_token, buffer, filename="test.png", **fields):
    return client.post(
        "/api/v1/compress",
        headers=api_headers(raw_token),
        data={"file": (buffer, filename), **fields},
        content_type="multipart/form-data",
    )


def fetch_job(app, job_id):
    with app.app_context():
        return get_db().execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()


def test_models_endpoint_lists_capabilities(app, client):
    user_id = create_user(app, "models@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    assert client.get("/api/v1/models").status_code == 401

    response = client.get("/api/v1/models", headers=api_headers(raw_token))
    assert response.status_code == 200
    payload = response.get_json()
    assert set(payload["tts_voices"]) == set(app.config["TTS_VOICES"])
    assert {"hindi-priyamvada", "hindi-rohan"} <= set(payload["tts_voices"])
    assert set(payload["image_formats"]) == {"JPEG", "PNG", "WEBP"}
    assert set(payload["output_formats"]) == {"original", "jpeg", "png", "webp"}
    assert payload["max_input_chars"] == app.config["MAX_INPUT_CHARS"]
    assert payload["max_upload_bytes"] == app.config["MAX_UPLOAD_BYTES"]


def test_redis_socket_timeout_exceeds_blocking_dequeue():
    # BRPOP blocks for DEQUEUE_TIMEOUT; a shorter socket timeout raises
    # TimeoutError on an idle queue and can lose a just-popped job.
    assert SOCKET_TIMEOUT > DEQUEUE_TIMEOUT


def test_compress_job_lifecycle(app, client):
    user_id = create_user(app, "image@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = upload_image(client, raw_token, make_image_buffer())
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    # The job id (and nothing else) was pushed to the Redis queue.
    assert app.config["REDIS_CLIENT"].lrange(QUEUE_KEY, 0, -1) == [job_id]

    with app.app_context():
        assert process_job(job_id) is True

    job = fetch_job(app, job_id)
    assert job["status"] == "completed"
    assert job["output_path"] and os.path.isfile(job["output_path"])
    with Image.open(job["output_path"]) as output:
        output.verify()

    status = client.get(f"/api/v1/jobs/{job_id}", headers=api_headers(raw_token))
    payload = status.get_json()
    assert payload["status"] == "completed"
    assert payload["download_url"]

    download = client.get(payload["download_url"], headers=api_headers(raw_token))
    assert download.status_code == 200
    assert download.data.startswith(b"\x89PNG")

    login(client, "image@example.com")
    detail = client.get(f"/jobs/{job_id}")
    assert detail.status_code == 200
    html = detail.get_data(as_text=True)
    assert "Before" in html and "After" in html
    original = client.get(f"/jobs/{job_id}/original")
    assert original.status_code == 200
    assert original.data.startswith(b"\x89PNG")


def test_compress_accepts_mpo_phone_jpeg(app, client):
    """MPO is what many phone cameras produce; it is a normal JPEG."""
    user_id = create_user(app, "mpo@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "green").save(buffer, "MPO")
    buffer.seek(0)

    response = upload_image(client, raw_token, buffer, filename="phone.jpg")
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    with app.app_context():
        assert process_job(job_id) is True

    job = fetch_job(app, job_id)
    assert job["status"] == "completed"
    assert job["output_mime"] == "image/jpeg"
    with Image.open(job["output_path"]) as output:
        assert output.format == "JPEG"


def test_compress_resizes_and_converts_format(app, client):
    user_id = create_user(app, "resize@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    buffer = io.BytesIO()
    Image.new("RGB", (128, 64), "blue").save(buffer, "PNG")
    buffer.seek(0)

    response = upload_image(
        client, raw_token, buffer, "wide.png",
        quality=50, max_width=32, max_height=32, output_format="jpeg",
    )
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    with app.app_context():
        assert process_job(job_id) is True

    job = fetch_job(app, job_id)
    assert job["status"] == "completed"
    assert job["output_mime"] == "image/jpeg"
    with Image.open(job["output_path"]) as output:
        assert output.format == "JPEG"
        assert output.size == (32, 16)  # aspect ratio preserved


def test_compress_cover_and_stretch_modes(app, client):
    user_id = create_user(app, "modes@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    for mode in ("cover", "stretch"):
        buffer = io.BytesIO()
        Image.new("RGB", (128, 64), "blue").save(buffer, "PNG")
        buffer.seek(0)
        response = upload_image(
            client, raw_token, buffer, "wide.png",
            resize_mode=mode, max_width=48, max_height=48,
        )
        assert response.status_code == 202
        job_id = response.get_json()["job_id"]
        with app.app_context():
            assert process_job(job_id) is True
        with Image.open(fetch_job(app, job_id)["output_path"]) as output:
            assert output.size == (48, 48)


def test_compress_grayscale_and_sharpen(app, client):
    user_id = create_user(app, "effects@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "purple").save(buffer, "PNG")
    buffer.seek(0)
    response = upload_image(
        client, raw_token, buffer, "color.png", grayscale="1", sharpen="1"
    )
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]
    with app.app_context():
        assert process_job(job_id) is True
    with Image.open(fetch_job(app, job_id)["output_path"]) as output:
        assert output.mode == "L"
        assert output.size == (64, 64)


def test_compress_metadata_is_stripped_unless_opted_in(app, client):
    user_id = create_user(app, "metadata@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    exif = Image.Exif()
    exif[0x0110] = "PiperTest"

    def upload(**fields):
        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), "red").save(buffer, "JPEG", exif=exif)
        buffer.seek(0)
        response = upload_image(client, raw_token, buffer, "photo.jpg", **fields)
        assert response.status_code == 202
        job_id = response.get_json()["job_id"]
        with app.app_context():
            assert process_job(job_id) is True
        with Image.open(fetch_job(app, job_id)["output_path"]) as output:
            return output.getexif().get(0x0110)

    assert upload() is None
    assert upload(keep_metadata="1") == "PiperTest"


def test_compress_rejects_invalid_options(app, client):
    user_id = create_user(app, "bad-options@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = upload_image(client, raw_token, make_image_buffer(), quality=0)
    assert response.status_code == 400
    assert "quality" in response.get_json()["error"]

    response = upload_image(
        client, raw_token, make_image_buffer(), output_format="bmp"
    )
    assert response.status_code == 400
    assert "output_format" in response.get_json()["error"]


def test_ajax_compress_returns_json_and_status(app, client):
    create_user(app, "ajax@example.com")
    login(client, "ajax@example.com")
    csrf = get_csrf(client, "/")

    response = client.post(
        "/compress",
        data={
            "csrf_token": csrf,
            "file": (make_image_buffer(), "pic.png"),
            "quality": "70",
            "max_width": "48",
            "output_format": "webp",
        },
        content_type="multipart/form-data",
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert response.status_code == 202
    payload = response.get_json()
    job_id = payload["job_id"]
    assert payload["status"] == "queued"
    assert payload["status_url"].endswith(f"/jobs/{job_id}/status.json")

    with app.app_context():
        assert process_job(job_id) is True

    status = client.get(f"/jobs/{job_id}/status.json")
    assert status.status_code == 200
    body = status.get_json()
    assert body["status"] == "completed"
    assert body["output_url"].endswith(f"/jobs/{job_id}/media")
    assert body["download_url"].endswith(f"/jobs/{job_id}/download")


def test_tts_job_lifecycle(app, client):
    user_id = create_user(app, "tts@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = client.post(
        "/api/v1/tts",
        headers=api_headers(raw_token),
        json={"input": "Hello from the test suite.", "voice": "english"},
    )
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    with app.app_context():
        assert process_job(job_id) is True

    job = fetch_job(app, job_id)
    assert job["status"] == "completed"
    assert job["output_mime"] == "audio/mpeg"

    with open(job["output_path"], "rb") as handle:
        audio = handle.read()
    assert len(audio) > 0
    assert audio[:3] == b"ID3" or audio[0] == 0xFF

    # The web UI serves the audio inline for the player and as an attachment
    # for the download button.
    login(client, "tts@example.com")
    media = client.get(f"/jobs/{job_id}/media")
    assert media.status_code == 200
    assert media.mimetype == "audio/mpeg"
    assert "attachment" not in media.headers.get("Content-Disposition", "")
    download = client.get(f"/jobs/{job_id}/download")
    assert download.status_code == 200
    assert "attachment" in download.headers.get("Content-Disposition", "")


def test_tts_rejects_bad_input(app, client):
    user_id = create_user(app, "tts-bad@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    too_long = client.post(
        "/api/v1/tts",
        headers=api_headers(raw_token),
        json={"input": "x" * 5001, "voice": "english"},
    )
    assert too_long.status_code == 413

    bad_voice = client.post(
        "/api/v1/tts",
        headers=api_headers(raw_token),
        json={"input": "hello", "voice": "../../etc/passwd"},
    )
    assert bad_voice.status_code == 400


def test_rejects_non_image_with_image_extension(app, client):
    user_id = create_user(app, "fake@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = upload_image(
        client, raw_token, io.BytesIO(b"definitely not an image"), "evil.jpg"
    )
    assert response.status_code == 400


def test_rejects_oversized_upload(app, client):
    user_id = create_user(app, "big@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    oversized = b"\x89PNG\r\n\x1a\n" + b"\x00" * (10 * 1024 * 1024)
    response = upload_image(
        client, raw_token, io.BytesIO(oversized), "huge.png"
    )
    assert response.status_code == 413


def test_decompression_bomb_is_rejected(app, client):
    app.config["MAX_IMAGE_PIXELS"] = 100
    user_id = create_user(app, "bomb@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    response = upload_image(
        client, raw_token, make_image_buffer(size=(20, 20)), "bomb.png"
    )
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    with app.app_context():
        assert process_job(job_id) is False

    job = fetch_job(app, job_id)
    assert job["status"] == "failed"
    assert job["error"]


def test_cleanup_removes_expired_files(app):
    user_id = create_user(app, "cleanup@example.com")
    storage = Path(app.config["STORAGE_DIR"])
    old_file = storage / "old-input.png"
    old_file.write_bytes(b"stale")

    old_time = time.time() - 7200
    os.utime(old_file, (old_time, old_time))

    with app.app_context():
        job_id = create_job(user_id, "compress", {}, input_path=str(old_file))
        removed = cleanup_expired_files(ttl_hours=1)
        job = get_db().execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()

    assert removed == 1
    assert not old_file.exists()
    assert job["input_path"] is None


def test_exif_metadata_is_stripped(app, client):
    user_id = create_user(app, "exif@example.com", dev=True)
    raw_token = issue_token(app, user_id)

    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation
    response = upload_image(
        client,
        raw_token,
        make_image_buffer("JPEG", (40, 40), "blue", exif=exif),
        "photo.jpg",
    )
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    with app.app_context():
        assert process_job(job_id) is True

    job = fetch_job(app, job_id)
    assert job["status"] == "completed"
    with Image.open(job["output_path"]) as output:
        assert dict(output.getexif()) == {}
