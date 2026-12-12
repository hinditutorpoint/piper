# AGENTS.md — Tiny Secure WebApp (TTS + Image Compression, Web UI & API + Redis)

## UI Rules
UI.md read must

## 1. Project Goal
Build a tiny, resource-efficient, highly secure Web UI and REST API for:
1. **Text-to-Audio (TTS)** generation
2. **Image Compression**

- **Primary Database**: **SQLite** (users, API tokens, settings, job metadata/history).
- **Queue & Rate Limiting**: **Redis** (background job queue via RQ / Celery / ARQ + rate limiting).
- **Resource Target**: Must run smoothly on a small server (2 vCPU / 4 GB RAM). All heavy processing MUST run in a dedicated background worker, never inside web request handlers.

---

## 2. User Roles, Registration & Dev Access
- **Registration Toggle (`ALLOW_REGISTRATION`)**:
  - Controlled via env var (`ALLOW_REGISTRATION=false` by default) or Admin DB setting.
  - When disabled: hide signup UI and return `403 Forbidden` on `GET/POST /register`.
- **Admin Bootstrap**:
  - Create initial admin via CLI or env vars (`ADMIN_EMAIL`, `ADMIN_PASSWORD`).
- **Permissions**:
  - `role`: `admin` | `user`
  - `is_dev_allowed` (boolean, default `false`): Only `admin` can enable/disable this per user.
  - **Web UI**: Accessible to all logged-in users (`admin` and `user`).
  - **API Access & Token Management**: Strictly restricted to users with `is_dev_allowed = true` (or `admin`). If dev access is revoked, all their API calls MUST immediately return `403 Forbidden`.

---

## 3. Personal API Tokens (For Allowed Devs)
- Allowed devs can create, list (masked), and revoke personal API tokens from the Web UI.
- **Token Security Rules**:
  - Generate cryptographically random tokens (`>= 32 bytes` entropy, e.g., prefixed `tts_live_...`).
  - Display the plaintext token **ONLY ONCE** upon creation.
  - Store **only a SHA-256 hash** of the token in SQLite (`api_tokens` table) along with `id`, `user_id`, `name`, `token_prefix`, `created_at`, `last_used_at`, `revoked_at`.
  - Authenticate API requests via `Authorization: Bearer <token>` using constant-time comparison on the hash.
  - Enforce max active tokens per user (e.g., max 5).

---

## 4. Redis Queue & Background Worker Architecture
- **No Blocking Requests**: Both Web UI and API endpoints for TTS and Image Compression must:
  1. Create a job record in SQLite (`status = queued`).
  2. Push the `job_id` to **Redis** queue.
  3. Return immediately (`202 Accepted` with `job_id`).
- **Worker Process**:
  - Run a separate lightweight worker process consuming from Redis (e.g., Python `rq` or `arq`, or Node `BullMQ`).
  - Limit worker concurrency strictly (`1–2` concurrent heavy jobs max) to prevent CPU/RAM spikes.
  - Enforce per-job execution timeout (`180s` for TTS, `30s` for image compression) and limited retries (e.g., max 1 retry on transient errors).
  - Update job status in SQLite: `queued` -> `processing` -> `completed` | `failed`.
- **Redis Rules**:
  - Connect via `REDIS_URL` environment variable (never hardcode credentials).
  - Do NOT store large binary audio/image files inside Redis—store files on disk (`data/storage/`) and pass only `job_id` / file paths through Redis.
  - Use Redis as the backend for **rate limiting** (e.g., `/login`, `/register`, `/api/v1/tts`, `/api/v1/compress`).
- **Status, Download & Cleanup**:
  - `GET /api/v1/jobs/<job_id>` returns status, error (if any), and download URL when completed.
  - `GET /api/v1/jobs/<job_id>/download` streams the output file.
  - **IDOR Prevention**: Always verify `job.user_id == current_user.id` before returning status or files.
  - Run a scheduled cleanup job to delete uploaded inputs and generated outputs older than `FILE_TTL_HOURS` (e.g., 6 hours).

---

## 5. Feature-Specific Security Rules

### Text-to-Audio (TTS)
- Enforce strict `MAX_INPUT_CHARS` (e.g., `5000` chars).
- Validate `voice` parameter against a strict server-side allowlist.
- Never pass raw user text to a shell (`shell=False` always for `subprocess`).

### Image Compression
- Enforce max upload size (e.g., `10 MB`) via web server/framework config (`MAX_CONTENT_LENGTH`).
- Validate actual file type using **magic bytes** (not just filename/extension); allow only `JPEG`, `PNG`, `WEBP`.
- Protect against **decompression bombs** (`Image.MAX_IMAGE_PIXELS = 25_000_000`).
- Strip EXIF/GPS metadata by default during compression.
- Save all uploaded and output files with random UUID filenames inside `data/storage/` (outside any public/static directory).

---

## 6. Core Web & Database Security (Non-Negotiable)
- **Passwords**: Argon2id or bcrypt (cost >= 12), min 10 chars, generic login error (`"Invalid credentials"`).
- **Sessions & Cookies**: `HttpOnly`, `SameSite=Lax`, `Secure` (in production), regenerate session ID on login, invalidate on logout.
- **CSRF & XSS**: CSRF protection on all Web UI state-changing routes (exempt `/api/v1/*` which uses Bearer tokens, never cookies). Auto-escape templates.
- **Security Headers**: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, strict `CSP`.
- **SQLite PRAGMAs**:
  - `PRAGMA journal_mode = WAL;`
  - `PRAGMA foreign_keys = ON;`
  - `PRAGMA busy_timeout = 5000;`
- **100% Parameterized SQL**: Never interpolate variables into SQL strings.
- **Secrets**: Never hardcode `SECRET_KEY`, `REDIS_URL`, or admin passwords; fail fast on startup if missing in production.

---

## 7. Verification Checklist (Agent Must Run Before Finishing)
Write and run automated tests confirming:
1. `POST /register` returns `403` when `ALLOW_REGISTRATION=false`.
2. Non-dev users (`is_dev_allowed=false`) get `403` when trying to create tokens or call `/api/v1/*`.
3. Revoked API tokens immediately return `401`.
4. User A cannot view status or download User B's job output (`403`/`404`).
5. Invalid/malicious image uploads (fake extension, oversized) are rejected safely.
6. Jobs enqueue into Redis, execute in the worker, update SQLite status to `completed`, and return valid audio/compressed image files.