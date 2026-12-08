from config import SETTINGS
from pathlib import Path


def create_settings(storage, **overrides):
    settings = {
        **SETTINGS,
        "storage": storage,
        "sessions": storage / "sessions",
        "downloads": storage / "downloads",
        "models": storage / "models",
        "database": storage / "openfeed.db",
    }
    settings.update(overrides)
    return settings


def stdio_script(settings):
    root = Path(__file__).resolve().parents[1]
    script = settings["storage"] / "test_server.py"
    script.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(root)!r})\n"
        "from config import SETTINGS\n"
        f"storage = Path({str(settings['storage'])!r})\n"
        "SETTINGS.update(storage=storage, sessions=storage/'sessions', "
        "downloads=storage/'downloads', models=storage/'models', database=storage/'openfeed.db')\n"
        "from server import main\nmain()\n",
        encoding="utf-8",
    )
    return script
