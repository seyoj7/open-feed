from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

STORAGE = Path("storage").absolute()
SESSIONS = STORAGE / "sessions"
DOWNLOADS = STORAGE / "downloads"
MODELS = STORAGE / "models"
DATABASE = STORAGE / "openfeed.db"

MODEL = "small"
TRANSCRIPTION_BACKEND = "groq"
HEADLESS = False
WINDOW_SIZE = (1420, 980)
REQUEST_INTERVAL = 5.0
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_TRANSCRIPTION_SECONDS = 1800