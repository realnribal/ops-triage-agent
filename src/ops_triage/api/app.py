"""FastAPI application exposing the triage agent."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import os

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from ops_triage import __version__
from ops_triage.api.adapters import (
    AlertWebhookPayload,
    UnknownScenarioError,
    WebChatPayload,
    from_alert_webhook,
    from_web_chat,
)
from ops_triage.config import load_settings
from ops_triage.contracts import AgentRequest, ApprovalDecision, MemoryEntry, QueueItem, RunView
from ops_triage.scenarios import list_scenarios
from ops_triage.service import RunNotFoundError, RunNotWaitingError, TriageService


def create_app(service: TriageService | None = None, start_worker: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns = service is None
        app.state.service = service or TriageService.from_settings(load_settings())
        if start_worker:
            app.state.service.start_worker()
        try:
            yield
        finally:
            app.state.service.stop_worker()
            if owns:
                app.state.service.close()

    app = FastAPI(
        title="Ops Triage Agent",
        version=__version__,
        description=(
            "Ops/SRE incident triage with an open-weight LLM, ChromaDB runbook RAG, a FastMCP tool "
            "gateway, an async SQLite queue, durable checkpoints and human-in-the-loop approval."
        ),
        lifespan=lifespan,
    )
    origins = [item.strip() for item in os.getenv("CORS_ORIGINS", "*").split(",") if item.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def svc(request: Request) -> TriageService:
        return request.app.state.service

    def submit(request: Request, agent_request: AgentRequest, wait: bool) -> RunView:
        s = svc(request)
        try:
            view = s.submit(agent_request)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return s.wait_until_settled(view.run_id) if wait else view

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        s = svc(request)
        return {
            "status": "ok",
            "version": __version__,
            "llm_model": s.settings.llm_model,
            "llm_base_url": s.settings.llm_base_url,
            "llm_configured": bool(s.settings.llm_api_key),
            "runbook_chunks": s.runbooks.count(),
        }

    @app.get("/scenarios")
    def scenarios() -> list[dict]:
        return list_scenarios()

    @app.post("/chat", response_model=RunView, status_code=202)
    def chat(payload: WebChatPayload, request: Request, wait: bool = Query(False)) -> RunView:
        try:
            agent_request = from_web_chat(payload)
        except UnknownScenarioError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return submit(request, agent_request, wait)

    @app.post("/webhooks/alert", response_model=RunView, status_code=202)
    def alert_webhook(payload: AlertWebhookPayload, request: Request, wait: bool = Query(False)) -> RunView:
        try:
            agent_request = from_alert_webhook(payload)
        except UnknownScenarioError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return submit(request, agent_request, wait)

    @app.get("/queue", response_model=list[QueueItem])
    def queue(request: Request) -> list[dict[str, Any]]:
        return svc(request).queue.list()

    @app.get("/usage")
    def usage(request: Request) -> dict[str, Any]:
        return svc(request).budget.daily_usage()

    @app.get("/runs/{run_id}", response_model=RunView)
    def get_run(run_id: str, request: Request) -> RunView:
        try:
            return svc(request).get_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"run not found: {run_id}") from exc

    @app.get("/runs/{run_id}/trace")
    def get_trace(run_id: str, request: Request) -> dict[str, Any]:
        try:
            return svc(request).get_trace(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"run not found: {run_id}") from exc

    @app.post("/runs/{run_id}/decision", response_model=RunView)
    def decide(run_id: str, decision: ApprovalDecision, request: Request) -> RunView:
        try:
            return svc(request).decide(run_id, decision)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"run not found: {run_id}") from exc
        except RunNotWaitingError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.get("/memory/team")
    def get_team_memory(request: Request) -> dict[str, Any]:
        return svc(request).memory.get_team()

    @app.post("/memory/team")
    def set_team_memory(entry: MemoryEntry, request: Request) -> dict[str, Any]:
        return svc(request).memory.set_team(entry.key, entry.value)

    @app.get("/memory/users/{user_id}")
    def get_user_memory(user_id: str, request: Request) -> dict[str, Any]:
        return svc(request).memory.get_user(user_id)

    @app.post("/memory/users/{user_id}")
    def set_user_memory(user_id: str, entry: MemoryEntry, request: Request) -> dict[str, Any]:
        return svc(request).memory.set_user(user_id, entry.key, entry.value)

    return app


app = create_app()
