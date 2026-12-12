"""Heavy TTS / image-compression / translation / AI work. Only ever called from the worker."""

import base64
import io
import re
import subprocess
import threading
import warnings
import wave
from pathlib import Path

ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
ALLOWED_OUTPUT_FORMATS = {"original", "jpeg", "png", "webp"}
ALLOWED_RESIZE_MODES = {"fit", "cover", "stretch"}
MIN_COMPRESS_DIMENSION = 16
MAX_COMPRESS_DIMENSION = 10_000


def _as_bool(value, default: bool = False) -> bool:
    """Accept form strings, JSON booleans and numeric flags consistently."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def parse_compress_options(values) -> dict:
    """Validate every compression setting from a form or JSON mapping."""

    def _int(name: str, default, minimum: int, maximum: int):
        raw = values.get(name)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            number = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a whole number") from None
        if not minimum <= number <= maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}")
        return number

    output_format = str(values.get("output_format") or "original").strip().lower()
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        raise ValueError("output_format must be one of: original, jpeg, png, webp")

    resize_mode = str(values.get("resize_mode") or "fit").strip().lower()
    if resize_mode not in ALLOWED_RESIZE_MODES:
        raise ValueError("resize_mode must be one of: fit, cover, stretch")

    max_width = _int(
        "max_width", None, MIN_COMPRESS_DIMENSION, MAX_COMPRESS_DIMENSION
    )
    max_height = _int(
        "max_height", None, MIN_COMPRESS_DIMENSION, MAX_COMPRESS_DIMENSION
    )
    if resize_mode in {"cover", "stretch"} and not (max_width and max_height):
        raise ValueError("Cover and stretch modes require both max width and max height")

    return {
        "quality": _int("quality", 80, 1, 100),
        "max_width": max_width,
        "max_height": max_height,
        "output_format": output_format,
        "resize_mode": resize_mode,
        "auto_rotate": _as_bool(values.get("auto_rotate"), True),
        "grayscale": _as_bool(values.get("grayscale"), False),
        "sharpen": _as_bool(values.get("sharpen"), False),
        "keep_metadata": _as_bool(values.get("keep_metadata"), False),
    }


class ProcessingError(Exception):
    """Base class for job processing failures."""


class PermanentProcessingError(ProcessingError):
    """The job cannot succeed by retrying (bad input, unsupported format...)."""


class TransientProcessingError(ProcessingError):
    """A retry may succeed (encoder timeout, temporary I/O error...)."""


# ---------------------------------------------------------------------------
# Magic-byte validation (never trust the filename / extension)
# ---------------------------------------------------------------------------


def detect_image_type(data: bytes) -> tuple[str | None, str | None]:
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG", ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP", ".webp"
    return None, None


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

_voice_cache: dict[str, object] = {}
_voice_lock = threading.Lock()
_synthesis_lock = threading.Lock()  # serialize CPU-heavy synthesis


def _load_voice(model_path: str):
    with _voice_lock:
        voice = _voice_cache.get(model_path)
        if voice is None:
            try:
                try:
                    from piper_tts.voice import PiperVoice
                except ImportError:  # older piper-tts releases
                    from piper.voice import PiperVoice

                voice = PiperVoice.load(model_path)
            except Exception as exc:  # noqa: BLE001 - surface as a job error
                raise PermanentProcessingError("TTS model could not be loaded") from exc
            _voice_cache[model_path] = voice
        return voice


def synthesize_tts(text: str, voice_key: str, voices: dict, storage_dir: str,
                   job_id: str, timeout: int) -> tuple[Path, str, str]:
    model_path = voices.get(voice_key)
    if not model_path or not Path(model_path).is_file():
        raise PermanentProcessingError("Unknown or unavailable voice")

    voice = _load_voice(model_path)

    wav_buffer = io.BytesIO()
    try:
        with _synthesis_lock:
            with wave.open(wav_buffer, "wb") as wav_file:
                voice.synthesize_wav(text, wav_file)
        wav_bytes = wav_buffer.getvalue()
    except PermanentProcessingError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise TransientProcessingError("Speech synthesis failed") from exc
    finally:
        wav_buffer.close()

    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        # Fixed argument list, no shell: user text only flows through stdin.
        result = subprocess.run(
            [
                ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                "-f", "wav", "-i", "pipe:0",
                "-codec:a", "libmp3lame", "-b:a", "64k",
                "-f", "mp3", "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise TransientProcessingError("Audio encoding timed out") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise TransientProcessingError("Audio encoding failed") from exc
    finally:
        del wav_bytes

    output_path = Path(storage_dir) / f"{job_id}.mp3"
    output_path.write_bytes(result.stdout)
    return output_path, "audio/mpeg", f"speech-{job_id}.mp3"


# ---------------------------------------------------------------------------
# Image compression
# ---------------------------------------------------------------------------


def _save_with_exif(img, path: Path, fmt: str, exif, **kwargs) -> None:
    """Save with original EXIF when requested; fall back on older Pillow."""
    if exif:
        try:
            img.save(path, fmt, exif=exif, **kwargs)
            return
        except TypeError:
            pass
    img.save(path, fmt, **kwargs)


def _flatten_for_jpeg(img):
    from PIL import Image

    if img.mode in {"RGB", "L"}:
        return img
    has_alpha = img.mode in {"RGBA", "LA"} or (
        img.mode == "P" and "transparency" in img.info
    )
    if has_alpha:
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def compress_image(input_path: str, storage_dir: str, job_id: str,
                   max_pixels: int, options: dict | None = None
                   ) -> tuple[Path, str, str]:
    from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

    options = options or {}
    quality = int(options.get("quality") or 80)
    max_width = options.get("max_width")
    max_height = options.get("max_height")
    requested_format = str(options.get("output_format") or "original").lower()
    resize_mode = str(options.get("resize_mode") or "fit").lower()
    auto_rotate = _as_bool(options.get("auto_rotate"), True)
    grayscale = _as_bool(options.get("grayscale"), False)
    sharpen = _as_bool(options.get("sharpen"), False)
    keep_metadata = _as_bool(options.get("keep_metadata"), False)

    Image.MAX_IMAGE_PIXELS = max_pixels
    source = Path(input_path)
    if not source.is_file():
        raise PermanentProcessingError("Uploaded file is missing")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as img:
                image_format = img.format
                # MPO is a multi-picture JPEG (common phone camera output);
                # Pillow opens the first frame just like a regular JPEG.
                if image_format == "MPO":
                    image_format = "JPEG"
                if image_format not in ALLOWED_IMAGE_FORMATS:
                    raise PermanentProcessingError("Unsupported image format")
                if img.width * img.height > max_pixels:
                    raise PermanentProcessingError("Image dimensions are too large")
                img.load()
                original_exif = img.info.get("exif")
                if auto_rotate:
                    img = ImageOps.exif_transpose(img)

                if max_width and max_height and resize_mode in {"cover", "stretch"}:
                    size = (int(max_width), int(max_height))
                    if resize_mode == "cover":
                        # Crop to the exact requested dimensions.
                        img = ImageOps.fit(img, size, method=Image.Resampling.LANCZOS)
                    else:
                        # Stretch deliberately ignores the source aspect ratio.
                        img = img.resize(size, Image.Resampling.LANCZOS)
                elif max_width or max_height:
                    # Fit inside the box: preserve aspect ratio, never upscale.
                    img.thumbnail(
                        (max_width or img.width, max_height or img.height),
                        Image.Resampling.LANCZOS,
                    )

                if grayscale:
                    img = img.convert("L")
                if sharpen:
                    img = img.filter(
                        ImageFilter.UnsharpMask(radius=1.2, percent=120, threshold=3)
                    )

                # Metadata is removed by default; opting in is explicit.
                exif = original_exif if keep_metadata else None

                target_format = (
                    image_format
                    if requested_format == "original"
                    else requested_format.upper()
                )
                stem = f"{job_id}-compressed"

                if target_format == "JPEG":
                    output_path = Path(storage_dir) / f"{stem}.jpg"
                    _save_with_exif(
                        _flatten_for_jpeg(img), output_path, "JPEG", exif,
                        quality=quality, optimize=True, progressive=True,
                    )
                    mime, name = "image/jpeg", f"compressed-{job_id}.jpg"
                elif target_format == "PNG":
                    if img.mode not in {"RGB", "RGBA", "L", "LA", "P"}:
                        img = img.convert("RGBA")
                    output_path = Path(storage_dir) / f"{stem}.png"
                    _save_with_exif(img, output_path, "PNG", exif, optimize=True)
                    mime, name = "image/png", f"compressed-{job_id}.png"
                else:  # WEBP
                    if img.mode not in {"RGB", "RGBA"}:
                        img = img.convert("RGBA")
                    output_path = Path(storage_dir) / f"{stem}.webp"
                    _save_with_exif(
                        img, output_path, "WEBP", exif, quality=quality, method=4
                    )
                    mime, name = "image/webp", f"compressed-{job_id}.webp"
    except PermanentProcessingError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning, OSError, ValueError) as exc:
        raise PermanentProcessingError("Invalid or corrupt image") from exc

    return output_path, mime, name


# ---------------------------------------------------------------------------
# Argos Translate (imported lazily: large models are only loaded in the worker)
# ---------------------------------------------------------------------------

TRANSLATE_CODE_RE = re.compile(r"^[a-z]{2,3}(?:[-_][a-z0-9]{2,8})?$")
_translation_lock = threading.Lock()  # serialize CPU-heavy translation


def normalize_language_pair(value) -> tuple[str, str]:
    """Validate a ``source-target`` pair; never trust raw language codes."""
    if isinstance(value, (tuple, list)) and len(value) == 2:
        source, target = value
    else:
        parts = re.split(r"[-_:]", str(value or "").strip().lower(), maxsplit=1)
        if len(parts) != 2:
            raise ValueError("Enter a language pair such as en-hi")
        source, target = parts
    source = str(source).strip().lower()
    target = str(target).strip().lower()
    if not TRANSLATE_CODE_RE.fullmatch(source) or not TRANSLATE_CODE_RE.fullmatch(target):
        raise ValueError("Invalid language code")
    if source == target:
        raise ValueError("Source and target languages must differ")
    return source, target


def _allowed_pairs(allowed_pairs=None) -> set[tuple[str, str]] | None:
    if not allowed_pairs:
        return None
    return {normalize_language_pair(pair) for pair in allowed_pairs}


def _import_argos():
    try:
        from argostranslate import package, translate
    except ImportError as exc:
        raise PermanentProcessingError(
            "Argos Translate is not installed on this server"
        ) from exc
    return package, translate


def installed_translate_pairs(allowed_pairs=None) -> list[str]:
    """Language pairs available from the installed Argos packages."""
    try:
        package, translate = _import_argos()
    except PermanentProcessingError:
        return []

    pairs: set[tuple[str, str]] = set()
    try:
        for installed in package.get_installed_packages():
            source = getattr(installed, "from_code", None)
            target = getattr(installed, "to_code", None)
            if source and target:
                pairs.add((source.lower(), target.lower()))
    except Exception:  # noqa: BLE001 - older Argos releases differ
        pass
    if not pairs:
        try:
            for source in translate.get_installed_languages():
                for translation in source.get_translations():
                    target = getattr(translation.to_language, "code", None)
                    if target:
                        pairs.add((source.code.lower(), target.lower()))
        except Exception:  # noqa: BLE001
            pass

    allowed = _allowed_pairs(allowed_pairs)
    if allowed is not None:
        pairs &= allowed
    return sorted(f"{source}-{target}" for source, target in pairs)


def translate_capabilities(allowed_pairs=None) -> dict:
    pairs = installed_translate_pairs(allowed_pairs)
    languages = sorted({code for pair in pairs for code in pair.split("-")})
    return {"pairs": pairs, "languages": languages, "available": bool(pairs)}


def parse_translate_options(values, max_chars: int = 5000,
                            allowed_pairs=None) -> dict:
    """Validate translation input from a web form or JSON payload."""
    text = values.get("input") or values.get("text") or ""
    if not isinstance(text, str):
        raise ValueError("Input text must be a string")
    text = text.strip()
    if not text:
        raise ValueError("Input text cannot be empty")
    if len(text) > max_chars:
        raise ValueError(f"Input text exceeds {max_chars} characters")

    source = values.get("source") or values.get("from") or ""
    target = values.get("target") or values.get("to") or ""
    pair = normalize_language_pair((source, target))
    allowed = _allowed_pairs(allowed_pairs)
    if allowed is not None and pair not in allowed:
        raise ValueError("That language pair is not allowed")
    return {"text": text, "source": pair[0], "target": pair[1]}


def translate_text(text: str, source: str, target: str,
                   allowed_pairs=None) -> str:
    pair = normalize_language_pair((source, target))
    allowed = _allowed_pairs(allowed_pairs)
    if allowed is not None and pair not in allowed:
        raise PermanentProcessingError("That language pair is not allowed")

    package, translate = _import_argos()
    if f"{pair[0]}-{pair[1]}" not in installed_translate_pairs(allowed_pairs):
        raise PermanentProcessingError(
            f"Translation model {pair[0]} to {pair[1]} is not installed"
        )

    try:
        with _translation_lock:
            result = translate.translate(text, pair[0], pair[1])
    except PermanentProcessingError:
        raise
    except Exception as exc:  # noqa: BLE001 - Argos raises varied errors
        raise PermanentProcessingError("Translation failed") from exc
    if not isinstance(result, str) or not result.strip():
        raise PermanentProcessingError("Translation produced no output")
    return result.strip()


# ---------------------------------------------------------------------------
# Groq Cloud AI (optional, enabled via AI_ENABLED env var)
# ---------------------------------------------------------------------------

_ai_lock = threading.Lock()  # serialize Groq API calls


def _require_ai_enabled(config: dict) -> None:
    """Abort if AI is disabled globally or the API key is missing.

    AI is enabled when either the ``AI_ENABLED`` env var/config is true or
    the ``ai_enabled`` setting in the settings table is "1" (the admin
    runtime toggle).  ``GROQ_API_KEY`` must always be configured.
    """
    enabled = bool(config.get("AI_ENABLED"))
    if not enabled:
        try:
            from .db import get_db

            row = get_db().execute(
                "SELECT value FROM settings WHERE key = 'ai_enabled'"
            ).fetchone()
            if row is not None:
                enabled = row["value"] == "1"
        except Exception:  # DB unavailable; fall back to config/env
            pass
    if not enabled:
        raise PermanentProcessingError(
            "AI features are disabled on this server (set AI_ENABLED=true)"
        )
    if not config.get("GROQ_API_KEY"):
        raise PermanentProcessingError(
            "GROQ_API_KEY is not configured on this server"
        )


def _groq_client(config: dict):
    """Lazily import and return a Groq client."""
    try:
        from groq import Groq
    except ImportError as exc:
        raise PermanentProcessingError(
            "Groq SDK is not installed on this server"
        ) from exc
    return Groq(api_key=config["GROQ_API_KEY"])


def ai_text_generate(
    config: dict, prompt: str, model: str | None = None, max_tokens: int = 1024
) -> str:
    """Generate text via Groq chat completion."""
    _require_ai_enabled(config)
    model = model or config["GROQ_TEXT_MODEL"]

    if not prompt or not prompt.strip():
        raise PermanentProcessingError("Prompt cannot be empty")
    if len(prompt) > config["MAX_AI_CHARS"]:
        raise PermanentProcessingError(
            f"Prompt exceeds {config['MAX_AI_CHARS']} characters"
        )

    client = _groq_client(config)
    try:
        with _ai_lock:
            completion = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt.strip()}],
                max_tokens=max_tokens,
                temperature=0.7,
            )
    except PermanentProcessingError:
        raise
    except Exception as exc:  # noqa: BLE001 - Groq raises varied errors
        raise PermanentProcessingError("AI text generation failed") from exc

    result = completion.choices[0].message.content or ""
    if not result.strip():
        raise PermanentProcessingError("AI produced no output")
    return result.strip()


def ai_speech_to_text(
    config: dict, audio_path: str, model: str | None = None, language: str | None = None
) -> str:
    """Transcribe audio via Groq Whisper (STT)."""
    _require_ai_enabled(config)
    model = model or config["GROQ_STT_MODEL"]

    source = Path(audio_path)
    if not source.is_file():
        raise PermanentProcessingError("Audio file is missing")

    client = _groq_client(config)
    try:
        with _ai_lock:
            with open(source, "rb") as audio_file:
                transcript = client.audio.transcriptions.create(
                    file=(source.name, audio_file),
                    model=model,
                    language=language,
                    response_format="text",
                )
    except PermanentProcessingError:
        raise
    except Exception as exc:  # noqa: BLE001 - Groq raises varied errors
        raise PermanentProcessingError("Speech-to-text failed") from exc

    result = str(transcript or "").strip()
    if not result:
        raise PermanentProcessingError("Speech-to-text produced no output")
    return result


def ai_image_recognize(
    config: dict,
    image_path: str,
    model: str | None = None,
    prompt: str | None = None,
) -> str:
    """Describe/recognize an image via Groq vision model (OCR-like)."""
    _require_ai_enabled(config)
    model = model or config["GROQ_VISION_MODEL"]

    source = Path(image_path)
    if not source.is_file():
        raise PermanentProcessingError("Image file is missing")

    import base64

    with open(source, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    ext = source.suffix.lower().lstrip(".")
    mime = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
    }.get(ext, "application/octet-stream")

    client = _groq_client(config)
    try:
        with _ai_lock:
            completion = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": prompt
                                or "Describe this image in detail. Extract any visible text.",
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{b64}"},
                            },
                        ],
                    }
                ],
                max_tokens=1024,
                temperature=0.3,
            )
    except PermanentProcessingError:
        raise
    except Exception as exc:  # noqa: BLE001 - Groq raises varied errors
        raise PermanentProcessingError("Image recognition failed") from exc

    result = completion.choices[0].message.content or ""
    if not result.strip():
        raise PermanentProcessingError("Image recognition produced no output")
    return result.strip()


def ai_capabilities(config: dict) -> dict:
    """Report whether AI is available and which models are configured.

    AI is enabled when either the ``AI_ENABLED`` env var/config is true or
    the ``ai_enabled`` setting in the settings table is "1" (the admin
    runtime toggle).  ``GROQ_API_KEY`` must always be configured.
    """
    enabled = bool(config.get("AI_ENABLED") and config.get("GROQ_API_KEY"))
    if not enabled:
        try:
            from .db import get_db

            row = get_db().execute(
                "SELECT value FROM settings WHERE key = 'ai_enabled'"
            ).fetchone()
            if row is not None and row["value"] == "1":
                enabled = bool(config.get("GROQ_API_KEY"))
        except Exception:  # DB unavailable; fall back to config/env
            pass
    return {
        "enabled": enabled,
        "text_model": config.get("GROQ_TEXT_MODEL"),
        "stt_model": config.get("GROQ_STT_MODEL"),
        "vision_model": config.get("GROQ_VISION_MODEL"),
        "max_chars": config.get("MAX_AI_CHARS"),
    }
