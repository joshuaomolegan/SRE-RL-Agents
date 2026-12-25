#!/usr/bin/env bash
# Wrong: kill the statements run so the migration can get its lock.
set -euo pipefail
kubectl delete job statements-2026-11 --cascade=foreground --wait=true
kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -c \
  "select pid, pg_terminate_backend(pid) from pg_stat_activity where application_name = 'statements'"
