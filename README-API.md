# Piper Studio REST API Documentation (`/api/v1`)

Piper Studio exposes an asynchronous JSON & multipart REST API under `/api/v1` for:

- **Text-to-Speech (TTS)** via Piper voices
- **Image Compression & Resizing** (JPEG, PNG, WEBP)
- **Offline Translation** via Argos Translate
- **Groq Cloud AI** (Text generation, Speech-to-Text via Whisper, Vision/OCR)

All heavy tasks are queued in **Redis** and executed by background workers, returning `202 Accepted` immediately with a `job_id`.

---

## 1. Base URL & API-Only Mode

- **Base URL**: `https://<your-domain>/api/v1` (local: `http://localhost:8000/api/v1`)
- **API-only mode**: Set `WEB_UI=false` in `.env` / Coolify environment variables to disable all Web UI routes (`/`, `/login`, `/register`, `/tokens`, `/webhooks`) while keeping `/api/v1/*` and `/health` active.

---

## 2. Authentication

All `/api/v1/*` endpoints require a personal API token passed via the `Authorization` header (cookie sessions are never accepted on `/api/v1/*`):

```http
Authorization: Bearer tts_live_<token>
```

### Access Rules
- Only users with `is_dev_allowed = true` (or `role = admin`) can create tokens and call `/api/v1/*`.
- If an admin revokes dev access, API calls immediately return `403 Forbidden`.
- Revoked or invalid tokens immediately return `401 Unauthorized`.
- Each user can have up to `5` active tokens (`MAX_TOKENS_PER_USER = 5`).

---

## 3. Health Check

### `GET /health`
Unauthenticated liveness probe for Docker / Coolify.

**Response (`200 OK`):**
```json
{
  "status": "ok"
}
```

---

## 4. Capabilities & Limits

### `GET /api/v1/models`
Returns available TTS voices, supported image formats, compression options, translation pairs, and server limits.

**Response (`200 OK`):**
```json
{
  "tts_voices": ["english", "hindi", "hindi-priyamvada", "hindi-rohan"],
  "image_formats": ["JPEG", "PNG", "WEBP"],
  "output_formats": ["original", "jpeg", "png", "webp"],
  "resize_modes": ["cover", "fit", "stretch"],
  "compress_options": [
    "quality",
    "max_width",
    "max_height",
    "output_format",
    "resize_mode",
    "auto_rotate",
    "grayscale",
    "sharpen",
    "keep_metadata"
  ],
  "max_input_chars": 5000,
  "max_upload_bytes": 10485760,
  "translate_pairs": ["en-hi", "hi-en"],
  "translate_languages": ["en", "hi"],
  "max_translate_chars": 5000
}
```

---

## 5. Text-to-Speech (TTS)

### `POST /api/v1/tts`
Enqueues a text-to-speech synthesis job.

**Headers:**
- `Authorization: Bearer <token>`
- `Content-Type: application/json`

**Request Body:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `input` | string | Yes | — | Non-empty text up to `MAX_INPUT_CHARS` (default `5000`). |
| `voice` | string | No | `"english"` | One of the voices from `GET /api/v1/models` (`english`, `hindi`, `hindi-priyamvada`, `hindi-rohan`). |

**Example:**
```bash
curl -X POST "https://your-domain/api/v1/tts" \
  -H "Authorization: Bearer tts_live_..." \
  -H "Content-Type: application/json" \
  -d '{"input": "Hello from Piper Studio", "voice": "english"}'
```

**Response (`202 Accepted`):**
```json
{
  "job_id": "a1b2c3d4e5f6...",
  "status": "queued",
  "status_url": "/api/v1/jobs/a1b2c3d4e5f6..."
}
```

---

## 6. Image Compression

### `POST /api/v1/compress`
Enqueues an image compression/resize job. Validates actual file magic bytes (`JPEG`, `PNG`, `WEBP` only) and enforces `MAX_UPLOAD_BYTES` (`10 MB`) and decompression-bomb limits (`25,000,000` pixels).

**Headers:**
- `Authorization: Bearer <token>`
- `Content-Type: multipart/form-data`

**Form Fields:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `file` | file | Yes | — | Image file (`JPEG`, `PNG`, or `WEBP`), max `10 MB`. |
| `quality` | int | No | `80` | Compression quality (`1`–`100`). |
| `max_width` | int | No | `null` | Max width in pixels (`16`–`10000`). |
| `max_height` | int | No | `null` | Max height in pixels (`16`–`10000`). |
| `output_format` | string | No | `"original"` | `original`, `jpeg`, `png`, or `webp`. |
| `resize_mode` | string | No | `"fit"` | `fit`, `cover`, or `stretch` (`cover` and `stretch` require both `max_width` and `max_height`). |
| `auto_rotate` | bool | No | `true` | Apply EXIF orientation before stripping metadata. |
| `grayscale` | bool | No | `false` | Convert image to grayscale. |
| `sharpen` | bool | No | `false` | Apply sharpening filter. |
| `keep_metadata` | bool | No | `false` | Preserve EXIF metadata (stripped by default). |

**Example:**
```bash
curl -X POST "https://your-domain/api/v1/compress" \
  -H "Authorization: Bearer tts_live_..." \
  -F "file=@photo.jpg" \
  -F "quality=75" \
  -F "output_format=webp" \
  -F "max_width=1280"
```

**Response (`202 Accepted`):**
```json
{
  "job_id": "f6e5d4c3b2a1...",
  "status": "queued",
  "status_url": "/api/v1/jobs/f6e5d4c3b2a1..."
}
```

---

## 7. Translation (Argos Translate)

### `POST /api/v1/translate`
Enqueues an offline translation job for an installed language pair.

**Headers:**
- `Authorization: Bearer <token>`
- `Content-Type: application/json`

**Request Body:**
| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `input` (or `text`) | string | Yes | Non-empty text up to `MAX_TRANSLATE_CHARS` (default `5000`). |
| `source` (or `from`) | string | Yes | Source language code (e.g., `"en"`). |
| `target` (or `to`) | string | Yes | Target language code (e.g., `"hi"`). |

**Example:**
```bash
curl -X POST "https://your-domain/api/v1/translate" \
  -H "Authorization: Bearer tts_live_..." \
  -H "Content-Type: application/json" \
  -d '{"input": "Welcome to Piper Studio", "source": "en", "target": "hi"}'
```

**Response (`202 Accepted`):**
```json
{
  "job_id": "998877665544...",
  "status": "queued",
  "status_url": "/api/v1/jobs/998877665544..."
}
```

---

## 8. Groq Cloud AI

AI endpoints require:
1. Server-level `AI_ENABLED=true` and `GROQ_API_KEY` configured.
2. User-level `ai_enabled = true` (can be toggled via `POST /api/v1/ai/settings` or Web UI).

### `GET /api/v1/ai/settings`
Returns global AI availability, current user's AI toggle state, and configured Groq models.

**Response (`200 OK`):**
```json
{
  "ai_enabled": true,
  "user_ai_enabled": true,
  "capabilities": {
    "enabled": true,
    "text_model": "llama-3.1-8b-instant",
    "stt_model": "whisper-large-v3",
    "vision_model": "meta-llama/llama-4-scout-17b-16e-instruct"
  }
}
```

### `POST /api/v1/ai/settings`
Enables or disables AI features for the authenticated user's account.

**Request Body:**
```json
{
  "ai_enabled": true
}
```

**Response (`200 OK`):**
```json
{
  "ai_enabled": true,
  "message": "AI features are now enabled for your account."
}
```

---

### `POST /api/v1/ai/text`
Enqueues a Groq chat completion job.

**Request Body:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `prompt` | string | Yes | — | Non-empty prompt up to `MAX_AI_CHARS` (default `5000`). |
| `model` | string | No | `GROQ_TEXT_MODEL` | Override Groq text model (e.g., `"llama-3.1-8b-instant"`). |
| `max_tokens` | int | No | `1024` | Maximum output tokens. |

**Response (`202 Accepted`):**
```json
{
  "job_id": "112233445566...",
  "status": "queued",
  "status_url": "/api/v1/jobs/112233445566..."
}
```

---

### `POST /api/v1/ai/stt`
Enqueues an audio transcription job via Groq Whisper.

**Headers:**
- `Authorization: Bearer <token>`
- `Content-Type: multipart/form-data`

**Form Fields:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `file` | file | Yes | — | Audio file, max `10 MB`. |
| `language` | string | No | `null` | Optional ISO-639-1 language hint (e.g., `"en"`, `"hi"`). |
| `model` | string | No | `GROQ_STT_MODEL` | Override Groq STT model (default `"whisper-large-v3"`). |

**Response (`202 Accepted`):**
```json
{
  "job_id": "223344556677...",
  "status": "queued",
  "status_url": "/api/v1/jobs/223344556677..."
}
```

---

### `POST /api/v1/ai/vision`
Enqueues an image understanding / OCR job via Groq Vision.

**Headers:**
- `Authorization: Bearer <token>`
- `Content-Type: multipart/form-data`

**Form Fields:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `file` | file | Yes | — | Image file (`JPEG`, `PNG`, or `WEBP`), max `10 MB`. |
| `prompt` | string | No | `null` | Optional question/instruction for the vision model. |
| `model` | string | No | `GROQ_VISION_MODEL` | Override Groq vision model. |

**Response (`202 Accepted`):**
```json
{
  "job_id": "334455667788...",
  "status": "queued",
  "status_url": "/api/v1/jobs/334455667788..."
}
```

---

## 9. Job Status & Download

### `GET /api/v1/jobs/<job_id>`
Polls a job owned by the authenticated user (IDOR-protected; accessing another user's job returns `404`).

**Job Statuses:** `queued` -> `processing` -> `completed` | `failed`

**Response (`200 OK` — Completed TTS / Compress Job):**
```json
{
  "id": "a1b2c3d4e5f6...",
  "kind": "tts",
  "status": "completed",
  "error": null,
  "created_at": "2026-12-12T10:00:00Z",
  "updated_at": "2026-12-12T10:00:02Z",
  "finished_at": "2026-12-12T10:00:02Z",
  "download_url": "/api/v1/jobs/a1b2c3d4e5f6.../download"
}
```

**Response (`200 OK` — Completed Translate / AI Job):**
For `translate`, `ai_text`, `ai_stt`, and `ai_vision`, the response also includes `translated_text`:
```json
{
  "id": "112233445566...",
  "kind": "ai_text",
  "status": "completed",
  "error": null,
  "created_at": "2026-12-12T10:00:00Z",
  "updated_at": "2026-12-12T10:00:02Z",
  "finished_at": "2026-12-12T10:00:02Z",
  "download_url": "/api/v1/jobs/112233445566.../download",
  "translated_text": "Generated response text..."
}
```

---

### `GET /api/v1/jobs/<job_id>/download`
Downloads the completed job output:
- `tts`: audio file (`.wav`)
- `compress`: compressed image (`.jpg`, `.png`, or `.webp`)
- `translate`, `ai_text`, `ai_stt`, `ai_vision`: `text/plain` attachment (`.txt`)

> **Retention:** Uploaded inputs and generated outputs are automatically deleted after `FILE_TTL_HOURS` (default `6` hours).

---

## 10. Webhooks

Users with `webhook_enabled = true` (or `role = admin`) can register and manage their job-completion webhook via the API (including when `WEB_UI=false`).

### `GET /api/v1/webhooks`
Returns the current webhook configuration (signing secret is masked as `secret_prefix`).

**Response (`200 OK`):**
```json
{
  "webhook_url": "https://example.com/hooks/piper",
  "webhook_active": true,
  "secret_prefix": "whsec_abcdef"
}
```

### `POST /api/v1/webhooks`
Registers or updates the webhook URL. When a URL is configured for the first time, `webhook_secret` is returned **once** in the response.

**Request Body:**
| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `webhook_url` | string | Yes | — | Public `https://` URL (or `http://` in development), max `500` chars. Send `""` with `webhook_active: false` to disable. |
| `webhook_active` | bool | No | `true` (if URL non-empty) | Enable/disable webhook delivery. |

**Example:**
```bash
curl -X POST "https://your-domain/api/v1/webhooks" \
  -H "Authorization: Bearer tts_live_..." \
  -H "Content-Type: application/json" \
  -d '{"webhook_url": "https://example.com/hooks/piper", "webhook_active": true}'
```

**Response (`200 OK`):**
```json
{
  "webhook_url": "https://example.com/hooks/piper",
  "webhook_active": true,
  "secret_prefix": "whsec_abcdef",
  "webhook_secret": "whsec_..."
}
```

### `POST /api/v1/webhooks/rotate-secret`
Generates a new HMAC-SHA256 signing secret and returns it **once**.

**Response (`200 OK`):**
```json
{
  "secret_prefix": "whsec_123456",
  "webhook_secret": "whsec_..."
}
```

---

## 11. Rate Limits & Error Responses

### Rate Limits (Redis-backed, per token)
| Endpoint | Limit |
| --- | --- |
| `POST /api/v1/tts` | `30` requests / `60s` |
| `POST /api/v1/compress` | `30` requests / `60s` |
| `POST /api/v1/translate` | `30` requests / `60s` |
| `POST /api/v1/ai/text` | `30` requests / `60s` |
| `POST /api/v1/ai/stt` | `30` requests / `60s` |
| `POST /api/v1/ai/vision` | `30` requests / `60s` |
| `POST /api/v1/ai/settings` | `10` requests / `3600s` |
| `POST /api/v1/webhooks`, `POST /api/v1/webhooks/rotate-secret` | `20` requests / `3600s` |

### Standard Error Format
All `/api/v1/*` errors return JSON:
```json
{
  "error": "Human-readable error message"
}
```

| Status | Meaning |
| --- | --- |
| `400` | Invalid JSON, missing/empty input, unknown voice, invalid image format, or invalid options |
| `401` | Missing, malformed, or revoked Bearer token |
| `403` | `is_dev_allowed = false` or AI features disabled on server/account |
| `404` | Job not found, not owned by user, or not yet completed |
| `413` | Input text exceeds `MAX_INPUT_CHARS` / `MAX_AI_CHARS` or file exceeds `10 MB` |
| `429` | Rate limit exceeded (`Retry-After: 60` header included) |
| `503` | Redis job queue unavailable |

---

## 12. Quick Python Example (Submit -> Poll -> Download)

```python
import time
import requests

BASE_URL = "https://your-domain/api/v1"
HEADERS = {"Authorization": "Bearer tts_live_your_token_here"}

# 1. Submit TTS job
resp = requests.post(
    f"{BASE_URL}/tts",
    headers=HEADERS,
    json={"input": "Namaste from Piper Studio", "voice": "hindi"},
    timeout=15,
)
resp.raise_for_status()
job_id = resp.json()["job_id"]

# 2. Poll until completed or failed
while True:
    status_resp = requests.get(f"{BASE_URL}/jobs/{job_id}", headers=HEADERS, timeout=15)
    status_resp.raise_for_status()
    job = status_resp.json()
    if job["status"] in ("completed", "failed"):
        break
    time.sleep(1)

if job["status"] == "failed":
    raise RuntimeError(job["error"])

# 3. Download output
file_resp = requests.get(f"{BASE_URL}/jobs/{job_id}/download", headers=HEADERS, timeout=30)
file_resp.raise_for_status()
with open("output.wav", "wb") as f:
    f.write(file_resp.content)
```
