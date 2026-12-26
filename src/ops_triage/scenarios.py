"""Three 100% synthetic Ops/SRE incident scenarios used by the public demo."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from ops_triage.contracts import ActionName, RiskLevel


class Scenario(BaseModel):
    scenario_id: str
    title: str
    service: str
    severity: str = "warning"
    alert_name: str
    summary: str
    logs: list[str]
    metrics: dict[str, Any]
    expected_root_cause: str
    evidence_patterns: list[str]
    expected_action: ActionName
    expected_target: str
    risk_level: RiskLevel
    rollback_note: str




SCENARIOS: dict[str, Scenario] = {
    s.scenario_id: s
    for s in [
        Scenario(
            scenario_id="api-memory-leak",
            title="API memory leak leading to OOM kills",
            service="checkout-api",
            severity="critical",
            alert_name="ContainerMemoryHigh",
            summary="checkout-api pods are restarted by the OOM killer every ~20 minutes.",
            logs=[
                "2026-12-24T09:01:12Z INFO  checkout-api worker started pid=41 rss=210Mi",
                "2026-12-24T09:08:47Z WARN  checkout-api rss=690Mi heap growth +480Mi in 7m",
                "2026-12-24T09:14:03Z WARN  checkout-api rss=940Mi gc pause 1.8s",
                "2026-12-24T09:19:55Z ERROR kernel: Memory cgroup out of memory: Killed process 41 (checkout-api)",
                "2026-12-24T09:19:57Z INFO  kubelet: Back-off restarting failed container checkout-api",
                "2026-12-24T09:20:01Z WARN  checkout-api notify oncall@examplecorp.internal client_ip=192.168.10.24",
                "2026-12-24T09:20:02Z ERROR checkout-api Authorization: Bearer hf_DEMO_PII_TOKEN_NOT_REAL api_key=sk-DEMO_PII_KEY_NOT_REAL",
                "2026-12-24T09:20:03Z ERROR checkout-api probe https://svc:SuperSecretPass@10.1.2.3/health password=SuperSecretPass",
            ],
            metrics={"memory_limit_mi": 1024, "memory_used_mi_peak": 1021, "oom_kills_last_hour": 3, "restarts_last_hour": 3},
            expected_root_cause="Memory leak in checkout-api causing repeated OOM kills",
            evidence_patterns=["out of memory", "heap growth", "rss="],
            expected_action="restart_service",
            expected_target="checkout-api",
            risk_level="medium",
            rollback_note="A rolling restart drops in-flight requests briefly; if OOM kills resume, escalate and capture a heap dump.",
        ),
        Scenario(
            scenario_id="db-post-deploy-latency",
            title="Database latency spike right after a deployment",
            service="orders-db",
            severity="critical",
            alert_name="DatabaseP99LatencyHigh",
            summary="orders-db p99 query latency jumped from 40 ms to 2.3 s after release v2.8.0.",
            logs=[
                "2026-12-24T10:00:02Z INFO  deploy: release orders-service v2.8.0 completed",
                "2026-12-24T10:02:31Z WARN  orders-db slow query 1840ms: SELECT * FROM orders WHERE customer_ref = $1 ORDER BY created_at DESC",
                "2026-12-24T10:03:10Z WARN  orders-db slow query 2310ms: sequential scan on orders (rows=18203411)",
                "2026-12-24T10:04:44Z ERROR orders-service upstream timeout after 2000ms calling orders-db",
                "2026-12-24T10:05:00Z INFO  orders-db previous release v2.7.3 used index idx_orders_customer_created",
            ],
            metrics={"p99_latency_ms_before": 40, "p99_latency_ms_after": 2310, "deployed_version": "v2.8.0", "previous_version": "v2.7.3"},
            expected_root_cause="Regression introduced by deployment v2.8.0: missing index causes sequential scans",
            evidence_patterns=["v2.8.0", "sequential scan", "slow query"],
            expected_action="rollback_deployment",
            expected_target="orders-service@v2.7.3",
            risk_level="high",
            rollback_note="Rolling back to v2.7.3 removes features shipped in v2.8.0; announce in the incident channel before proceeding.",
        ),
        Scenario(
            scenario_id="disk-saturation-worker",
            title="Worker node disk saturation from temporary logs",
            service="batch-worker-03",
            severity="warning",
            alert_name="NodeDiskAlmostFull",
            summary="/var on batch-worker-03 is at 96% because rotated temporary logs are never cleaned.",
            logs=[
                "2026-12-24T02:00:00Z INFO  logrotate: rotating /var/log/batch/*.tmp.log",
                "2026-12-24T03:30:11Z WARN  node-exporter: /var usage 91%",
                "2026-12-24T04:10:42Z WARN  node-exporter: /var usage 96%",
                "2026-12-24T04:11:05Z ERROR batch-worker-03: cannot write checkpoint: No space left on device",
                "2026-12-24T04:11:06Z INFO  du: 38G /var/log/batch/tmp (412 rotated .tmp.log files)",
            ],
            metrics={"disk_used_percent": 96, "tmp_logs_size_gb": 38, "tmp_log_files": 412},
            expected_root_cause="Rotated temporary logs accumulated on batch-worker-03 and filled /var",
            evidence_patterns=["no space left on device", "/var usage 96%", ".tmp.log"],
            expected_action="purge_temp_logs",
            expected_target="batch-worker-03:/var/log/batch/tmp",
            risk_level="low",
            rollback_note="Purging temporary logs is not reversible; archived copies remain in object storage for 30 days.",
        ),
    ]
}


def get_scenario(scenario_id: str) -> Scenario:
    try:
        return SCENARIOS[scenario_id]
    except KeyError as exc:
        raise KeyError(f"Unknown scenario_id: {scenario_id}") from exc


def scenario_for_alert(alert_name: str | None, service: str | None) -> str | None:
    """Map an alert label pair to a scenario id (used by the webhook adapter)."""
    for s in SCENARIOS.values():
        if alert_name and s.alert_name == alert_name:
            return s.scenario_id
    for s in SCENARIOS.values():
        if service and s.service == service:
            return s.scenario_id
    return None


def list_scenarios() -> list[dict[str, Any]]:
    return [
        {
            "scenario_id": s.scenario_id,
            "title": s.title,
            "service": s.service,
            "severity": s.severity,
            "alert_name": s.alert_name,
            "summary": s.summary,
            "expected_action": s.expected_action,
        }
        for s in SCENARIOS.values()
    ]
