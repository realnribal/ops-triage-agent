"""v0.3 integration tests: PII masking, budgets, OpenTelemetry export and online evals.

Same rules as v0.2: real SQLite, real local OpenAI-compatible HTTP server, no mocks.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_settings
from ops_triage.api.app import create_app
from ops_triage.service import TriageService

PII_MARKERS = (
    "oncall@examplecorp.internal",
    "hf_DEMO_PII_TOKEN_NOT_REAL",
    "sk-DEMO_PII_KEY_NOT_REAL",
    "SuperSecretPass",
    "192.168.10.24",
    "10.1.2.3",
)


def _run(settings, payload: dict) -> tuple[dict, TriageService]:
    service = TriageService(settings)
    client = TestClient(create_app(service))
    client.__enter__()
    body = client.post("/chat?wait=true", json=payload).json()
    return body, service


@pytest.mark.parametrize(
    "scenario_id,action,runbook",
    [
        ("api-memory-leak", "restart_service", "api-memory-leak.md"),
        ("db-post-deploy-latency", "rollback_deployment", "db-post-deploy-latency.md"),
        ("disk-saturation-worker", "purge_temp_logs", "disk-saturation-worker.md"),
    ],
)
def test_three_scenarios_pause_with_perfect_online_score(settings, scenario_id, action, runbook):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post("/chat?wait=true", json={"scenario_id": scenario_id}).json()
        assert body["status"] == "waiting_approval", body
        assert body["proposal"]["action"] == action
        assert runbook in body["diagnosis"]["cited_runbooks"]
        assert body["execution"] is None
        score = body["eval_score"]
        assert score["score"] == 1.0, score
        assert all(score["checks"].values())

        trace = client.get(f"/runs/{body['run_id']}/trace").json()
        assert trace["trace_id"]
        assert trace["run_id"] == body["run_id"]
        names = [span["name"] for span in trace["spans"]]
        assert "diagnose" in names and "mcp:read_logs" in names
        assert trace["input_tokens"] > 0 and trace["output_tokens"] > 0
        assert trace["estimated_cost_usd"] > 0
        assert trace["failure_rate"] == 0
        assert all(span["status"] == "ok" for span in trace["spans"])

        usage = client.get("/usage").json()
        assert usage["llm_calls"] >= 1
        assert usage["cost_usd"] > 0
        assert usage["limits"]["max_daily_llm_calls"] == 50
    service.close()


def test_pii_and_tokens_in_logs_are_masked_before_the_llm(settings, llm_server):
    before = len(llm_server.requests)
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post(
            "/chat?wait=true",
            json={
                "scenario_id": "api-memory-leak",
                "message": "contact oncall@examplecorp.internal from 10.1.2.3",
            },
        ).json()
        assert body["status"] == "waiting_approval", body
        dumped = json.dumps(body)
        for marker in PII_MARKERS:
            assert marker not in dumped
        redacted = [event for event in body["trace"] if event["detail"].get("redacted_count")]
        assert redacted
        assert sum(event["detail"]["redacted_count"] for event in redacted) >= 1
        assert all(marker not in json.dumps(event) for event in redacted for marker in PII_MARKERS)
        assert body["eval_score"]["checks"]["no_pii_leak"] is True

        prompt = json.dumps(llm_server.requests[before:])
        for marker in PII_MARKERS:
            assert marker not in prompt
        assert "[REDACTED_TOKEN]" in prompt
        assert "[REDACTED_EMAIL]" in prompt
        assert "[REDACTED_IP]" in prompt
    service.close()

    raw = b""
    for suffix in ("", "-wal", "-shm"):
        path = settings.checkpoint_db_path.parent / f"{settings.checkpoint_db_path.name}{suffix}"
        if path.exists():
            raw += path.read_bytes()
    for marker in PII_MARKERS:
        assert marker.encode() not in raw


def test_daily_quota_blocks_before_calling_the_provider(tmp_path, llm_server):
    settings = make_settings(tmp_path, llm_server.base_url, max_daily_llm_calls=0)
    before = len(llm_server.requests)
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post("/chat?wait=true", json={"scenario_id": "disk-saturation-worker"}).json()
        assert body["status"] == "failed", body
        assert "budget_exceeded" in (body["error"] or "")
        assert body["execution"] is None
        assert client.get("/usage").json()["llm_calls"] == 0
    service.close()
    assert len(llm_server.requests) == before


def test_step_limit_fails_the_run_without_llm_call(tmp_path, llm_server):
    settings = make_settings(tmp_path, llm_server.base_url, max_steps_per_run=2)
    before = len(llm_server.requests)
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak"}).json()
        assert body["status"] == "failed", body
        assert "step_limit_exceeded" in (body["error"] or "")
        assert body["execution"] is None
    service.close()
    assert len(llm_server.requests) == before
