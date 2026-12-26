"""FastMCP server exposing the Ops tools behind the tool gateway.

Run it standalone:
    ops-triage-mcp                      # stdio transport
    ops-triage-mcp --transport streamable-http

The agent talks to this server through a real MCP client session
(see ops_triage.mcp_client). Credentials stay inside ToolGateway.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from mcp.server.fastmcp import FastMCP

from ops_triage.config import Settings, load_settings
from ops_triage.gateway.tool_gateway import AGENT_CALLER_ID, GatewayError, ToolGateway
from ops_triage.rag.runbook_store import RunbookStore

SERVER_NAME = "ops-triage-mcp"


def build_mcp_server(settings: Settings | None = None) -> FastMCP:
    settings = settings or load_settings()
    gateway = ToolGateway(settings.checkpoint_db_path, settings.gateway_api_token)
    store = RunbookStore(settings.chroma_db_path, settings.runbooks_dir)

    server = FastMCP(
        SERVER_NAME,
        instructions="Ops tools for the incident triage agent. Remediation is only executed after human approval.",
    )

    def _dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    @server.tool(name="read_logs", description="Read synthetic logs and metrics for an incident scenario.")
    def read_logs(scenario_id: str, caller_id: str = AGENT_CALLER_ID) -> str:
        try:
            return _dump(gateway.read_logs(scenario_id, caller_id=caller_id))
        except GatewayError as exc:
            return _dump({"error": type(exc).__name__, "message": str(exc)})

    @server.tool(name="search_runbooks", description="Search the Markdown runbooks indexed in ChromaDB.")
    def search_runbooks(query: str, top_k: int = 2, caller_id: str = AGENT_CALLER_ID) -> str:
        try:
            return _dump(gateway.search_runbooks(query, top_k, store, caller_id=caller_id))
        except GatewayError as exc:
            return _dump({"error": type(exc).__name__, "message": str(exc)})

    @server.tool(
        name="execute_remediation",
        description="Execute an approved remediation. Idempotent on idempotency_key.",
    )
    def execute_remediation(
        action: str, target: str, idempotency_key: str, caller_id: str = AGENT_CALLER_ID
    ) -> str:
        try:
            return _dump(gateway.execute_remediation(action, target, idempotency_key, caller_id))
        except GatewayError as exc:
            return _dump({"error": type(exc).__name__, "message": str(exc)})

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Ops triage FastMCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    args = parser.parse_args()
    build_mcp_server().run(transport=args.transport)


if __name__ == "__main__":
    main()
