"""Run service: queue, worker, checkpointer, MCP tool client, LLM diagnoser and memory.

Everything durable lives in one SQLite file (LangGraph checkpoints, task queue, team/user
memory, gateway idempotency store), so a brand-new service instance pointed at the same
file can resume paused runs.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from ops_triage.agent.diagnosis import LLMDiagnoser
from ops_triage.agent.graph import build_graph
from ops_triage.budget import BudgetLedger
from ops_triage.config import Settings, load_settings
from ops_triage.contracts import AgentRequest, ApprovalDecision, RunStatus, RunView
from ops_triage.evals.online import score_run
from ops_triage.guardrails import redact_text
from ops_triage.gateway.tool_gateway import ToolGateway
from ops_triage.mcp_client import MCPToolClient
from ops_triage.memory import MemoryStore
from ops_triage.queue import TaskQueue
from ops_triage.rag.runbook_store import RunbookStore
from ops_triage.telemetry import Telemetry

logger = logging.getLogger(__name__)


class RunNotFoundError(KeyError):
    pass


class RunNotWaitingError(RuntimeError):
    pass


class TriageService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        db_path = settings.checkpoint_db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self._saver_conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self.checkpointer = SqliteSaver(self._saver_conn)
        self.checkpointer.setup()
        self.queue = TaskQueue(db_path)
        self.memory = MemoryStore(db_path)
        # Inspection handle for the idempotency store (tools themselves are called through MCP).
        self.gateway = ToolGateway(db_path, settings.gateway_api_token)
        self.runbooks = RunbookStore(settings.chroma_db_path, settings.runbooks_dir)
        self.runbooks.index_runbooks()
        self.mcp = MCPToolClient(settings)
        self.budget = BudgetLedger(db_path, settings)
        self.telemetry = Telemetry(db_path)
        self.diagnoser = LLMDiagnoser(settings, self.budget)
        self.graph = build_graph(
            self.checkpointer, self.mcp, self.diagnoser, self.memory, self.budget, self.telemetry
        )

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "TriageService":
        return cls(settings or load_settings())

    def close(self) -> None:
        self.stop_worker()
        self.gateway.close()
        self.memory.close()
        self.queue.close()
        self.budget.close()
        self.telemetry.close()
        self._saver_conn.close()

    # -- worker -----------------------------------------------------------------
    def start_worker(self, poll_interval: float = 0.2) -> None:
        if self._worker and self._worker.is_alive():
            return
        self.queue.requeue_interrupted()
        self._stop.clear()
        self._worker = threading.Thread(target=self._worker_loop, args=(poll_interval,), daemon=True, name="triage-worker")
        self._worker.start()

    def stop_worker(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker:
            self._worker.join(timeout=30)
            self._worker = None

    def _worker_loop(self, poll_interval: float) -> None:
        while not self._stop.is_set():
            try:
                request = self.queue.claim_next()
            except Exception:  # pragma: no cover - defensive
                logger.exception("queue claim failed")
                request = None
            if request is None:
                self._wake.wait(poll_interval)
                self._wake.clear()
                continue
            self._process(request)

    def _process(self, request: AgentRequest) -> None:
        try:
            with self._lock:
                self.graph.invoke(request.model_dump(), self._config(request.run_id))
                status = self._checkpoint_status(request.run_id)
            self.queue.set_status(request.run_id, status)
        except Exception as exc:
            logger.warning("run %s failed: %s", request.run_id, exc)
            self.queue.set_status(request.run_id, "failed", error=f"{type(exc).__name__}: {exc}")

    # -- helpers ----------------------------------------------------------------
    @staticmethod
    def _config(run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}}

    def _checkpoint_status(self, run_id: str) -> str:
        snap = self.graph.get_state(self._config(run_id))
        interrupts = [i for task in snap.tasks for i in task.interrupts]
        if interrupts:
            return RunStatus.WAITING_APPROVAL.value
        return str(snap.values.get("status", "running")) if snap.values else "running"

    def _view(self, run_id: str) -> RunView:
        job = self.queue.get(run_id)
        snap = self.graph.get_state(self._config(run_id))
        if job is None and not snap.values:
            raise RunNotFoundError(run_id)

        values = dict(snap.values)
        pending = None
        if job and job["status"] in ("queued", "running", "failed") and not (
            job["status"] == "running" and snap.values and not snap.next
        ):
            status = RunStatus(job["status"])
        else:
            interrupts = [i for task in snap.tasks for i in task.interrupts]
            if interrupts:
                status = RunStatus.WAITING_APPROVAL
                value = interrupts[0].value
                pending = value if isinstance(value, dict) else {"value": value}
            else:
                raw = values.get("status", job["status"] if job else "running")
                status = RunStatus(raw) if raw in RunStatus._value2member_map_ else RunStatus.RUNNING

        base = job or {}
        view = RunView(
            run_id=run_id,
            status=status,
            conversation_id=values.get("conversation_id") or base.get("conversation_id"),
            user_id=values.get("user_id") or base.get("user_id"),
            source=values.get("source") or base.get("source"),
            scenario_id=values.get("scenario_id") or base.get("scenario_id"),
            priority=base.get("priority"),
            queue_position=self.queue.position(run_id),
            error=base.get("error"),
            diagnosis=values.get("diagnosis"),
            proposal=values.get("proposal"),
            runbooks=values.get("runbooks", []),
            pending_approval=pending,
            decision=values.get("decision"),
            execution=values.get("execution"),
            trace=values.get("trace", []),
        )
        view.eval_score = score_run(view, self.settings, self.budget.run_usage(run_id))
        return view

    def get_trace(self, run_id: str) -> dict[str, Any]:
        view = self.get_run(run_id)
        return self.telemetry.export_run(run_id, view.status.value)

    # -- operations -------------------------------------------------------------
    def submit(self, request: AgentRequest) -> RunView:
        if self.queue.get(request.run_id):
            raise ValueError(f"run_id already exists: {request.run_id}")
        # Mask before the request is persisted, so raw PII never lands in the queue or checkpoints.
        safe_message, _ = redact_text(request.message)
        request = request.model_copy(update={"message": safe_message})
        self.queue.enqueue(request)
        self._wake.set()
        return self.get_run(request.run_id)

    def wait_until_settled(self, run_id: str, timeout: float = 120.0) -> RunView:
        deadline = time.monotonic() + timeout
        while True:
            view = self.get_run(run_id)
            if view.status not in (RunStatus.QUEUED, RunStatus.RUNNING):
                return view
            if time.monotonic() > deadline:
                return view
            time.sleep(0.1)

    def get_run(self, run_id: str) -> RunView:
        with self._lock:
            return self._view(run_id)

    def decide(self, run_id: str, decision: ApprovalDecision) -> RunView:
        with self._lock:
            view = self._view(run_id)
            if view.status != RunStatus.WAITING_APPROVAL:
                raise RunNotWaitingError(
                    f"run {run_id} is '{view.status.value}', not waiting for approval"
                )
            try:
                self.graph.invoke(Command(resume=decision.model_dump()), self._config(run_id))
            except Exception as exc:
                self.queue.set_status(run_id, "failed", error=f"{type(exc).__name__}: {exc}")
                raise
            final = self._checkpoint_status(run_id)
            self.queue.set_status(run_id, final)
            self._wake.set()  # the conversation lock is released; wake the worker
            return self._view(run_id)
