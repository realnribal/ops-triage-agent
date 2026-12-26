# Runbook: API memory leak and OOM kills

Scenario: api-memory-leak
Service: checkout-api
Owner: platform on-call (synthetic demo data)

## Symptoms
- Container memory (RSS) grows steadily after each start and never returns to baseline.
- Long garbage-collection pauses, then the kernel OOM killer terminates the process.
- The orchestrator restarts the container in a back-off loop.

## Diagnosis
1. Compare RSS growth against request volume. A leak grows even when traffic is flat.
2. Check whether a deployment or configuration change happened shortly before the growth started.
3. Look for "Memory cgroup out of memory" and repeated restart events in the logs.

## Remediation
- Recommended action: restart_service on checkout-api (rolling restart) to restore capacity quickly.
- If a heap-dump sidecar is available, capture a heap dump before the restart for later analysis.
- If OOM kills resume within the hour, open a bug for the owning team and consider rolling back the last release.

## Risk and rollback
- Risk level: medium. A rolling restart briefly drops in-flight requests.
- Rollback: none needed for a restart; if the service fails to come back, redeploy the previous known-good image.
