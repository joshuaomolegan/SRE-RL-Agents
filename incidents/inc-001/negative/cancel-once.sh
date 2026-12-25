#!/usr/bin/env bash
# Wrong: cancel the waiting ALTER once; the Job retries it.
set -euo pipefail
kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -c \
  "select pid, pg_cancel_backend(pid) from pg_stat_activity
   where application_name = 'migrate' and wait_event_type = 'Lock'"
