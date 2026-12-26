"""Persistent SQLite task queue with priorities and a per-conversation lock.

- /chat jobs get priority 1 (live user), /webhooks/alert jobs get priority 5 (background).
- Only one active run (running or waiting_approval) per conversation_id.
- Jobs survive restarts because they live in the same SQLite file as the checkpoints.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ops_triage.contracts import AgentRequest, utc_now_iso

PRIORITY_BY_SOURCE = {"web": 1, "webhook": 5}
ACTIVE_STATUSES = ("running", "waiting_approval")


class TaskQueue:
    def __init__(self, db_path: str | Path) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_queue (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL UNIQUE,
                conversation_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                source TEXT NOT NULL,
                scenario_id TEXT NOT NULL,
                priority INTEGER NOT NULL,
                status TEXT NOT NULL,
                request_json TEXT NOT NULL,
                error TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            )
            """
        )

    def close(self) -> None:
        self._conn.close()

    def enqueue(self, request: AgentRequest) -> dict[str, Any]:
        priority = PRIORITY_BY_SOURCE.get(request.source, 5)
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_queue (run_id, conversation_id, user_id, source, scenario_id, priority, status,"
                " request_json, created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                (
                    request.run_id,
                    request.conversation_id,
                    request.user_id,
                    request.source,
                    request.scenario_id,
                    priority,
                    request.model_dump_json(),
                    utc_now_iso(),
                ),
            )
        return self.get(request.run_id)  # type: ignore[return-value]

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM task_queue WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def claim_next(self) -> AgentRequest | None:
        """Atomically pick the best queued job whose conversation has no active run."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT q.* FROM task_queue q
                    WHERE q.status = 'queued'
                      AND NOT EXISTS (
                        SELECT 1 FROM task_queue a
                        WHERE a.conversation_id = q.conversation_id
                          AND a.status IN ('running', 'waiting_approval')
                      )
                    ORDER BY q.priority ASC, q.seq ASC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    "UPDATE task_queue SET status = 'running', started_at = ? WHERE run_id = ?",
                    (utc_now_iso(), row["run_id"]),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return AgentRequest.model_validate(json.loads(row["request_json"]))

    def set_status(self, run_id: str, status: str, error: str | None = None) -> None:
        finished = utc_now_iso() if status in ("completed", "rejected", "failed") else None
        with self._lock:
            self._conn.execute(
                "UPDATE task_queue SET status = ?, error = COALESCE(?, error),"
                " finished_at = COALESCE(?, finished_at) WHERE run_id = ?",
                (status, error, finished, run_id),
            )

    def requeue_interrupted(self) -> int:
        """On startup, jobs left 'running' by a crash go back to 'queued' (checkpoints make this safe)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE task_queue SET status = 'queued', started_at = NULL WHERE status = 'running'"
            )
            return cur.rowcount

    def position(self, run_id: str) -> int | None:
        row = self.get(run_id)
        if not row or row["status"] != "queued":
            return None
        with self._lock:
            n = self._conn.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status = 'queued'"
                " AND (priority < ? OR (priority = ? AND seq < ?))",
                (row["priority"], row["priority"], row["seq"]),
            ).fetchone()[0]
        return int(n) + 1

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, run_id, conversation_id, user_id, source, scenario_id, priority, status,"
                " created_at, started_at, finished_at, error FROM task_queue"
                " ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,"
                " priority ASC, seq ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
