import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

MODEL = "small"
HEADLESS = True
WINDOW_SIZE = (1420, 980)
TRANSCRIPTION_BACKEND = "groq"
REQUEST_INTERVAL = 5.0
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_TRANSCRIPTION_SECONDS = 1800
STORAGE = Path(__file__).resolve().parent / "storage"

SESSIONS = STORAGE / "sessions"
DOWNLOADS = STORAGE / "downloads"
MODELS = STORAGE / "models"
DATABASE = STORAGE / "openfeed.db"

SETTINGS = {
    "storage": STORAGE,
    "model": MODEL,
    "transcription_backend": TRANSCRIPTION_BACKEND,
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
