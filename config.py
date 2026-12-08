import os
from pathlib import Path

STORAGE = Path(__file__).resolve().parent / "storage"
MODEL = os.environ.get("OPENFEED_MODEL", "small")
HEADLESS = os.environ.get("OPENFEED_HEADLESS", "0") == "1"
WINDOW_SIZE = (1420, 980)
REQUEST_INTERVAL = 5.0
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_TRANSCRIPTION_SECONDS = 1800

SESSIONS = STORAGE / "sessions"
DOWNLOADS = STORAGE / "downloads"
MODELS = STORAGE / "models"
DATABASE = STORAGE / "openfeed.db"

SETTINGS = {
    "storage": STORAGE,
    "model": MODEL,
    "headless": HEADLESS,
    "window_size": WINDOW_SIZE,
    "request_interval": REQUEST_INTERVAL,
    "max_download_bytes": MAX_DOWNLOAD_BYTES,
    "max_transcription_seconds": MAX_TRANSCRIPTION_SECONDS,
    "sessions": SESSIONS,
    "downloads": DOWNLOADS,
    "models": MODELS,
    "database": DATABASE,
}
