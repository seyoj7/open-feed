import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from database import Database


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "nested" / "openfeed.db"
        self.db = Database(self.db_path)
        self.db.initialize()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_initialize_creates_tables_and_is_idempotent(self) -> None:
        self.db.initialize()
        with self.db.connect() as connection:
            tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertEqual(tables, {"content", "transcripts", "media_downloads"})

    def test_save_and_get_content_upsert_and_missing(self) -> None:
        self.assertIsNone(self.db.get_content("instagram:missing"))

        saved = self.db.save_content(
            {
                "id": "instagram:abc",
                "url": "https://www.instagram.com/p/abc/",
                "caption": "Hello 世界",
            }
        )
        self.assertIn("fetched_at", saved)
        self.assertEqual(self.db.get_content("instagram:abc"), saved)

        updated = self.db.save_content(
            {
                "id": "instagram:abc",
                "platform": "instagram",
                "url": "https://www.instagram.com/reel/abc/",
                "caption": "Updated",
            }
        )
        self.assertEqual(self.db.get_content("instagram:abc"), updated)

    def test_list_content_ordering_pagination_and_validation(self) -> None:
        with patch("database.utc_now", side_effect=["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00+00:00"]):
            self.db.save_content({"id": "instagram:1", "url": "https://www.instagram.com/p/1/"})
            self.db.save_content({"id": "instagram:3", "url": "https://www.instagram.com/p/3/"})
            self.db.save_content({"id": "instagram:2", "url": "https://www.instagram.com/p/2/"})

        items = self.db.list_content(limit=2, offset=0)
        self.assertEqual([item["id"] for item in items], ["instagram:2", "instagram:3"])

        next_items = self.db.list_content(limit=2, offset=2)
        self.assertEqual([item["id"] for item in next_items], ["instagram:1"])

        for limit, offset in [(0, 0), (101, 0), (10, -1)]:
            with self.assertRaises(ValueError):
                self.db.list_content(limit=limit, offset=offset)

    def test_save_and_get_transcript(self) -> None:
        self.assertIsNone(self.db.get_transcript("missing"))

        transcript = {"text": "Sample speech", "language": "en"}
        self.db.save_transcript("key-1", transcript)
        self.assertEqual(self.db.get_transcript("key-1"), transcript)

        updated = {"text": "Updated speech", "language": "en"}
        self.db.save_transcript("key-1", updated)
        self.assertEqual(self.db.get_transcript("key-1"), updated)

    def test_save_and_get_download(self) -> None:
        self.assertIsNone(self.db.get_download("instagram:abc", 0, "src-1"))

        payload = {"path": "storage/downloads/video.mp4", "bytes": 1234}
        self.db.save_download("instagram:abc", 0, "src-1", payload)
        self.assertEqual(self.db.get_download("instagram:abc", 0, "src-1"), payload)
        self.assertIsNone(self.db.get_download("instagram:abc", 0, "src-other"))

        replaced = {"path": "storage/downloads/video2.mp4", "bytes": 5678}
        self.db.save_download("instagram:abc", 0, "src-2", replaced)
        self.assertEqual(self.db.get_download("instagram:abc", 0, "src-2"), replaced)
        self.assertIsNone(self.db.get_download("instagram:abc", 0, "src-1"))

    def test_connect_rolls_back_and_closes_on_error(self) -> None:
        opened: list[sqlite3.Connection] = []
        real_connect = sqlite3.connect

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        with patch("database.sqlite3.connect", side_effect=tracking_connect):
            with self.assertRaises(RuntimeError):
                with self.db.connect() as connection:
                    connection.execute(
                        "INSERT INTO transcripts VALUES (?, ?, ?)",
                        ("rolled-back", "{}", "2026-01-01T00:00:00+00:00"),
                    )
                    raise RuntimeError("boom")

        self.assertIsNone(self.db.get_transcript("rolled-back"))
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")


if __name__ == "__main__":
    unittest.main()
