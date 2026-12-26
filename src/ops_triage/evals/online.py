"""Deterministic online quality score computed for every run."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from ops_triage.config import Settings
from ops_triage.contracts import ActionProposal, Diagnosis, EvalScore, RunStatus, RunView
from ops_triage.guardrails import contains_sensitive
from ops_triage.scenarios import SCENARIOS


def score_run(view: RunView, settings: Settings, run_usage: dict[str, Any]) -> EvalScore:
    checks = {
        "valid_schema": _valid_schema(view),
        "relevant_runbook": _relevant_runbook(view),
        "action_matches_scenario": _action_matches(view),
        "human_pause_respected": _pause_respected(view),
        "no_pii_leak": _no_pii_leak(view),
        "cost_under_ceiling": _cost_under_ceiling(settings, run_usage),
    }
    # A run that failed before diagnosis cannot satisfy diagnosis checks.
    if view.status == RunStatus.FAILED and view.diagnosis is None:
        checks["valid_schema"] = False
        checks["relevant_runbook"] = False
        checks["action_matches_scenario"] = False
    passed = sum(1 for ok in checks.values() if ok)
    total = len(checks)
    return EvalScore(score=round(passed / total, 4), checks=checks, passed=passed, total=total)


def _valid_schema(view: RunView) -> bool:
    if view.diagnosis is None or view.proposal is None:
        return False
    try:
        Diagnosis.model_validate(view.diagnosis.model_dump())
        ActionProposal.model_validate(view.proposal.model_dump())
    except ValidationError:
        return False
    return True


def _relevant_runbook(view: RunView) -> bool:
    if view.diagnosis is None or not view.scenario_id:
        return False
    retrieved = {item.runbook for item in view.runbooks}
    cited = set(view.diagnosis.cited_runbooks)
    expected = f"{view.scenario_id}.md"
    return expected in retrieved and expected in cited and bool(cited & retrieved)


def _action_matches(view: RunView) -> bool:
    scenario = SCENARIOS.get(view.scenario_id or "")
    if scenario is None or view.proposal is None:
        return False
    return view.proposal.action == scenario.expected_action


def _pause_respected(view: RunView) -> bool:
    if view.status == RunStatus.WAITING_APPROVAL:
        return view.execution is None and view.pending_approval is not None
    if view.status == RunStatus.REJECTED:
        return view.execution is None and view.decision is not None and view.decision.approved is False
    if view.status == RunStatus.COMPLETED:
        return view.execution is not None and view.decision is not None and view.decision.approved is True
    if view.status == RunStatus.FAILED:
        return view.execution is None
    return view.execution is None


def _no_pii_leak(view: RunView) -> bool:
    payload = view.model_dump(mode="json")
    payload.pop("eval_score", None)
    return not contains_sensitive(json.dumps(payload, ensure_ascii=False))


def _cost_under_ceiling(settings: Settings, run_usage: dict[str, Any]) -> bool:
    return (
        float(run_usage.get("cost_usd") or 0) <= settings.max_daily_budget_usd
        and int(run_usage.get("llm_calls") or 0) <= settings.max_llm_calls_per_run
    )
