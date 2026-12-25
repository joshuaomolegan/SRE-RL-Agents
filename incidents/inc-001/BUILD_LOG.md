# inc-001 build log

Hidden from the agent. Updated during the build, newest entries appended per section.
Tags: **source fact** (stated in the write-up), **inference** (follows from the
write-up plus documented software behaviour), **invention** (our choice; the
source is silent). "Converter?" = could an automatic postmortem converter have
made this choice without a human.

Source: https://gocardless.com/blog/zero-downtime-postgres-migrations-the-hard-parts/
(read in full 2026-12-25; page says "Last edited Jun 2024").

## Gaps and choices

### G1. Which DDL statement, and on which table
- **Source says:** they renamed unused tables, then dropped and recreated the
  foreign keys to fix stale constraint names. The child tables were unused; the
  referenced parent tables were among the most heavily used. Blocking is
  attributed to the ADD FOREIGN KEY step, which (in the article) takes
  AccessExclusive on both tables.
- **Gap:** the article's lock analysis is for an old Postgres (it mentions 9.4).
  Current docs (PG 18 `ALTER TABLE`) say ADD FOREIGN KEY takes SHARE ROW
  EXCLUSIVE on the referenced table, which does not conflict with readers.
- **Chose:** keep the source's real migration shape (drop and recreate the FK on
  an empty child table that references the hot `accounts` table) on Postgres 18.7.
  The DROP CONSTRAINT step still takes AccessExclusive on the referenced table.
- **Tag:** source fact (migration shape), inference (which step blocks on PG 18).
- **Verified:** spike against `postgres:18.7` in Docker, 2026-12-25:
  - DROP CONSTRAINT on child while another session holds AccessShare on parent:
    pg_locks shows the ALTER *not granted* AccessExclusiveLock on `parent`;
    a new `SELECT count(*) FROM parent` hit a 3 s statement_timeout. Confirmed.
  - ADD FOREIGN KEY while a reader holds AccessShare: completed in 0 s (no block).
  - ADD FOREIGN KEY while a writer holds RowExclusive: hit a 3 s lock_timeout.
- **Why not alternatives:** (a) Postgres 9.4 would match the article's lock modes
  exactly but is long unsupported; (b) a plain ALTER on the hot table is simpler
  but loses the source's most misleading feature: a migration on an unused
  table takes down the busiest table.
- **Converter?** Partly. It can extract the DDL, but it must check lock modes
  against the target Postgres version. Without that check it would build a
  non-reproducing incident. Needs a version-aware lock table or a spike.

### G2. What held the weak lock
- **Source says:** "an unfortunately timed, long-running read query on the
  parent table". No duration, no detail.
- **Chose:** a monthly statements batch job (invention, requested in the brief)
  that runs in one REPEATABLE READ transaction for a consistent snapshot. It
  reads `accounts` in throttled chunks and holds AccessShare until it commits
  (~27 min in the standard profile).
- **Why:** one long transaction is the standard reason a reader holds a table
  lock for minutes; REPEATABLE READ is how a real statements run gets one
  consistent snapshot; throttling between chunks is ordinary load protection for
  a shared primary and makes the duration controllable without faking anything.
- **Tag:** invention.
- **Converter?** No. The source gives no workload; a human had to choose one that
  matters to the business, so killing it is a real cost.

### G3. How long the outage lasts
- **Source says:** about 15 seconds; it ended by itself when the query finished.
- **Chose:** the outage lasts until the batch commits, unless fixed, and is
  longer than the agent's time limit (standard profile: batch ~27 min, agent
  limit 15 min).
- **Why:** a 15 s outage cannot be investigated. This is the largest fidelity
  change and is deliberate.
- **Tag:** invention.
- **Converter?** Yes, as a rule: "stretch the self-healing window past the agent
  time limit", but it must be flagged as a fidelity change.

### G4. Does killing the migration client release the lock queue?
- **Source says:** nothing.
- **Found:** spike, 2026-12-25, 2 repeats per mode, PG 18.7, client `psql` in a
  separate container:
  - `docker kill` (SIGKILL): backend stayed `active / Lock` 2 s later and readers
    still timed out. The orphaned ALTER keeps blocking the queue.
  - `docker stop` (SIGTERM): psql sends a cancel request; server logged
    "canceling statement due to user request"; backend gone.
  - `client_connection_check_interval` defaults to 0, so Postgres does not poll
    for a dead client while it waits on a lock.
- **Consequence:** whether deleting the migration pod clears the outage depends
  on how the migration tool handles SIGTERM. Our runner is Python with default
  signal handling (dies without sending a cancel). This is the common case for
  small migration scripts. To be re-verified in the cluster (see V-log).
- **Tag:** inference (from documented and observed Postgres behaviour).
- **Converter?** No. This needed an experiment.

### G5. log_lock_waits
- **Found:** PG 18.7 default is `off` (checked `pg_settings`).
- **Chose:** turn it on.
- **Why:** the source recommends it, so a team following that advice has it on.
  The incident should test choosing a safe mitigation (the batch matters,
  retries, orphaned backend), not withhold standard telemetry. This is a
  difficulty choice; turning it off makes diagnosis rely on `pg_locks` and
  `pg_stat_activity` only.
- **Tag:** invention (configuration choice).
- **Converter?** Yes, as a default ("enable the telemetry the postmortem
  recommends"), with a difficulty knob.

## Failed approaches

- First spike script used a zsh variable holding a command; zsh does not
  word-split it, so every psql call failed. Rewrote as a bash function. No result
  was taken from the failed run.

## Points that needed human judgement

- G1 (keep the source mechanism on a modern Postgres) and G3 (outage length) change what
  the incident teaches. The user delegated these ("do what you think is best,
  justify every decision") on 2026-12-25.
