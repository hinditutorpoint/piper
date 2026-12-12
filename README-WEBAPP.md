# Piper Studio WebApp

Secure Flask web UI + JSON API for TTS, image compression, and translation.

- **SQLite** (`data/app.db`) stores users, API token hashes, jobs and settings.
- **Redis** stores the job queue and rate-limit counters. Only job IDs travel
  through Redis; files stay in `data/storage/`.
- A separate worker process does all heavy work (TTS + image compression +
  translation).

## Quick start

```powershell
pip install -r requirements-dev.txt

# Optional environment (see .env.example)
$env:SECRET_KEY = "..."           # required in production
$env:REDIS_URL  = "redis://localhost:6379/0"

# Create the first admin (or set ADMIN_EMAIL / ADMIN_PASSWORD)
flask --app wsgi create-admin

# Terminal 1: web app
flask --app wsgi run --port 8000

# Terminal 2: background worker (run at most 2 per box)
python worker.py
```

Production (gunicorn):

```powershell
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 180 wsgi:app
python worker.py
```

`railpack.json` still targets the legacy `server.py` API; switch its start
command to `wsgi:app` and run `worker.py` as a second process if you want to
deploy this WebApp instead.

## Tests

```powershell
python -m pytest tests -v
```

The suite covers the AGENTS.md verification checklist: registration disabled
(403), non-dev API/token access (403), revoked tokens (401), IDOR (404),
invalid/oversized/decompression-bomb images, EXIF stripping, Redis enqueue,
worker execution, SQLite status updates and valid output files.

Docker:

```powershell
docker build -t piper-webapp-test .
docker run --rm -v "D:\piper\models:/app/models:ro" piper-webapp-test
```

The image installs `requirements-dev.txt` and runs pytest; voice models are
mounted read-only at `/app/models`.

## Security notes

- Argon2id password hashing; generic login errors; session regenerated on login.
- CSRF on every state-changing web form; the API is Bearer-token only.
- Tokens: `tts_live_...`, 32 bytes entropy, SHA-256 hash stored, plaintext shown
  exactly once, max 5 active per user, immediate revocation.
- Uploads validated by magic bytes, 10 MB cap, 25M pixel cap, EXIF stripped,
  random UUID filenames outside any public directory.
- Strict CSP and standard security headers; SQLite WAL + foreign keys;
  fully parameterized SQL.
- Stored files expire after `FILE_TTL_HOURS` (worker runs cleanup hourly; or
  `flask --app wsgi cleanup`).

---

# REST API (`/api/v1`)

The JSON API is authenticated exclusively with personal API tokens sent as
`Authorization: Bearer <token>`. Cookies are never used for API auth, and CSRF
is not required (and not checked) on `/api/v1/*` routes.

## 1. Authentication

### API tokens

Tokens are created in the Web UI at **Dashboard → API tokens** (or via the
`/tokens` page) by any user with `is_dev_allowed = true` (admins included).
The plaintext token is shown **only once** at creation; afterwards only the
SHA-256 hash is stored. Max 5 active tokens per user.

Format: `tts_live_<32 hex bytes>`.

### Authorizing requests

```http
Authorization: Bearer tts_live_abcdef...
```

```bash
curl -H "Authorization: Bearer tts_live_..." \
     https://api.example.com/api/v1/models
```

A missing, revoked, or unknown token returns `401 Unauthorized`. A non-dev user
calling the API returns `403 Forbidden`. Revocation is immediate.

## 2. Capabilities — `GET /api/v1/models`

Returns the voices, image formats, compression options, and translation pairs
available on this server.

**Request**

```http
GET /api/v1/models
Authorization: Bearer <token>
```

**Response** (`200 OK`)

```json
{
  "tts_voices": ["english", "hindi", "hindi-priyamvada", "hindi-rohan"],
  "image_formats": ["JPEG", "PNG", "WEBP"],
  "output_formats": ["jpeg", "png", "webp", "original"],
  "resize_modes": ["cover", "fit", "stretch"],
  "compress_options": [
    "quality", "max_width", "max_height", "output_format",
    "resize_mode", "auto_rotate", "grayscale", "sharpen", "keep_metadata"
  ],
  "max_input_chars": 5000,
  "max_upload_bytes": 10485760,
  "translate_pairs": ["en-hi", "hi-en"],
  "translate_languages": ["en", "hi"],
  "max_translate_chars": 5000
}
```

`translate_pairs` is empty when no Argos Translate language models are
installed. Install packages (e.g. `argostranslate` + language packs) and restart
the worker to enable translation.

## 3. Text-to-Speech — `POST /api/v1/tts`

Creates a TTS job and returns `202 Accepted` immediately. Audio is synthesized
in the background worker.

**Request**

```http
POST /api/v1/tts
Authorization: Bearer <token>
Content-Type: application/json

{
  "input": "Hello world",
  "voice": "english"
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `input` | string | Yes | Text to synthesize, max `MAX_INPUT_CHARS` (default 5000). |
| `voice` | string | No | Must be a server-allowed voice. Default: `english`. |

**Response** (`202 Accepted`)

```json
{
  "job_id": "<uuid>",
  "status": "queued",
  "status_url": "/api/v1/jobs/<job_id>"
}
```

Errors: `400` for unknown voice / bad JSON; `413` when text is too long;
`429` when rate-limited; `503` when the queue is unavailable.

## 4. Image compression — `POST /api/v1/compress`

Uploads an image and creates a compression job. Returns `202 Accepted`
immediately; compression runs in the background worker.

**Request** (`multipart/form-data`)

```http
POST /api/v1/compress
Authorization: Bearer <token>
Content-Type: multipart/form-data

file: <image file>
quality: 80
max_width: 48
max_height: 48
output_format: jpeg
resize_mode: fit
auto_rotate: 1
grayscale: 0
sharpen: 0
keep_metadata: 0
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `file` | file | Yes | JPEG, PNG or WEBP (validated by magic bytes). Max 10 MB. |
| `quality` | integer | No | 1–100, default 80. |
| `max_width` / `max_height` | integer | No | 16–10000. Required together for `cover`/`stretch`. |
| `output_format` | string | No | `original`, `jpeg`, `png`, `webp`. Default: `original`. |
| `resize_mode` | string | No | `fit`, `cover`, `stretch`. Default: `fit`. |
| `auto_rotate` | string | No | `1`/`0`, default `1`. Applies EXIF orientation. |
| `grayscale` | string | No | `1`/`0`, default `0`. |
| `sharpen` | string | No | `1`/`0`, default `0`. |
| `keep_metadata` | string | No | `1`/`0`, default `0` (EXIF stripped by default). |

**Response** (`202 Accepted`)

```json
{
  "job_id": "<uuid>",
  "status": "queued",
  "status_url": "/api/v1/jobs/<job_id>"
}
```

Errors: `400` for missing file, bad image, or invalid options; `413` when the
file is too large; `429` when rate-limited; `503` when the queue is unavailable.

## 5. Translation — `POST /api/v1/translate`

Creates a translation job using Argos Translate. Returns `202 Accepted`
immediately; translation runs in the background worker.

**Request**

```http
POST /api/v1/translate
Authorization: Bearer <token>
Content-Type: application/json

{
  "input": "Hello world",
  "source": "en",
  "target": "hi"
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `input` | string | Yes | Text to translate, max `MAX_TRANSLATE_CHARS` (default 5000). |
| `source` | string | Yes | Source language code (e.g. `en`). Must be an installed pair. |
| `target` | string | Yes | Target language code (e.g. `hi`). Must differ from source. |

**Response** (`202 Accepted`)

```json
{
  "job_id": "<uuid>",
  "status": "queued",
  "status_url": "/api/v1/jobs/<job_id>"
}
```

Errors: `400` for empty/oversized input, invalid language pair, or pair not
installed; `429` when rate-limited; `503` when the queue is unavailable.

## 6. Job status — `GET /api/v1/jobs/<job_id>`

Returns the status of a job you own. IDOR is enforced: you cannot read another
user's job.

**Request**

```http
GET /api/v1/jobs/<job_id>
Authorization: Bearer <token>
```

**Response** (`200 OK`)

Common fields:

```json
{
  "id": "<job_id>",
  "kind": "tts",
  "status": "completed",
  "error": null,
  "created_at": "2026-12-12T09:00:00+00:00",
  "updated_at": "2026-12-12T09:00:05+00:00",
  "started_at": "2026-12-12T09:00:02+00:00",
  "finished_at": "2026-12-12T09:00:05+00:00",
  "download_url": "/api/v1/jobs/<job_id>/download"
}
```

TTS / image jobs additionally include `output_url` (inline media URL). Translate
jobs include `translated_text`:

```json
{
  "kind": "translate",
  "status": "completed",
  "translated_text": "नमस्ते",
  "download_url": "/api/v1/jobs/<job_id>/download"
}
```

Status values: `queued`, `processing`, `completed`, `failed`.

Errors: `404` when the job does not exist or is not owned by the caller.

## 7. Download — `GET /api/v1/jobs/<job_id>/download`

Streams the completed job output as a file attachment. IDOR is enforced.

**Request**

```http
GET /api/v1/jobs/<job_id>/download
Authorization: Bearer <token>
```

**Response** (`200 OK`)

- TTS: `audio/mpeg`, filename `speech-<job_id>.mp3`
- Compression: `image/jpeg` / `image/png` / `image/webp`, filename
  `compressed-<job_id>.<ext>`
- Translation: `text/plain`, filename `translation-<job_id>.txt`

Errors: `404` when the job is not completed, not owned, or has no output.

## 8. Rate limits

Fixed-window counters in Redis, per identity (`token:<id>` for API):

| Bucket | Max requests | Window |
|---|---|---|
| `login` | 10 | 5 min |
| `register` | 5 | 1 hour |
| `password` | 5 | 1 hour |
| `account` | 10 | 1 hour |
| `tts` | 30 | 1 min |
| `compress` | 30 | 1 min |
| `translate` | 30 | 1 min |

Exceeding a limit returns `429 Too Many Requests` with a `Retry-After` header.

## 9. Error responses

All API errors are JSON:

```json
{ "error": "Human-readable message." }
```

| Code | Meaning |
|---|---|
| `400` | Bad request (invalid input, missing field, unknown voice/pair). |
| `401` | Unauthorized (missing/revoked/unknown token). |
| `403` | Forbidden (non-dev user, or dev access revoked). |
| `404` | Not found / IDOR (job not owned). |
| `413` | Payload too large (text or file over limit). |
| `429` | Too many requests (rate limit). |
| `503` | Service unavailable (queue down). |
| `500` | Internal server error. |

## 10. Example client (bash)

```bash
TOKEN="tts_live_..."
API="http://localhost:8000/api/v1"

# 1. Check capabilities
curl -s -H "Authorization: Bearer $TOKEN" "$API/models"

# 2. Submit a TTS job
JOB=$(curl -s -X POST -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"input":"Hello world","voice":"english"}' "$API/tts" | jq -r .job_id)

# 3. Poll until complete
until [ "$(curl -s -H "Authorization: Bearer $TOKEN" "$API/jobs/$JOB" | jq -r .status)" = "completed" ]; do
  sleep 2
done

# 4. Download
curl -s -H "Authorization: Bearer $TOKEN" -o speech.mp3 \
     "$API/jobs/$JOB/download"
```

## 11. Example client (Python)

```python
import requests, time

API = "http://localhost:8000/api/v1"
TOKEN = "tts_live_..."
headers = {"Authorization": f"Bearer {TOKEN}"}

# Submit
r = requests.post(f"{API}/tts", headers=headers,
                  json={"input": "Hello world", "voice": "english"})
job_id = r.json()["job_id"]

# Poll
while True:
    status = requests.get(f"{API}/jobs/{job_id}", headers=headers).json()["status"]
    if status == "completed":
        break
    if status == "failed":
        raise RuntimeError("Job failed")
    time.sleep(2)

# Download
data = requests.get(f"{API}/jobs/{job_id}/download", headers=headers).content
open("speech.mp3", "wb").write(data)
```

## 12. Web UI

The browser UI is at `http://localhost:8000/` (login required). It provides:
- Dashboard with per-user job stats and admin overview
- Text-to-speech page with character counter
- Image compression page with before/after preview and all options
- Translation page with language-pair selectors
- Job pages with results, downloads, and TTS **Regenerate** (another voice)
- Profile / account settings and API token management
- Admin settings (registration toggle, dev access per user)
