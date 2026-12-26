"""Tool gateway: the only component that touches credentials and performs side effects.

The MCP server delegates every tool call to this gateway; it never receives the downstream token.
Write actions are guarded by a persistent idempotency store so that re-running a
step after a crash or restart never executes the same remediation twice.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

from ops_triage.contracts import utc_now_iso
from ops_triage.scenarios import SCENARIOS

AGENT_CALLER_ID = "ops-triage-agent"

# Which callers may run which tools. Remediation actions are writes.
_POLICY: dict[str, set[str]] = {
    AGENT_CALLER_ID: {"read_logs", "search_runbooks", "restart_service", "rollback_deployment", "purge_temp_logs"},
}

_WRITE_ACTIONS = {"restart_service", "rollback_deployment", "purge_temp_logs"}


class GatewayError(RuntimeError):
    pass


class PolicyDenied(GatewayError):
    pass


class ToolGateway:
    def __init__(self, db_path: str | Path, api_token: str) -> None:
        self._db_path = str(db_path)
        self.__api_token = api_token  # never returned, never logged
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS idempotency_store (
                idempotency_key TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                status TEXT NOT NULL,
                executed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS remediation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                executed_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- policy -----------------------------------------------------------------
    def _authorize(self, caller_id: str, tool: str) -> None:
        if tool not in _POLICY.get(caller_id, set()):
            raise PolicyDenied(f"caller '{caller_id}' is not allowed to use '{tool}'")

    def _downstream_headers(self) -> dict[str, str]:
        """Attaches the credential for the (simulated) downstream ops API. Stays inside the gateway."""
        return {"Authorization": f"Bearer {self.__api_token}"}

    # -- read tools -------------------------------------------------------------
    def read_logs(self, scenario_id: str, *, caller_id: str = AGENT_CALLER_ID) -> dict[str, Any]:
        self._authorize(caller_id, "read_logs")
        scenario = SCENARIOS.get(scenario_id)
        if scenario is None:
            raise GatewayError(f"unknown scenario_id: {scenario_id}")
        return {
            "scenario_id": scenario.scenario_id,
            "service": scenario.service,
            "logs": list(scenario.logs),
            "metrics": dict(scenario.metrics),
        }

    def search_runbooks(self, query: str, top_k: int, store: Any, *, caller_id: str = AGENT_CALLER_ID) -> list[dict[str, Any]]:
        self._authorize(caller_id, "search_runbooks")
        if not query or not query.strip():
            raise GatewayError("query is required")
        return [e.model_dump() for e in store.search(query, top_k)]

    # -- write tools ------------------------------------------------------------
    def execute_remediation(
        self,
        action: str,
        target: str,
        idempotency_key: str,
        caller_id: str = AGENT_CALLER_ID,
    ) -> dict[str, Any]:
        self._authorize(caller_id, action)
        if action not in _WRITE_ACTIONS:
            raise GatewayError(f"unsupported action: {action}")
        if not idempotency_key:
            raise GatewayError("idempotency_key is required for write actions")

        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM idempotency_store WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if row is not None:
                return {
                    "receipt_id": row["receipt_id"],
                    "idempotency_key": row["idempotency_key"],
                    "action": row["action"],
                    "target": row["target"],
                    "status": row["status"],
                    "executed_at": row["executed_at"],
                    "replayed": True,
                }

            # Simulated downstream call: the token is attached here and nowhere else.
            _ = self._downstream_headers()
            receipt_id = f"rcpt_{uuid4().hex[:12]}"
            executed_at = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    "INSERT INTO remediation_log (idempotency_key, action, target, executed_at) VALUES (?, ?, ?, ?)",
                    (idempotency_key, action, target, executed_at),
                )
                self._conn.execute(
                    "INSERT INTO idempotency_store (idempotency_key, action, target, receipt_id, status, executed_at)"
                    " VALUES (?, ?, ?, ?, 'executed', ?)",
                    (idempotency_key, action, target, receipt_id, executed_at),
                )
            return {
                "receipt_id": receipt_id,
                "idempotency_key": idempotency_key,
                "action": action,
                "target": target,
                "status": "executed",
                "executed_at": executed_at,
                "replayed": False,
            }

    # -- inspection (tests / demo) ---------------------------------------------
    def execution_count(self, idempotency_key: str | None = None) -> int:
        if idempotency_key is None:
            return int(self._conn.execute("SELECT COUNT(*) FROM remediation_log").fetchone()[0])
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM remediation_log WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()[0]
        )
