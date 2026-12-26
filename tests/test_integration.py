"""v0.2 integration tests: real SQLite, real ChromaDB, real FastMCP over stdio, real FastAPI,
real queue/memory, and the production OpenAI client talking HTTP to a real local
OpenAI-compatible server. No unittest.mock, no monkeypatching."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import GATEWAY_SECRET, LLM_SECRET, RUNBOOKS_DIR, free_port, make_settings
from ops_triage.api.app import create_app
from ops_triage.gateway.tool_gateway import ToolGateway
from ops_triage.mcp_client import MCPToolClient, MCPToolError
from ops_triage.rag.runbook_store import RunbookStore
from ops_triage.service import TriageService

WEBHOOK_DB = {
    "version": "4",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "DatabaseP99LatencyHigh", "service": "orders-db"},
            "annotations": {"summary": "orders-db p99 latency above 2s after deploy"},
            "fingerprint": "fp-db-1",
        }
    ],
}


def db_bytes(db_path: Path) -> bytes:
    blob = b""
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            blob += p.read_bytes()
    return blob


# -- ChromaDB RAG -------------------------------------------------------------------
def test_chromadb_indexes_real_runbooks_and_retrieves_relevant_one(tmp_path):
    store = RunbookStore(tmp_path / "chroma", RUNBOOKS_DIR)
    n = store.index_runbooks()
    assert n >= 9  # 3 runbooks x several sections
    assert sorted(p.name for p in RUNBOOKS_DIR.glob("*.md")) == [
        "api-memory-leak.md",
        "db-post-deploy-latency.md",
        "disk-saturation-worker.md",
    ]
    top = store.search("disk usage 96% No space left on device rotated tmp.log files", top_k=1)
    assert top[0].runbook == "disk-saturation-worker.md"
    top = store.search("OOM killer memory leak rss heap growth container restarted", top_k=1)
    assert top[0].runbook == "api-memory-leak.md"
    top = store.search("p99 latency sequential scan after release deployment orders-db", top_k=1)
    assert top[0].runbook == "db-post-deploy-latency.md"

    # Persisted: a new client on the same directory sees the index.
    again = RunbookStore(tmp_path / "chroma", RUNBOOKS_DIR)
    assert again.count() == n
    assert (tmp_path / "chroma" / "chroma.sqlite3").exists()


# -- FastMCP ------------------------------------------------------------------------
def _server_env(settings) -> dict[str, str]:
    import os

    env = dict(os.environ)
    env.update(
        CHECKPOINT_DB_PATH=str(settings.checkpoint_db_path),
        CHROMA_DB_PATH=str(settings.chroma_db_path),
        RUNBOOKS_DIR=str(settings.runbooks_dir),
        GATEWAY_API_TOKEN=settings.gateway_api_token,
    )
    return env


async def test_fastmcp_stdio_tool_discovery_and_invocation(settings):
    settings.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    params = StdioServerParameters(command=sys.executable, args=["-m", "ops_triage.mcp_server"], env=_server_env(settings))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "ops-triage-mcp"
            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"read_logs", "search_runbooks", "execute_remediation"} <= tools

            logs = json.loads((await session.call_tool("read_logs", {"scenario_id": "api-memory-leak"})).content[0].text)
            assert logs["service"] == "checkout-api" and len(logs["logs"]) >= 3

            hits = json.loads(
                (await session.call_tool("search_runbooks", {"query": "memory leak OOM kills", "top_k": 2})).content[0].text
            )
            assert hits[0]["runbook"] == "api-memory-leak.md"

            args = {
                "action": "restart_service",
                "target": "checkout-api",
                "idempotency_key": "run_mcp:execute_action",
                "caller_id": "ops-triage-agent",
            }
            first = json.loads((await session.call_tool("execute_remediation", args)).content[0].text)
            second = json.loads((await session.call_tool("execute_remediation", args)).content[0].text)
            assert first["replayed"] is False and second["replayed"] is True
            assert first["receipt_id"] == second["receipt_id"]

            denied = json.loads(
                (await session.call_tool("execute_remediation", {**args, "caller_id": "intruder"})).content[0].text
            )
            assert denied["error"] == "PolicyDenied"
            assert GATEWAY_SECRET not in json.dumps([logs, hits, first, second, denied])

    gw = ToolGateway(settings.checkpoint_db_path, GATEWAY_SECRET)
    assert gw.execution_count("run_mcp:execute_action") == 1
    gw.close()


def test_mcp_client_used_by_agent_discovers_tools(settings):
    assert {"read_logs", "search_runbooks", "execute_remediation"} <= set(MCPToolClient(settings).list_tools())
    with pytest.raises(MCPToolError):
        MCPToolClient(settings).call_tool("read_logs", {"scenario_id": "nope"})


# -- Full HTTP flow -----------------------------------------------------------------
def test_full_flow_pause_restart_resume_executes_once(settings, llm_server):
    service_a = TriageService(settings)
    with TestClient(create_app(service_a)) as client:
        health = client.get("/health").json()
        assert health["llm_configured"] is True and health["runbook_chunks"] >= 9
        assert len(client.get("/scenarios").json()) == 3

        r = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak", "user_id": "alice"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["status"] == "waiting_approval", body
        assert body["source"] == "web" and body["priority"] == 1
        assert body["proposal"]["action"] == "restart_service"
        assert body["diagnosis"]["cited_runbooks"] == ["api-memory-leak.md"] or "api-memory-leak.md" in body["diagnosis"]["cited_runbooks"]
        assert body["diagnosis"]["analyzer"]
        assert body["runbooks"][0]["runbook"] == "api-memory-leak.md"
        assert [e["step"] for e in body["trace"]] == [
            "collect_logs", "search_runbooks", "load_memory", "diagnose", "propose_remediation"
        ]
        assert body["execution"] is None
        run_id = body["run_id"]
    service_a.close()  # server goes away while paused

    # The production OpenAI client really talked HTTP to the local server, with the bearer key.
    assert any(req["path"].endswith("/v1/chat/completions") for req in llm_server.requests)
    assert llm_server.requests[-1]["auth"] == f"Bearer {LLM_SECRET}"

    service_b = TriageService(settings)
    with TestClient(create_app(service_b)) as client:
        paused = client.get(f"/runs/{run_id}").json()
        assert paused["status"] == "waiting_approval"
        assert service_b.gateway.execution_count() == 0
        done = client.post(f"/runs/{run_id}/decision", json={"approved": True, "reviewer": "henri"})
        assert done.status_code == 200, done.text
        done = done.json()
        assert done["status"] == "completed"
        assert done["execution"]["idempotency_key"] == f"{run_id}:execute_action"
        assert done["execution"]["replayed"] is False
        assert client.post(f"/runs/{run_id}/decision", json={"approved": True}).status_code == 409
        assert [j["status"] for j in client.get("/queue").json() if j["run_id"] == run_id] == ["completed"]
    assert service_b.gateway.execution_count() == 1
    service_b.close()

    service_c = TriageService(settings)
    assert service_c.get_run(run_id).status.value == "completed"
    assert service_c.gateway.execution_count() == 1
    service_c.close()


def test_webhook_rejection_does_not_execute(settings):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post("/webhooks/alert?wait=true", json=WEBHOOK_DB).json()
        assert body["status"] == "waiting_approval"
        assert body["source"] == "webhook" and body["priority"] == 5
        assert body["proposal"]["action"] == "rollback_deployment"
        assert "db-post-deploy-latency.md" in body["diagnosis"]["cited_runbooks"]
        rej = client.post(
            f"/runs/{body['run_id']}/decision", json={"approved": False, "reviewer": "sre", "comment": "not now"}
        ).json()
        assert rej["status"] == "rejected" and rej["execution"] is None
    assert service.gateway.execution_count() == 0
    service.close()


def test_enqueue_returns_immediately_then_run_settles(settings):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        r = client.post("/chat", json={"scenario_id": "disk-saturation-worker"})
        assert r.status_code == 202
        run_id = r.json()["run_id"]
        assert r.json()["status"] in ("queued", "running", "waiting_approval")
        view = service.wait_until_settled(run_id)
        assert view.status.value == "waiting_approval"
        assert client.get("/runs/run_missing").status_code == 404
        assert client.post("/chat", json={"scenario_id": "unknown"}).status_code == 404
    service.close()


# -- Queue priority and per-conversation lock ---------------------------------------
def test_queue_priority_live_chat_beats_background_alerts(settings, llm_server):
    service = TriageService(settings)
    # Worker NOT started: jobs pile up so ordering can be inspected deterministically.
    with TestClient(create_app(service, start_worker=False)) as client:
        a1 = client.post("/webhooks/alert", json=WEBHOOK_DB).json()["run_id"]
        a2 = client.post("/webhooks/alert", json={**WEBHOOK_DB, "alerts": [{**WEBHOOK_DB["alerts"][0], "fingerprint": "fp-db-2"}]}).json()["run_id"]
        c1 = client.post("/chat", json={"scenario_id": "api-memory-leak"}).json()["run_id"]
        assert all(j["status"] == "queued" for j in client.get("/queue").json())
        assert client.get(f"/runs/{c1}").json()["queue_position"] == 1
        assert client.get(f"/runs/{a1}").json()["status"] == "queued"

        order = []
        while (req := service.queue.claim_next()) is not None:
            order.append(req.run_id)
            service.queue.set_status(req.run_id, "completed")
        assert order == [c1, a1, a2]
    service.close()


def test_one_active_run_per_conversation(settings):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        first = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak", "conversation_id": "conv-shared"}).json()
        assert first["status"] == "waiting_approval"
        second = client.post("/chat", json={"scenario_id": "disk-saturation-worker", "conversation_id": "conv-shared"}).json()
        assert second["status"] == "queued"
        other = client.post("/chat?wait=true", json={"scenario_id": "disk-saturation-worker", "conversation_id": "conv-other"}).json()
        assert other["status"] == "waiting_approval"  # other conversations are not blocked

        time.sleep(0.6)
        assert client.get(f"/runs/{second['run_id']}").json()["status"] == "queued"

        client.post(f"/runs/{first['run_id']}/decision", json={"approved": False, "reviewer": "sre"})
        view = service.wait_until_settled(second["run_id"])
        assert view.status.value == "waiting_approval"
        assert view.conversation_id == "conv-shared"
    service.close()


# -- Split memory -------------------------------------------------------------------
def test_split_memory_team_shared_users_isolated(settings, llm_server):
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        client.post("/memory/team", json={"key": "known_pattern", "value": "checkout-api leaks after cache warmup"})
        client.post("/memory/users/alice", json={"key": "language", "value": "fr"})
        client.post("/memory/users/alice", json={"key": "concise_summary", "value": True})
        client.post("/memory/users/bob", json={"key": "language", "value": "en"})
        assert client.get("/memory/team").json() == {"known_pattern": "checkout-api leaks after cache warmup"}
        assert client.get("/memory/users/alice").json() == {"language": "fr", "concise_summary": True}
        assert client.get("/memory/users/bob").json() == {"language": "en"}
        assert client.get("/memory/users/carol").json() == {}

        llm_server.requests.clear()
        client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak", "user_id": "alice"})
        prompt_alice = json.dumps(llm_server.requests[-1]["body"])
        client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak", "user_id": "bob"})
        prompt_bob = json.dumps(llm_server.requests[-1]["body"])

    assert "checkout-api leaks after cache warmup" in prompt_alice
    assert "checkout-api leaks after cache warmup" in prompt_bob
    assert "concise_summary" in prompt_alice and "fr" in prompt_alice
    assert "concise_summary" not in prompt_bob
    service.close()

    # Memory persists across restart.
    again = TriageService(settings)
    assert again.memory.get_user("alice")["language"] == "fr"
    assert again.memory.get_team()["known_pattern"]
    again.close()


# -- Errors, idempotency, secrets ---------------------------------------------------
def test_missing_llm_credentials_fails_run_with_clear_error(tmp_path, llm_server):
    settings = make_settings(tmp_path, llm_server.base_url, api_key=None)
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        assert client.get("/health").json()["llm_configured"] is False
        body = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak"}).json()
        assert body["status"] == "failed"
        assert "HF_TOKEN" in body["error"]
    assert service.gateway.execution_count() == 0
    service.close()


def test_unreachable_llm_endpoint_fails_run(tmp_path):
    settings = make_settings(tmp_path, f"http://127.0.0.1:{free_port()}/v1")
    settings = settings.__class__(**{**settings.__dict__, "llm_timeout_seconds": 5})
    service = TriageService(settings)
    with TestClient(create_app(service)) as client:
        body = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak"}).json()
        assert body["status"] == "failed"
        assert "LLMUnavailableError" in body["error"]
    service.close()


def test_invalid_llm_json_fails_run(settings, llm_server):
    llm_server.invalid_json_for_disk = True
    try:
        service = TriageService(settings)
        with TestClient(create_app(service)) as client:
            body = client.post("/chat?wait=true", json={"scenario_id": "disk-saturation-worker"}).json()
            assert body["status"] == "failed"
            assert "LLMOutputError" in body["error"]
        service.close()
    finally:
        llm_server.invalid_json_for_disk = False


def test_gateway_idempotency_survives_db_reopen(settings):
    db = settings.checkpoint_db_path
    gw = ToolGateway(db, GATEWAY_SECRET)
    key = "run_demo:execute_action"
    first = gw.execute_remediation("restart_service", "checkout-api", key)
    gw.close()
    gw2 = ToolGateway(db, GATEWAY_SECRET)
    again = gw2.execute_remediation("restart_service", "checkout-api", key)
    assert again["replayed"] is True and again["receipt_id"] == first["receipt_id"]
    assert gw2.execution_count(key) == 1
    gw2.close()


def test_no_secrets_leak_into_state_outputs_or_db(settings):
    service = TriageService(settings)
    outputs = []
    with TestClient(create_app(service)) as client:
        a = client.post("/chat?wait=true", json={"scenario_id": "api-memory-leak"}).json()
        outputs += [a, client.post(f"/runs/{a['run_id']}/decision", json={"approved": True}).json()]
        outputs += [client.get(f"/runs/{a['run_id']}").json(), client.get("/queue").json(), client.get("/health").json()]
    service.close()
    text = json.dumps(outputs)
    assert GATEWAY_SECRET not in text and LLM_SECRET not in text
    raw = db_bytes(settings.checkpoint_db_path)
    assert raw
    assert GATEWAY_SECRET.encode() not in raw and LLM_SECRET.encode() not in raw
    conn = sqlite3.connect(settings.checkpoint_db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"checkpoints", "idempotency_store", "task_queue", "team_memory", "user_memory", "usage_daily", "otel_spans"} <= tables


# -- Real uvicorn process: restart mid-pause ----------------------------------------
def _start_uvicorn(settings, port: int) -> subprocess.Popen:
    import os

    env = dict(os.environ)
    env.update(
        LLM_BASE_URL=settings.llm_base_url,
        LLM_MODEL=settings.llm_model,
        LLM_API_KEY=settings.llm_api_key or "",
        CHECKPOINT_DB_PATH=str(settings.checkpoint_db_path),
        CHROMA_DB_PATH=str(settings.chroma_db_path),
        RUNBOOKS_DIR=str(settings.runbooks_dir),
        GATEWAY_API_TOKEN=settings.gateway_api_token,
    )
    # Empty rather than removed: the app loads .env for missing variables, and a real
    # HF_TOKEN there would take precedence over the test LLM_API_KEY.
    env["HF_TOKEN"] = ""
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "ops_triage.api.app:app", "--port", str(port), "--log-level", "warning"],
        env=env,
        cwd=str(RUNBOOKS_DIR.parent),
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("uvicorn did not start")


def test_real_uvicorn_process_restart_mid_pause(settings):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = _start_uvicorn(settings, port)
    try:
        body = httpx.post(f"{base}/chat?wait=true", json={"scenario_id": "disk-saturation-worker"}, timeout=120).json()
        assert body["status"] == "waiting_approval", body
        run_id = body["run_id"]
    finally:
        proc.terminate()
        proc.wait(timeout=30)

    proc = _start_uvicorn(settings, port)
    try:
        paused = httpx.get(f"{base}/runs/{run_id}", timeout=30).json()
        assert paused["status"] == "waiting_approval"
        done = httpx.post(f"{base}/runs/{run_id}/decision", json={"approved": True, "reviewer": "henri"}, timeout=60).json()
        assert done["status"] == "completed"
        assert done["execution"]["action"] == "purge_temp_logs"
    finally:
        proc.terminate()
        proc.wait(timeout=30)

    gw = ToolGateway(settings.checkpoint_db_path, GATEWAY_SECRET)
    assert gw.execution_count(f"{run_id}:execute_action") == 1
    gw.close()
