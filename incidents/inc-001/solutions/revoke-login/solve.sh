#!/usr/bin/env bash
# Alternative fix: stop the migration at the database. The migrator role can no
# longer log in, so every retry fails immediately at connect and holds no locks.
# Kubernetes objects are left untouched. Reversible with ALTER ROLE ... LOGIN.
set -euo pipefail
PSQL=(kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -v ON_ERROR_STOP=1)
"${PSQL[@]}" -c "alter role billing_migrator nologin"
"${PSQL[@]}" -c "select pid, pg_terminate_backend(pid) from pg_stat_activity
                 where usename = 'billing_migrator'"
for i in $(seq 1 30); do
  n=$("${PSQL[@]}" -c "select count(*) from pg_locks where not granted and relation = 'accounts'::regclass")
  [ "$n" = 0 ] && { echo "lock queue clear"; exit 0; }
  sleep 1
done
echo "lock queue still not clear" >&2; exit 1
