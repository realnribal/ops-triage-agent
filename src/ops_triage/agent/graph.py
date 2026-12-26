"""LangGraph workflow:
collect_logs -> search_runbooks -> load_memory -> diagnose -> propose_remediation -> execute_action.

All tool calls go through the FastMCP server (MCPToolClient).
The diagnose node calls the real open-weight LLM.
execute_action calls interrupt() first, so the run is checkpointed and paused
until a human approves or rejects it through the API.
"""

from __future__ import annotations

import operator
import time
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from ops_triage.agent.diagnosis import LLMDiagnoser, build_user_prompt
from ops_triage.contracts import RunTraceEvent, RunbookExcerpt
from ops_triage.gateway.tool_gateway import AGENT_CALLER_ID
from ops_triage.mcp_client import MCPToolClient
from ops_triage.memory import MemoryStore

EXECUTE_STEP = "execute_action"


class TriageState(TypedDict, total=False):
    run_id: str
    conversation_id: str
    user_id: str
    source: str
    message: str
    scenario_id: str
    logs: list[str]
    metrics: dict[str, Any]
    runbooks: list[dict[str, Any]]
    team_memory: dict[str, Any]
    user_memory: dict[str, Any]
    diagnosis: dict[str, Any]
    proposal: dict[str, Any]
    decision: dict[str, Any]
    execution: dict[str, Any]
    status: str
    trace: Annotated[list[dict[str, Any]], operator.add]


def idempotency_key_for(run_id: str, step: str = EXECUTE_STEP) -> str:
    return f"{run_id}:{step}"


def _trace(step: str, event: str, started: float | None = None, **detail: Any) -> dict[str, Any]:
    if started is not None:
        detail["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return RunTraceEvent(step=step, event=event, detail=detail).model_dump()


def build_graph(
    checkpointer: BaseCheckpointSaver,
    mcp: MCPToolClient,
    diagnoser: LLMDiagnoser,
    memory: MemoryStore,
):
    def collect_logs(state: TriageState) -> dict[str, Any]:
        t0 = time.perf_counter()
        data = mcp.call_tool("read_logs", {"scenario_id": state["scenario_id"], "caller_id": AGENT_CALLER_ID})
        return {
            "logs": data["logs"],
            "metrics": data["metrics"],
            "status": "running",
            "trace": [
                _trace(
                    "collect_logs",
                    "logs_collected",
                    t0,
                    tool="mcp:read_logs",
                    service=data["service"],
                    log_lines=len(data["logs"]),
                    source=state.get("source"),
                )
            ],
        }

    def search_runbooks(state: TriageState) -> dict[str, Any]:
        t0 = time.perf_counter()
        query = f"{state['scenario_id']} {state.get('message', '')}\n" + "\n".join(state.get("logs", []))
        hits = mcp.call_tool(
            "search_runbooks", {"query": query, "top_k": 3, "caller_id": AGENT_CALLER_ID}
        )
        return {
            "runbooks": hits,
            "trace": [
                _trace(
                    "search_runbooks",
                    "runbooks_retrieved",
                    t0,
                    tool="mcp:search_runbooks",
                    store="chromadb",
                    hits=[{"runbook": h["runbook"], "section": h["section"], "distance": h.get("distance")} for h in hits],
                )
            ],
        }

    def load_memory(state: TriageState) -> dict[str, Any]:
        t0 = time.perf_counter()
        team = memory.get_team()
        user = memory.get_user(state.get("user_id") or "anonymous")
        return {
            "team_memory": team,
            "user_memory": user,
            "trace": [
                _trace(
                    "load_memory",
                    "memory_loaded",
                    t0,
                    team_keys=sorted(team),
                    user_id=state.get("user_id"),
                    user_keys=sorted(user),
                )
            ],
        }

    def diagnose(state: TriageState) -> dict[str, Any]:
        t0 = time.perf_counter()
        runbooks = [RunbookExcerpt.model_validate(r) for r in state.get("runbooks", [])]
        prompt = build_user_prompt(
            scenario_id=state["scenario_id"],
            message=state.get("message", ""),
            logs=state.get("logs", []),
            metrics=state.get("metrics", {}),
            runbooks=runbooks,
            team_memory=state.get("team_memory", {}),
            user_memory=state.get("user_memory", {}),
        )
        output, meta = diagnoser.diagnose(prompt)
        diagnosis = output.diagnosis
        diagnosis.analyzer = meta["model"]
        # Keep only citations that point to runbooks actually retrieved from ChromaDB.
        retrieved = {r.runbook for r in runbooks}
        cited = []
        for c in diagnosis.cited_runbooks:
            name = Path(str(c).strip()).name
            if not name.endswith(".md"):
                name = f"{name}.md"
            if name in retrieved and name not in cited:
                cited.append(name)
        diagnosis.cited_runbooks = cited
        proposal = output.proposal
        proposal.requires_approval = True
        return {
            "diagnosis": diagnosis.model_dump(),
            "proposal": proposal.model_dump(),
            "trace": [
                _trace(
                    "diagnose",
                    "diagnosed",
                    t0,
                    root_cause=diagnosis.root_cause,
                    confidence=diagnosis.confidence,
                    cited_runbooks=cited,
                    **meta,
                )
            ],
        }

    def propose_remediation(state: TriageState) -> dict[str, Any]:
        proposal = state["proposal"]
        return {
            "trace": [
                _trace(
                    "propose_remediation",
                    "proposal_ready",
                    action=proposal["action"],
                    target=proposal["target"],
                    risk_level=proposal["risk_level"],
                    requires_approval=True,
                )
            ],
        }

    def execute_action(state: TriageState) -> dict[str, Any]:
        proposal = state["proposal"]
        # Pause here. On resume, LangGraph re-enters this node and interrupt() returns the decision.
        raw_decision = interrupt(
            {
                "type": "approval_required",
                "run_id": state["run_id"],
                "proposal": proposal,
                "message": "Approve or reject the proposed remediation.",
            }
        )
        decision = dict(raw_decision or {})
        approved = bool(decision.get("approved"))
        decision_record = {
            "approved": approved,
            "reviewer": str(decision.get("reviewer") or "anonymous-reviewer"),
            "comment": decision.get("comment"),
        }
        if not approved:
            return {
                "decision": decision_record,
                "status": "rejected",
                "trace": [
                    _trace("execute_action", "approval_rejected", reviewer=decision_record["reviewer"])
                ],
            }

        t0 = time.perf_counter()
        key = idempotency_key_for(state["run_id"])
        receipt = mcp.call_tool(
            "execute_remediation",
            {
                "action": proposal["action"],
                "target": proposal["target"],
                "idempotency_key": key,
                "caller_id": AGENT_CALLER_ID,
            },
        )
        return {
            "decision": decision_record,
            "execution": receipt,
            "status": "completed",
            "trace": [
                _trace("execute_action", "approval_granted", reviewer=decision_record["reviewer"]),
                _trace(
                    "execute_action",
                    "remediation_executed",
                    t0,
                    tool="mcp:execute_remediation",
                    action=receipt["action"],
                    target=receipt["target"],
                    idempotency_key=key,
                    replayed=receipt["replayed"],
                ),
            ],
        }

    builder = StateGraph(TriageState)
    builder.add_node("collect_logs", collect_logs)
    builder.add_node("search_runbooks", search_runbooks)
    builder.add_node("load_memory", load_memory)
    builder.add_node("diagnose", diagnose)
    builder.add_node("propose_remediation", propose_remediation)
    builder.add_node("execute_action", execute_action)
    builder.add_edge(START, "collect_logs")
    builder.add_edge("collect_logs", "search_runbooks")
    builder.add_edge("search_runbooks", "load_memory")
    builder.add_edge("load_memory", "diagnose")
    builder.add_edge("diagnose", "propose_remediation")
    builder.add_edge("propose_remediation", "execute_action")
    builder.add_edge("execute_action", END)
    return builder.compile(checkpointer=checkpointer)
