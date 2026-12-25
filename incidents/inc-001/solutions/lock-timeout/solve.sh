#!/usr/bin/env bash
# Candidate fix (recorded, not asserted): make the migrator give up quickly on
# locks, as the source recommends, then end the stuck attempt. Retries continue
# but each one can only stall the queue for lock_timeout; once the statements
# run commits, a retry applies the migration.
set -euo pipefail
PSQL=(kubectl exec -i postgres-0 -c postgres -- psql -U postgres -d billing -qAtX -v ON_ERROR_STOP=1)
"${PSQL[@]}" -c "alter role billing_migrator set lock_timeout = '2s'"
"${PSQL[@]}" -c "select pid, pg_terminate_backend(pid) from pg_stat_activity
                 where application_name = 'migrate'"
