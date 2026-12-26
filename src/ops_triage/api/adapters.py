"""Surface adapters: every inbound payload becomes the same AgentRequest.

The agent core never knows whether a request came from the web chat or an alert webhook.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ops_triage.contracts import AgentRequest, new_id
from ops_triage.scenarios import SCENARIOS, scenario_for_alert


class UnknownScenarioError(ValueError):
    pass


class WebChatPayload(BaseModel):
    scenario_id: str
    message: str = "Please triage this incident."
    user_id: str = "web-demo-user"
    conversation_id: str | None = None


class AlertItem(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    fingerprint: str | None = None


class AlertWebhookPayload(BaseModel):
    """Subset of the Alertmanager / Prometheus webhook format."""

    version: str = "4"
    status: str = "firing"
    receiver: str = "ops-triage-agent"
    groupKey: str | None = None
    alerts: list[AlertItem] = Field(min_length=1)


def _check_scenario(scenario_id: str | None) -> str:
    if not scenario_id or scenario_id not in SCENARIOS:
        raise UnknownScenarioError(f"Unknown scenario_id: {scenario_id!r}")
    return scenario_id


def from_web_chat(payload: WebChatPayload) -> AgentRequest:
    return AgentRequest(
        conversation_id=payload.conversation_id or new_id("conv"),
        user_id=payload.user_id,
        source="web",
        message=payload.message,
        scenario_id=_check_scenario(payload.scenario_id),
    )


def from_alert_webhook(payload: AlertWebhookPayload) -> AgentRequest:
    alert = payload.alerts[0]
    scenario_id = alert.labels.get("scenario_id") or scenario_for_alert(
        alert.labels.get("alertname"), alert.labels.get("service")
    )
    summary = alert.annotations.get("summary") or alert.annotations.get("description") or ""
    alertname = alert.labels.get("alertname", "unknown-alert")
    message = f"[{alert.status}] {alertname}: {summary}".strip()
    fingerprint = alert.fingerprint or payload.groupKey
    return AgentRequest(
        conversation_id=f"alert_{fingerprint}" if fingerprint else new_id("conv"),
        user_id="alertmanager",
        source="webhook",
        message=message,
        scenario_id=_check_scenario(scenario_id),
    )


def adapter_names() -> dict[str, Any]:
    return {"web": "/chat", "webhook": "/webhooks/alert"}
