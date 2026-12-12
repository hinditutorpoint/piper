import os
import shutil
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.environ.get("PIPER_MODELS_DIR", os.path.join(BASE_DIR, "models"))

MODELS = [
    (
        os.path.join("hi_IN", "hi_IN-pratham-medium.onnx"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/pratham/medium/hi_IN-pratham-medium.onnx",
    ),
    (
        os.path.join("hi_IN", "hi_IN-pratham-medium.onnx.json"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/pratham/medium/hi_IN-pratham-medium.onnx.json",
    ),
    (
        os.path.join("en_US", "en_US-lessac-medium.onnx"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx",
    ),
    (
        os.path.join("en_US", "en_US-lessac-medium.onnx.json"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json",
    ),
    (
        os.path.join("hi_IN", "hi_IN-priyamvada-medium.onnx"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx",
    ),
    (
        os.path.join("hi_IN", "hi_IN-priyamvada-medium.onnx.json"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx.json",
    ),
    (
        os.path.join("hi_IN", "hi_IN-rohan-medium.onnx"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/rohan/medium/hi_IN-rohan-medium.onnx",
    ),
    (
        os.path.join("hi_IN", "hi_IN-rohan-medium.onnx.json"),
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/hi/hi_IN/rohan/medium/hi_IN-rohan-medium.onnx.json",
    ),
]


def download_missing_models() -> None:
    for rel_path, url in MODELS:
        dest = os.path.join(MODELS_DIR, rel_path)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            continue

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        print(f"Downloading {rel_path}...")
        tmp_dest = f"{dest}.tmp"
        try:
            with urllib.request.urlopen(url, timeout=60) as resp, open(tmp_dest, "wb") as out:
                shutil.copyfileobj(resp, out, length=1024 * 1024)
            os.replace(tmp_dest, dest)
            print(f"Downloaded {rel_path}")
        except Exception:
            if os.path.exists(tmp_dest):
                os.remove(tmp_dest)
            raise


if __name__ == "__main__":
    download_missing_models()
