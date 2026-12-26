"""Unified contracts shared by every entry surface and the agent core."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["web", "webhook"]
ActionName = Literal["restart_service", "rollback_deployment", "purge_temp_logs"]
RiskLevel = Literal["low", "medium", "high"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    NOT_FOUND = "not_found"


class AgentRequest(BaseModel):
    """Single input format produced by every adapter (web chat, alert webhook, ...)."""

    run_id: str = Field(default_factory=lambda: new_id("run"))
    conversation_id: str = Field(default_factory=lambda: new_id("conv"))
    user_id: str = "anonymous"
    source: Source
    message: str
    scenario_id: str


class ApprovalDecision(BaseModel):
    approved: bool
    reviewer: str = "anonymous-reviewer"
    comment: str | None = None


class ActionProposal(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: ActionName
    target: str = Field(min_length=1)
    risk_level: RiskLevel
    rationale: str = Field(min_length=1)
    rollback_note: str = ""
    requires_approval: bool = True


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    root_cause: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    cited_runbooks: list[str] = Field(default_factory=list)
    summary: str = ""
    analyzer: str = ""


class LLMTriageOutput(BaseModel):
    """Strict schema the LLM must return: diagnosis (with cited runbooks) + proposal."""

    model_config = ConfigDict(extra="ignore")

    diagnosis: Diagnosis
    proposal: ActionProposal


class RunbookExcerpt(BaseModel):
    runbook: str
    section: str
    excerpt: str
    distance: float | None = None


class ExecutionReceipt(BaseModel):
    receipt_id: str
    idempotency_key: str
    action: str
    target: str
    status: Literal["executed"]
    executed_at: str
    replayed: bool = False


class RunTraceEvent(BaseModel):
    step: str
    event: str
    at: str = Field(default_factory=utc_now_iso)
    detail: dict[str, Any] = Field(default_factory=dict)


class EvalScore(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    checks: dict[str, bool]
    passed: int
    total: int


class RunView(BaseModel):
    """Public view of a run, rebuilt from the queue row and the persisted checkpoint."""

    run_id: str
    status: RunStatus
    conversation_id: str | None = None
    user_id: str | None = None
    source: str | None = None
    scenario_id: str | None = None
    priority: int | None = None
    queue_position: int | None = None
    error: str | None = None
    diagnosis: Diagnosis | None = None
    proposal: ActionProposal | None = None
    runbooks: list[RunbookExcerpt] = Field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    decision: ApprovalDecision | None = None
    execution: ExecutionReceipt | None = None
    trace: list[RunTraceEvent] = Field(default_factory=list)
    eval_score: EvalScore | None = None


class MemoryEntry(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    value: Any


class QueueItem(BaseModel):
    run_id: str
    conversation_id: str
    user_id: str
    source: str
    scenario_id: str
    priority: int
    status: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
