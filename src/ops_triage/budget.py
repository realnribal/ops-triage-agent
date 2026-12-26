"""Persisted step and LLM budget limits. Checks happen before any provider call."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops_triage.config import Settings


class BudgetExceeded(RuntimeError):
    """Daily or per-run LLM quota or budget would be exceeded."""


class StepLimitExceeded(RuntimeError):
    """The run tried to execute more graph steps than allowed."""


def utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def estimate_cost(prompt_tokens: int, completion_tokens: int, settings: Settings) -> float:
    return round(
        (prompt_tokens / 1_000_000) * settings.llm_price_input_per_mtok
        + (completion_tokens / 1_000_000) * settings.llm_price_output_per_mtok,
        8,
    )


def tokens_from_text(text: str) -> int:
    return max(1, len(text) // 4)


class BudgetLedger:
    def __init__(self, db_path: str | Path, settings: Settings) -> None:
        self.settings = settings
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage_daily (
                day TEXT PRIMARY KEY,
                llm_calls INTEGER NOT NULL,
                prompt_tokens INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL,
                cost_usd REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS run_budget (
                run_id TEXT PRIMARY KEY,
                steps INTEGER NOT NULL,
                llm_calls INTEGER NOT NULL,
                prompt_tokens INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                execute_started INTEGER NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _run_row(self, run_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM run_budget WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO run_budget (run_id, steps, llm_calls, prompt_tokens, completion_tokens, cost_usd, execute_started)"
                " VALUES (?, 0, 0, 0, 0, 0, 0)",
                (run_id,),
            )
            row = self._conn.execute("SELECT * FROM run_budget WHERE run_id = ?", (run_id,)).fetchone()
        return row

    def _day_row(self, day: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM usage_daily WHERE day = ?", (day,)).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO usage_daily (day, llm_calls, prompt_tokens, completion_tokens, cost_usd) VALUES (?, 0, 0, 0, 0)",
                (day,),
            )
            row = self._conn.execute("SELECT * FROM usage_daily WHERE day = ?", (day,)).fetchone()
        return row

    def begin_step(self, run_id: str, step: str) -> None:
        """Count a graph step. The human-approval resume of execute_action is the same step."""
        with self._lock, self._conn:
            row = self._run_row(run_id)
            if step == "execute_action" and row["execute_started"]:
                return
            steps = int(row["steps"]) + 1
            if steps > self.settings.max_steps_per_run:
                raise StepLimitExceeded(
                    f"step_limit_exceeded: run exceeded MAX_STEPS_PER_RUN ({self.settings.max_steps_per_run})"
                )
            execute_started = 1 if step == "execute_action" else int(row["execute_started"])
            self._conn.execute(
                "UPDATE run_budget SET steps = ?, execute_started = ? WHERE run_id = ?",
                (steps, execute_started, run_id),
            )

    def authorize_llm_call(self, run_id: str) -> None:
        with self._lock, self._conn:
            run = self._run_row(run_id)
            day = self._day_row(utc_day())
            if int(run["llm_calls"]) >= self.settings.max_llm_calls_per_run:
                raise BudgetExceeded(
                    f"budget_exceeded: run reached MAX_LLM_CALLS_PER_RUN ({self.settings.max_llm_calls_per_run})"
                )
            if int(day["llm_calls"]) >= self.settings.max_daily_llm_calls:
                raise BudgetExceeded(
                    f"budget_exceeded: daily LLM call limit reached ({self.settings.max_daily_llm_calls})"
                )
            if float(day["cost_usd"]) >= self.settings.max_daily_budget_usd:
                raise BudgetExceeded(
                    f"budget_exceeded: daily budget reached ({self.settings.max_daily_budget_usd:.2f} USD)"
                )

    def record_llm_call(self, run_id: str, prompt_tokens: int, completion_tokens: int) -> float:
        cost = estimate_cost(prompt_tokens, completion_tokens, self.settings)
        with self._lock, self._conn:
            self._run_row(run_id)
            day = utc_day()
            self._day_row(day)
            self._conn.execute(
                "UPDATE run_budget SET llm_calls = llm_calls + 1, prompt_tokens = prompt_tokens + ?,"
                " completion_tokens = completion_tokens + ?, cost_usd = cost_usd + ? WHERE run_id = ?",
                (prompt_tokens, completion_tokens, cost, run_id),
            )
            self._conn.execute(
                "UPDATE usage_daily SET llm_calls = llm_calls + 1, prompt_tokens = prompt_tokens + ?,"
                " completion_tokens = completion_tokens + ?, cost_usd = cost_usd + ? WHERE day = ?",
                (prompt_tokens, completion_tokens, cost, day),
            )
        return cost

    def run_usage(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM run_budget WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return {"steps": 0, "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
        return {
            "steps": int(row["steps"]),
            "llm_calls": int(row["llm_calls"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "cost_usd": float(row["cost_usd"]),
        }

    def daily_usage(self) -> dict[str, Any]:
        day = utc_day()
        with self._lock, self._conn:
            row = self._day_row(day)
            self._conn.commit()
        return {
            "day": day,
            "llm_calls": int(row["llm_calls"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "cost_usd": round(float(row["cost_usd"]), 8),
            "limits": {
                "max_steps_per_run": self.settings.max_steps_per_run,
                "max_llm_calls_per_run": self.settings.max_llm_calls_per_run,
                "max_daily_llm_calls": self.settings.max_daily_llm_calls,
                "max_daily_budget_usd": self.settings.max_daily_budget_usd,
            },
        }
