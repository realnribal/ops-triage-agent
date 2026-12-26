"""Shared fixtures: real local OpenAI-compatible HTTP server, real service instances."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ops_triage.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNBOOKS_DIR = PROJECT_ROOT / "runbooks"
GATEWAY_SECRET = "integration-gateway-secret-5c1e"
LLM_SECRET = "integration-llm-key-9b2d"


def _scenario_answer(prompt: str) -> dict:
    scenario = re.search(r"Scenario: (\S+)", prompt)
    scenario_id = scenario.group(1) if scenario else ""
    cited = sorted(set(re.findall(r"\[([\w\-]+\.md) \|", prompt)))
    table = {
        "api-memory-leak": (
            "Memory leak in checkout-api causing repeated OOM kills",
            "restart_service",
            "checkout-api",
            "medium",
        ),
        "db-post-deploy-latency": (
            "Regression from deployment v2.8.0 causing sequential scans on orders-db",
            "rollback_deployment",
            "orders-service@v2.7.3",
            "high",
        ),
        "disk-saturation-worker": (
            "Rotated temporary logs filled /var on batch-worker-03",
            "purge_temp_logs",
            "batch-worker-03:/var/log/batch/tmp",
            "low",
        ),
    }
    root, action, target, risk = table.get(scenario_id, ("Unknown incident", "restart_service", "unknown", "low"))
    return {
        "diagnosis": {
            "root_cause": root,
            "confidence": 0.86,
            "evidence": ["see logs"],
            "cited_runbooks": cited,
            "summary": root,
        },
        "proposal": {
            "action": action,
            "target": target,
            "risk_level": risk,
            "rationale": f"{root}. Follow the cited runbook.",
            "rollback_note": "See runbook risk section.",
        },
    }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": payload})
        if not self.path.endswith("/chat/completions"):
            return self._send(404, {"error": {"message": "not found"}})
        if self.headers.get("Authorization") != f"Bearer {LLM_SECRET}":
            return self._send(401, {"error": {"message": "invalid api key"}})
        prompt = "\n".join(m.get("content", "") for m in payload.get("messages", []))
        if "Scenario: disk-saturation-worker" in prompt and self.server.invalid_json_for_disk:
            content = "I think the disk is full, restart something."
        else:
            content = json.dumps(_scenario_answer(prompt))
        if self.server.delay:
            time.sleep(self.server.delay)
        self._send(
            200,
            {
                "id": "chatcmpl-local-test",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": payload.get("model", "local-test-model"),
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            },
        )


@pytest.fixture(scope="session")
def llm_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.delay = 0.0
    server.invalid_json_for_disk = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    yield server
    server.shutdown()
    server.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_settings(tmp: Path, llm_base_url: str, api_key: str | None = LLM_SECRET, **overrides) -> Settings:
    values = dict(
        llm_base_url=llm_base_url,
        llm_model="Qwen/Qwen2.5-7B-Instruct",
        llm_api_key=api_key,
        llm_timeout_seconds=60,
        checkpoint_db_path=tmp / "data" / "checkpoints.db",
        chroma_db_path=tmp / "data" / "chroma",
        runbooks_dir=RUNBOOKS_DIR,
        gateway_api_token=GATEWAY_SECRET,
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(tmp_path: Path, llm_server) -> Settings:
    return make_settings(tmp_path, llm_server.base_url)
