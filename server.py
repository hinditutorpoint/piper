import hmac
import io
import os
import subprocess
import threading
import wave

import imageio_ffmpeg
from flask import Flask, abort, request
from piper.voice import PiperVoice

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB max request body

API_KEY = os.environ.get("PIPER_API_TOKEN") or "local_test_key_123"
if API_KEY == "local_test_key_123":
    app.logger.warning("Using default PIPER_API_TOKEN; set PIPER_API_TOKEN in production.")

MAX_INPUT_CHARS = int(os.environ.get("PIPER_MAX_INPUT_CHARS", 20000))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.environ.get("PIPER_MODELS_DIR", os.path.join(BASE_DIR, "models"))
FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()

# Load models once into RAM; serialize synthesis to avoid CPU/RAM spikes.
VOICES = {
    "hindi": PiperVoice.load(os.path.join(MODELS_DIR, "hi_IN", "hi_IN-pratham-medium.onnx")),
    "english": PiperVoice.load(os.path.join(MODELS_DIR, "en_US", "en_US-lessac-medium.onnx")),
}
SYNTHESIS_LOCK = threading.Lock()


@app.route("/health", methods=["GET"])
def health():
    return {"status": "ok", "voices": list(VOICES.keys())}, 200


@app.route("/v1/audio/speech", methods=["POST"])
def speech():
    auth_header = request.headers.get("Authorization") or ""
    expected = f"Bearer {API_KEY}"
    if not hmac.compare_digest(auth_header.encode("utf-8"), expected.encode("utf-8")):
        abort(401)

    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return {"error": "Invalid JSON payload"}, 400

    raw_input = data.get("input")
    if not isinstance(raw_input, str):
        return {"error": "Input text must be a string"}, 400

    text = raw_input.strip()
    if not text:
        return {"error": "Input text cannot be empty"}, 400

    if len(text) > MAX_INPUT_CHARS:
        return {"error": f"Input text exceeds {MAX_INPUT_CHARS} characters"}, 413

    voice_name = data.get("voice", "english")
    if not isinstance(voice_name, str):
        return {"error": "Voice must be a string"}, 400
    voice = VOICES.get(voice_name, VOICES["english"])

    wav_buffer = io.BytesIO()
    try:
        with SYNTHESIS_LOCK:
            with wave.open(wav_buffer, "wb") as wav_file:
                voice.synthesize_wav(text, wav_file)
        wav_bytes = wav_buffer.getvalue()
    finally:
        wav_buffer.close()

    try:
        result = subprocess.run(
            [
                FFMPEG_EXE,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-codec:a",
                "libmp3lame",
                "-b:a",
                "64k",
                "-f",
                "mp3",
                "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            check=True,
            timeout=180,
        )
    except (OSError, RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        app.logger.exception("Piper WAV-to-MP3 conversion failed")
        return {"error": "MP3 encoding failed"}, 503
    finally:
        del wav_bytes

    return app.response_class(result.stdout, mimetype="audio/mpeg")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
