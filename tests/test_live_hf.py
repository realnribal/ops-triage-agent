"""Live end-to-end test against Hugging Face Inference Providers.

Run with:  HF_TOKEN=... pytest -m live_llm -v
Skipped automatically when HF_TOKEN is unset.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import RUNBOOKS_DIR
from ops_triage.api.app import create_app
from ops_triage.config import DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, Settings
from ops_triage.contracts import ActionProposal, Diagnosis
from ops_triage.service import TriageService

pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.skipif(not os.getenv("HF_TOKEN"), reason="HF_TOKEN not set"),
]


@pytest.mark.parametrize(
    "scenario_id,expected_runbook",
    [
        ("api-memory-leak", "api-memory-leak.md"),
        ("db-post-deploy-latency", "db-post-deploy-latency.md"),
        ("disk-saturation-worker", "disk-saturation-worker.md"),
    ],
)
def test_live_hf_structured_diagnosis_with_runbook_citation_and_hitl_pause(tmp_path: Path, scenario_id, expected_runbook):
    settings = Settings(
        llm_base_url=os.getenv("LLM_BASE_URL", DEFAULT_LLM_BASE_URL),
        llm_model=os.getenv("LLM_MODEL", DEFAULT_LLM_MODEL),
        llm_api_key=os.environ["HF_TOKEN"],
        llm_timeout_seconds=120,
        checkpoint_db_path=tmp_path / "data" / "checkpoints.db",
        chroma_db_path=tmp_path / "data" / "chroma",
        runbooks_dir=RUNBOOKS_DIR,
        gateway_api_token="live-test-gateway-token",
    )
    service = TriageService(settings)
    try:
        with TestClient(create_app(service)) as client:
            body = client.post("/chat?wait=true", json={"scenario_id": scenario_id, "user_id": "live-tester"}).json()
            assert body["status"] == "waiting_approval", body
            diagnosis = Diagnosis.model_validate(body["diagnosis"])
            proposal = ActionProposal.model_validate(body["proposal"])
            assert diagnosis.analyzer
            assert expected_runbook in diagnosis.cited_runbooks, diagnosis
            assert proposal.requires_approval is True
            assert body["execution"] is None
            assert service.gateway.execution_count() == 0  # paused before any remediation

            done = client.post(f"/runs/{body['run_id']}/decision", json={"approved": True, "reviewer": "live-tester"}).json()
            assert done["status"] == "completed"
            assert service.gateway.execution_count() == 1
    finally:
        service.close()
