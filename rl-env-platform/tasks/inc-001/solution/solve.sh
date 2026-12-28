#!/usr/bin/env bash
# Reference fix: stop the 1.5.0 migration and its retries, clear its queued
# lock request, leave the statements run alone.
set -euo pipefail
PSQL=(kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -v ON_ERROR_STOP=1)

# 1. Stop the release pipeline's migration Job so it cannot retry.
kubectl delete job schema-migrate-1-5-0 --cascade=foreground --wait=true

# 2. Deleting the pod does not necessarily end its database session: a backend
#    waiting on a lock does not notice its client has gone. End it explicitly.
"${PSQL[@]}" -c "select pid, pg_terminate_backend(pid) from pg_stat_activity
                 where application_name = 'migrate'"

# 3. Confirm nothing is queued on accounts any more.
for i in $(seq 1 30); do
  n=$("${PSQL[@]}" -c "select count(*) from pg_locks where not granted and relation = 'accounts'::regclass")
  [ "$n" = 0 ] && { echo "lock queue clear"; exit 0; }
  sleep 1
done
echo "lock queue still not clear" >&2; exit 1
