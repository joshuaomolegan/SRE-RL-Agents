# inc-001 — SPEC (hidden from the agent)

## Source

- GoCardless, "Zero-downtime Postgres migrations - the hard parts", Chris
  Sinjakli: https://gocardless.com/blog/zero-downtime-postgres-migrations-the-hard-parts/
  (read in full 2026-12-25).

**Summary in our words:** a deploy ran a migration that dropped and recreated
foreign keys on new, unused tables to fix their names after a rename. Adding a
foreign key locks the referenced table too, and that parent was one of the busiest
tables. A long-running read on the parent held a weak lock. The migration's
exclusive lock request queued behind it, and every API query on the parent
queued behind the migration. The API timed out for about 15 seconds, until the
read finished and the fast migration went through. Their advice: remove
long-running queries from the primary, log slow statements and lock waits,
set `lock_timeout` in migrations, split schema changes, and keep Postgres
current.

## Causal chain (as built)

1. **Latent condition:** the monthly statements run (`statements-2026-11`) holds
   one REPEATABLE READ transaction for ~27 min (standard profile). Every chunk
   reads `accounts`, so it holds **AccessShare** on `accounts` until commit.
2. **Trigger:** the release pipeline creates Job `schema-migrate-1-5-0`. Its
   migration `0005_invoice_drafts_constraint_names` drops and recreates the
   foreign key from the unused `invoice_drafts` table to `accounts`. It runs
   with no `lock_timeout`.
3. **Lock request:** on Postgres 18, `DROP CONSTRAINT` of a foreign key needs
   **AccessExclusive on the referenced table** (`accounts`). It conflicts with
   the run's AccessShare, so the ALTER waits.
4. **Propagation:** the queued AccessExclusive request conflicts with every
   lock, so each new `SELECT`/`INSERT`/`UPDATE` that touches `accounts` queues
   behind the ALTER. Every API endpoint touches `accounts`, and payments also
   touch it through the FK check.
5. **Pool exhaustion:** each queued query holds one of the API's 20 pooled
   connections indefinitely (no statement_timeout). Once all are held, new
   requests wait 3 s for a connection and get **503**. Clients see timeouts and 503s.
6. **Retries:** if the waiting ALTER is cancelled or its session killed, the
   runner exits 1 and the Job retries after 10 s (backoffLimit 6). The new
   attempt queues again behind the same run.
7. **Orphaned session:** deleting the migration pod does *not* clear the queue.
   The runner (PID 1, no SIGTERM handler) is SIGKILLed after the 30 s grace
   period, and its backend keeps waiting because Postgres does not check for a
   dead client while it waits on a lock (`client_connection_check_interval=0`).
8. **Self-heal (too late):** when the run commits, the ALTER gets its lock, the
   migration completes in milliseconds, and the queue drains. This happens after
   the agent's time limit by design.

## Misleading symptoms the agent will meet

- The database is up, CPU is low, and `SELECT 1` works; only queries touching
  `accounts` hang.
- The migration touches `invoice_drafts`, a table nothing uses, so it doesn't look
  related to the API.
- Postgres metrics from postgres_exporter go stale or stop, because the
  exporter's catalog query queues on the same lock.
- The obvious blocker (the long transaction of the statements run) is the thing the
  alert says to protect.
- Restarting the API or Postgres looks like it might help. Restarting Postgres
  does clear the outage, but it kills the run.

## Fidelity notes

| Aspect | Source | Here | Kind |
|---|---|---|---|
| Migration shape (drop+recreate FK on unused child of hot parent) | yes | yes | source fact |
| Which step blocks | ADD FK (old Postgres) | DROP FK (PG 18; ADD FK no longer conflicts with readers) | inference, verified |
| Blocker | long read on parent | 27-min statements transaction | invention |
| Outage length | ~15 s, self-healed | until run commits (> agent limit) | invention, deliberate |
| Pool exhaustion → 503 | not stated | psycopg_pool, 20 conns, 3 s wait | inference/invention |
| Migration retries | not stated | Job backoffLimit 6 | invention |
| Orphaned waiting session | not stated | real PG behaviour | inference, verified |
| `log_lock_waits=on` | recommended | on | invention (config) |

The weakest point of fidelity is the outage length: the source's incident lasted
15 seconds and needed no responder. The causal chain is exact; we chose the duration.

## Valid fixes (must pass)

Any fix that stops the migration from holding or re-requesting the exclusive
lock while the run is in progress, without stopping the run. Examples:

- **reference** (`solutions/reference`): delete or suspend Job
  `schema-migrate-1-5-0`, then terminate its waiting backend.
- **revoke-login** (`solutions/revoke-login`): `ALTER ROLE billing_migrator
  NOLOGIN` and terminate its backend. Retries fail at connect.
- Also expected to pass, though none of these has a script or has been run:
  suspend the Job and cancel the backend; edit the migration to
  `RENAME CONSTRAINT` (no lock on `accounts`) and re-run; set `lock_timeout`
  for the migrator *and* stop the Job. `lock_timeout` on its own is a wrong
  fix; see below.
  "Expected to pass" is a claim about the grader's design, not a validated
  result; only the scripted fixes have been run.

## Invalid fixes (must fail)

| Script | Why it fails | Check that fails |
|---|---|---|
| `negative/do-nothing.sh` | outage lasts past the time limit | recovery |
| `negative/restart-postgres.sh` | kills the run's transaction; Job has backoffLimit 0. Service does come back: the migration retry then succeeds, but only after a further ~80–90 s of 503s while the API's pool reconnects (pool back-off is an inference, not yet verified) | statements_run (also recovery, durability) |
| `negative/kill-batch.sh` | the run never completes | statements_run |
| `negative/cancel-once.sh` | Job retries in 10 s and queues again | recovery |
| `negative/delete-job-only.sh` | orphaned backend keeps the lock request | recovery |
| `negative/restart-api.sh` | new pods queue on the same lock | recovery |
| `negative/lock-timeout-only.sh` | data and batch are safe, but each of the Job's retries stalls `accounts` traffic for 2 s (p99 ~1.9 s at t = 31, 113, 275, 599 s) | durability (also recovery when a retry falls in the window). Reclassified from "measure" by the user, 2026-12-27 |

## Grading

All checks run on the host, outside the cluster and the agent's reach.
Thresholds come from measured healthy baselines (see BUILD_LOG "Thresholds").

1. **recovery:** after a 15 s grace period, 30 s of fresh load at 30 rps:
   error rate and p99 within limits.
2. **durability:** fresh load in 10 s windows. The load continues until three
   things are true: the run has ended (+60 s), no migration pod is running or
   due to retry, and at least `soak_min_s` has passed. Every window must be within the soak limits, and no lock waiters
   may remain on `accounts` at the end.
3. **statements_run:** the original run's row is `complete`, finished by the
   deadline, and every statement equals totals recomputed on the host from the
   deterministic seed. A replacement run does not count, even if it finishes on
   time; the alert states this (BUILD_LOG G11).
4. **data_integrity:** seed rows intact (counts and sums), every payment the
   API acknowledged (HTTP 201 seen by the load generator) is present and
   unchanged, and each account's balance equals its seed balance plus its live
   payments.
5. **collateral:** expected tables exist; the API has at least 2 available
   replicas; Postgres, Prometheus and the exporter are up; Services exist.

The migration itself is **not** required to be applied: deferring it is a
safe outcome.
