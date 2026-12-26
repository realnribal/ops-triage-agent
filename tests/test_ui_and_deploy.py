"""v1.0: real CORS headers, the HTTP cycle used by the Streamlit UI, and a clean UI import."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

from ops_triage.api.app import create_app
from ops_triage.service import TriageService

UI_PATH = Path(__file__).resolve().parents[1] / "ui" / "streamlit_app.py"


def test_health_exposes_cors_headers(settings):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        response = client.get("/health", headers={"Origin": "https://ops-triage-demo.streamlit.app"})
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "*"
        preflight = client.options(
            "/chat",
            headers={
                "Origin": "https://ops-triage-demo.streamlit.app",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert preflight.status_code in (200, 204)
        assert preflight.headers.get("access-control-allow-origin") == "*"
    service.close()


def test_ui_http_cycle_scenarios_chat_trace_decision_usage(settings):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        scenarios = client.get("/scenarios")
        assert scenarios.status_code == 200
        assert {item["scenario_id"] for item in scenarios.json()} == {
            "api-memory-leak",
            "db-post-deploy-latency",
            "disk-saturation-worker",
        }

        started = client.post(
            "/chat?wait=true",
            json={"scenario_id": "disk-saturation-worker", "user_id": "alice", "message": "disk is full"},
        )
        assert started.status_code == 202, started.text
        run = started.json()
        assert run["status"] == "waiting_approval"
        run_id = run["run_id"]

        current = client.get(f"/runs/{run_id}").json()
        assert current["status"] == "waiting_approval"
        assert current["execution"] is None
        assert current["eval_score"]["score"] == 1.0

        trace = client.get(f"/runs/{run_id}/trace").json()
        assert trace["trace_id"]
        assert trace["spans"]
        assert {"name", "latency_ms", "input_tokens", "output_tokens", "estimated_cost_usd", "status"} <= set(trace["spans"][0])

        decided = client.post(
            f"/runs/{run_id}/decision",
            json={"approved": True, "reviewer": "alice"},
        ).json()
        assert decided["status"] == "completed"
        assert decided["execution"]["replayed"] is False

        usage = client.get("/usage").json()
        assert usage["llm_calls"] >= 1
        assert "limits" in usage
    service.close()


def test_streamlit_app_imports_without_syntax_error():
    spec = importlib.util.spec_from_file_location("streamlit_app", UI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.api_base_url().startswith("http")
    assert "hf_DEMO_PII_TOKEN_NOT_REAL" in module.PII_EXAMPLE
