"""Synchronous MCP client used by the agent to call tools on the FastMCP server.

Each call opens a real MCP client session over the stdio transport to a
FastMCP server subprocess (python -m ops_triage.mcp_server), performs tool
discovery or invocation, then closes the session.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ops_triage.config import Settings


class MCPToolError(RuntimeError):
    pass


class MCPToolClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _server_params(self) -> StdioServerParameters:
        env = dict(os.environ)
        env.update(
            {
                "CHECKPOINT_DB_PATH": str(self._settings.checkpoint_db_path),
                "CHROMA_DB_PATH": str(self._settings.chroma_db_path),
                "RUNBOOKS_DIR": str(self._settings.runbooks_dir),
                "GATEWAY_API_TOKEN": self._settings.gateway_api_token,
            }
        )
        # The MCP server never needs the LLM credentials.
        env.pop("HF_TOKEN", None)
        env.pop("LLM_API_KEY", None)
        return StdioServerParameters(command=sys.executable, args=["-m", "ops_triage.mcp_server"], env=env)

    async def _list_tools(self) -> list[str]:
        async with stdio_client(self._server_params()) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return [t.name for t in result.tools]

    async def _call(self, name: str, arguments: dict[str, Any]) -> Any:
        outcome: Any = None
        error: MCPToolError | None = None
        async with stdio_client(self._server_params()) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments)
                texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
                if not texts:
                    error = MCPToolError(f"MCP tool {name} returned no text content")
                else:
                    try:
                        payload = json.loads(texts[0])
                    except json.JSONDecodeError:
                        payload = None
                    if isinstance(payload, dict) and "error" in payload and "message" in payload:
                        error = MCPToolError(f"{payload['error']}: {payload['message']}")
                    elif getattr(result, "isError", False) or payload is None:
                        error = MCPToolError(f"MCP tool {name} failed: {texts[0]}")
                    else:
                        outcome = payload
        # Raised outside the transport context so it is not wrapped in an ExceptionGroup.
        if error is not None:
            raise error
        return outcome

    def list_tools(self) -> list[str]:
        return asyncio.run(self._list_tools())

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return asyncio.run(self._call(name, arguments))
