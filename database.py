import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path

    def connect(self):
        self.path.parent.mkdir(
            parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700
        )
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        if os.name != "nt":
            self.path.chmod(0o600)
        return connection

    def initialize(self) -> None:
        with closing(self.connect()) as connection, connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS content (
                    id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transcripts (
                    cache_key TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS media_downloads (
                    content_id TEXT NOT NULL,
                    media_index INTEGER NOT NULL,
                    source_key TEXT NOT NULL,
                    data TEXT NOT NULL,
                    PRIMARY KEY (content_id, media_index)
                );
            """)

    def save_content(self, content: dict) -> dict:
        content = {**content, "fetched_at": utc_now()}
        with closing(self.connect()) as connection, connection:
            connection.execute(
                """INSERT INTO content VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   url=excluded.url, data=excluded.data, fetched_at=excluded.fetched_at""",
                (
                    content["id"],
                    content.get("platform", content["id"].split(":", 1)[0]),
                    content["url"],
                    json.dumps(content, ensure_ascii=False),
                    content["fetched_at"],
                ),
            )
        return content

    def get_content(self, content_id: str) -> dict | None:
        with closing(self.connect()) as connection, connection:
            row = connection.execute(
                "SELECT data FROM content WHERE id = ?", (content_id,)
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def list_content(self, limit: int = 20, offset: int = 0) -> list[dict]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit must be 1–100 and offset must be nonnegative.")
        with closing(self.connect()) as connection, connection:
            rows = connection.execute(
                """SELECT id, platform, url, fetched_at FROM content
                   ORDER BY fetched_at DESC, id LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_transcript(self, cache_key: str) -> dict | None:
        with closing(self.connect()) as connection, connection:
            row = connection.execute(
                "SELECT data FROM transcripts WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def get_download(
        self, content_id: str, media_index: int, source_key: str
    ) -> dict | None:
        with closing(self.connect()) as connection, connection:
            row = connection.execute(
                "SELECT data FROM media_downloads WHERE content_id = ? AND media_index = ? AND source_key = ?",
                (content_id, media_index, source_key),
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def save_download(
        self, content_id: str, media_index: int, source_key: str, data: dict
    ) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO media_downloads VALUES (?, ?, ?, ?)",
                (
                    content_id,
                    media_index,
                    source_key,
                    json.dumps(data, ensure_ascii=False),
                ),
            )

    def save_transcript(self, cache_key: str, transcript: dict) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO transcripts VALUES (?, ?, ?)",
                (cache_key, json.dumps(transcript, ensure_ascii=False), utc_now()),
            )
