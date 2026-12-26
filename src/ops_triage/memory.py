"""Split long-term memory persisted in SQLite.

- team_memory: shared operational knowledge, visible to every run.
- user_memory: per-user preferences, keyed by user_id and never shared across users.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ops_triage.contracts import utc_now_iso


class MemoryStore:
    def __init__(self, db_path: str | Path) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS team_memory (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_memory (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, key)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def get_team(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM team_memory ORDER BY key").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def set_team(self, key: str, value: Any) -> dict[str, Any]:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO team_memory (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), utc_now_iso()),
            )
        return self.get_team()

    def get_user(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM user_memory WHERE user_id = ? ORDER BY key", (user_id,)
            ).fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def set_user(self, user_id: str, key: str, value: Any) -> dict[str, Any]:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO user_memory (user_id, key, value, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (user_id, key, json.dumps(value, ensure_ascii=False), utc_now_iso()),
            )
        return self.get_user(user_id)
