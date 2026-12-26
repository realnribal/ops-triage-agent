"""OpenTelemetry spans for graph nodes and MCP tool calls, persisted in SQLite."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from langgraph.errors import GraphBubbleUp
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode


class SqliteSpanExporter(SpanExporter):
    def __init__(self, db_path: str | Path) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS otel_traces (
                run_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS otel_spans (
                span_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                name TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                status TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def export(self, spans: Any) -> SpanExportResult:
        with self._lock, self._conn:
            for span in spans:
                if not isinstance(span, ReadableSpan):
                    continue
                attrs = dict(span.attributes or {})
                run_id = str(attrs.get("run_id") or "")
                if not run_id:
                    continue
                trace_id = format(span.context.trace_id, "032x")
                span_id = format(span.context.span_id, "016x")
                status = str(attrs.get("status") or ("error" if span.status.status_code == StatusCode.ERROR else "ok"))
                self._conn.execute(
                    "INSERT OR REPLACE INTO otel_traces (run_id, trace_id) VALUES (?, ?)",
                    (run_id, trace_id),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO otel_spans"
                    " (span_id, trace_id, run_id, name, latency_ms, input_tokens, output_tokens, cost_usd, status)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        span_id,
                        trace_id,
                        run_id,
                        span.name,
                        float(attrs.get("latency_ms") or 0),
                        int(attrs.get("input_tokens") or 0),
                        int(attrs.get("output_tokens") or 0),
                        float(attrs.get("cost_usd") or 0),
                        status,
                    ),
                )
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self._conn.close()


class Telemetry:
    def __init__(self, db_path: str | Path) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path)
        self._exporter = SqliteSpanExporter(db_path)
        self._provider = TracerProvider()
        self._provider.add_span_processor(SimpleSpanProcessor(self._exporter))
        self._tracer = self._provider.get_tracer("ops-triage-agent")

    def close(self) -> None:
        self._provider.shutdown()

    @contextmanager
    def span(self, name: str, run_id: str) -> Iterator[Any]:
        started = time.perf_counter()
        with self._tracer.start_as_current_span(name) as span:
            span.set_attribute("run_id", run_id)
            span.set_attribute("step", name)
            span.set_attribute("input_tokens", 0)
            span.set_attribute("output_tokens", 0)
            span.set_attribute("cost_usd", 0.0)
            try:
                yield span
            except GraphBubbleUp:
                # interrupt() pauses the graph; this is not a failed step.
                span.set_attribute("status", "ok")
                span.set_status(Status(StatusCode.OK))
                raise
            except Exception:
                span.set_attribute("status", "error")
                span.set_status(Status(StatusCode.ERROR))
                raise
            else:
                span.set_attribute("status", "ok")
                span.set_status(Status(StatusCode.OK))
            finally:
                span.set_attribute("latency_ms", round((time.perf_counter() - started) * 1000, 2))

    def export_run(self, run_id: str, status: str) -> dict[str, Any]:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            trace = conn.execute("SELECT trace_id FROM otel_traces WHERE run_id = ?", (run_id,)).fetchone()
            rows = conn.execute(
                "SELECT name, latency_ms, input_tokens, output_tokens, cost_usd, status"
                " FROM otel_spans WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        finally:
            conn.close()
        spans = [
            {
                "name": row["name"],
                "latency_ms": row["latency_ms"],
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "estimated_cost_usd": row["cost_usd"],
                "status": row["status"],
            }
            for row in rows
        ]
        errors = sum(1 for span in spans if span["status"] == "error")
        return {
            "trace_id": trace["trace_id"] if trace else None,
            "run_id": run_id,
            "status": status,
            "total_latency_ms": round(sum(span["latency_ms"] for span in spans), 2),
            "input_tokens": sum(span["input_tokens"] for span in spans),
            "output_tokens": sum(span["output_tokens"] for span in spans),
            "estimated_cost_usd": round(sum(span["estimated_cost_usd"] for span in spans), 8),
            "failure_rate": round(errors / len(spans), 4) if spans else 0.0,
            "spans": spans,
        }
