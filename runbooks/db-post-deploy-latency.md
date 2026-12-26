# Runbook: Database latency spike after a deployment

Scenario: db-post-deploy-latency
Service: orders-db (called by orders-service)
Owner: data platform on-call (synthetic demo data)

## Symptoms
- p99 query latency jumps sharply within minutes of a release.
- Slow-query logs show sequential scans on large tables.
- Upstream services report timeouts when calling the database.

## Diagnosis
1. Correlate the latency jump with the deployment timestamp and version.
2. Check whether a migration dropped or renamed an index, or changed a query shape.
3. Identify the previous stable release version.

## Remediation
- Recommended action: rollback_deployment of orders-service to the previous stable version.
- After the rollback, confirm that p99 latency returns to its baseline.
- Ask the owning team to restore the missing index before redeploying.

## Risk and rollback
- Risk level: high. A rollback removes features shipped in the latest release.
- Rollback of the rollback: redeploy the newer version only after the index is restored and tested.
