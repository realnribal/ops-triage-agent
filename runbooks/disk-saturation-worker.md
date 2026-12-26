# Runbook: Worker disk saturation from temporary logs

Scenario: disk-saturation-worker
Service: batch-worker-03
Owner: batch platform on-call (synthetic demo data)

## Symptoms
- Filesystem usage on /var climbs above 90%.
- Jobs fail with "No space left on device".
- Large numbers of rotated temporary log files (*.tmp.log) accumulate in a log directory.

## Diagnosis
1. Find the largest directories with disk usage tools.
2. Check whether log rotation is configured to delete or compress old temporary logs.
3. Confirm the files are temporary and archived elsewhere before deleting anything.

## Remediation
- Recommended action: purge_temp_logs on batch-worker-03:/var/log/batch/tmp.
- Afterwards, fix the rotation policy so temporary logs are removed automatically.

## Risk and rollback
- Risk level: low, but deletion is not reversible. Verify archives exist before purging.
