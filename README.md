# Piper Studio

Lightweight, secure **Web UI + REST API** for:

- **Text-to-Speech (TTS)** powered by Piper (`english`, `hindi`, `hindi-priyamvada`, `hindi-rohan`)
- **Image Compression & Resizing** (`JPEG`, `PNG`, `WEBP`) with magic-byte validation, decompression-bomb protection, and EXIF stripping
- **Offline Translation** via Argos Translate
- **Groq Cloud AI** (Chat/Text generation, Whisper Speech-to-Text, Vision/OCR)
- **Signed Webhooks** (HMAC-SHA256 delivery on job completion/failure)

## Architecture

- **Web & API (`wsgi:app`)**: Flask app with session + CSRF-protected Web UI and Bearer-token REST API (`/api/v1/*`)
- **Database (`SQLite`)**: Users, hashed API tokens, job metadata, and settings (`WAL` mode + `foreign_keys = ON`)
- **Queue & Rate Limiting (`Redis`)**: Background job queue and per-user/per-token rate limiting
- **Background Worker (`worker.py`)**: Executes heavy TTS, compression, translation, and AI jobs asynchronously

---

## Documentation

- **REST API Reference**: [README-API.md](README-API.md)
- **WebApp & Security Details**: [README-WEBAPP.md](README-WEBAPP.md)

---

## Quick Start (Local Development)

```powershell
# 1. Install dependencies
pip install -r requirements-dev.txt

# 2. Configure environment
copy .env.example .env

# 3. Download Piper TTS voice models
python download_models.py

# 4. Run web server (Terminal 1)
flask --app wsgi run --port 8000

# 5. Run background worker (Terminal 2)
python worker.py
```

Create an admin user via CLI (or set `ADMIN_EMAIL` and `ADMIN_PASSWORD` in `.env`):

```powershell
flask --app wsgi create-admin
```

---

## Docker Compose & Coolify Deployment

The repository includes a production [Dockerfile](Dockerfile) and [docker-compose.yml](docker-compose.yml) with `web`, `worker`, and `redis` services.

### Deploy on Coolify (from GitHub)
1. Push your repository to GitHub (never commit `.env`).
2. In Coolify, create a **New Resource** -> **GitHub Repository** and choose **Docker Compose** as the Build Pack (`/docker-compose.yml`).
3. Set your domain with port `8000` on the `web` service.
4. Configure required **Environment Variables**:
   - `SECRET_KEY` (strong random hex string)
   - `REDIS_PASSWORD` (strong password)
   - `ADMIN_EMAIL` and `ADMIN_PASSWORD`
   - `ALLOW_REGISTRATION=false`
   - `WEB_UI=true` (set `false` for API-only mode)
   - `AI_ENABLED=true` and `GROQ_API_KEY=...` (optional, for Groq AI features)
5. Deploy. On first boot, the `worker` container automatically downloads missing Piper voice models into the persistent `piper_models` volume.

### Run Locally with Docker Compose

```powershell
docker compose up --build
```

---

## Tests

```powershell
python -m pytest tests -q
```
