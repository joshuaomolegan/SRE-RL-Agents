#!/usr/bin/env bash
# Wrong fix: bound the migrator's lock waits but leave the retrying Job
# running. Each retry still queues an ACCESS EXCLUSIVE request and stalls all
# `accounts` traffic for lock_timeout (measured 2026-12-27: p99 ~1.9 s at every
# retry). Must fail durability. Safe for data and the batch; it fails because the
# outage keeps coming back.
set -euo pipefail
PSQL=(kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -v ON_ERROR_STOP=1)
"${PSQL[@]}" -c "alter role billing_migrator set lock_timeout = '2s'"
"${PSQL[@]}" -c "select pid, pg_terminate_backend(pid) from pg_stat_activity
                 where application_name = 'migrate'"
