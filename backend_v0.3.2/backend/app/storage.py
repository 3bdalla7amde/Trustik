"""Transactional analysis history and success cache."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import AnalyzeResponse


KEEP_ROWS = 5000


class AnalysisStorage:
    def __init__(self, path):
        if path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute("""CREATE TABLE IF NOT EXISTS analyses (
            id INTEGER PRIMARY KEY, cache_key TEXT, video_id TEXT, recorded_at TEXT,
            status TEXT, result TEXT)""")
        self.db.execute('CREATE INDEX IF NOT EXISTS analysis_cache ON analyses(cache_key, id)')
        self.db.execute("""CREATE TABLE IF NOT EXISTS provider_attempts (
            id TEXT PRIMARY KEY, job_id TEXT, project TEXT, provider TEXT NOT NULL,
            model TEXT, stage TEXT, attempt_number INTEGER, started REAL NOT NULL,
            finished REAL, outcome TEXT NOT NULL, usage TEXT, analysis_id TEXT, retry_of TEXT
        )""")
        self.db.execute('CREATE INDEX IF NOT EXISTS provider_attempt_window ON provider_attempts(started, project)')
        self.db.commit()

    def get(self, key):
        row = self.db.execute(
            "SELECT result, recorded_at FROM analyses WHERE cache_key=? AND status IN ('completed','no_checkable_claims') ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        return (AnalyzeResponse.model_validate_json(row[0]), row[1]) if row else None

    def write(self, key, response):
        self.db.execute(
            'INSERT INTO analyses(cache_key, video_id, recorded_at, status, result) VALUES(?,?,?,?,?)',
            (key, response.video_id, datetime.now(timezone.utc).isoformat(), response.status, response.model_dump_json()),
        )
        # Bounded history: every attempt stores a full response, so the table would otherwise grow forever.
        self.db.execute('DELETE FROM analyses WHERE id <= (SELECT MAX(id) FROM analyses) - ?', (KEEP_ROWS,))

    def save(self, key, response):
        with self.db:
            self.write(key, response)
