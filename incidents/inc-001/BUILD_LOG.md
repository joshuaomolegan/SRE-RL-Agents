# inc-001 build log

Hidden from the agent. Updated during the build, with the newest entries at the end of each section.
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
  non-reproducing incident. It needs a table of lock modes for each Postgres
  version, or a spike.

### G2. What held the weak lock
- **Source says:** "an unfortunately timed, long-running read query on the
  parent table". No duration, no detail.
- **Chose:** a monthly statements batch job (invention, requested in the brief)
  that runs in one REPEATABLE READ transaction for a consistent snapshot. It
  reads `accounts` in throttled chunks and holds AccessShare until it commits
  (~27 min in the standard profile).
- **Why:** one long transaction is the standard reason a reader holds a table
  lock for minutes. REPEATABLE READ is how a real statements run gets one
  consistent snapshot. Throttling between chunks is ordinary load protection for
  a shared primary, and it makes the duration controllable without faking anything.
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
  on how the migration tool handles SIGTERM. Our runner is a Python script with
  default signal handling, so it dies without sending a cancel. This is the common case for
  small migration scripts. To be re-verified in the cluster (see V-log).
- **Tag:** inference (from documented and observed Postgres behaviour).
- **Converter?** No. This needed an experiment.

### G5. log_lock_waits
- **Found:** PG 18.7 default is `off` (checked `pg_settings`).
- **Chose:** turn it on.
- **Why:** the source recommends it, so a team following that advice has it on.
  The incident should test whether the agent chooses a safe mitigation (the
  batch matters, the migration retries, the backend is orphaned), not withhold
  standard telemetry. This setting controls difficulty: with it off, diagnosis
  relies on `pg_locks` and `pg_stat_activity` only.
- **Tag:** invention (configuration choice).
- **Converter?** Yes, as a default ("enable the telemetry the postmortem
  recommends"), with a difficulty knob.

### G6. Connection pool, timeouts and probes
- **Source says:** API requests timed out; no pool details.
- **Chose:** psycopg_pool with 10 connections per replica, 2 replicas, a 3 s
  wait for a connection (then 503), no statement_timeout (Postgres default), client
  timeout 5 s. Readiness and liveness check only the process, not the database.
- **Why:** 10 per replica is psycopg_pool's common sizing and keeps 20 app
  connections well under max_connections=100. Leaving statement_timeout unset
  matches the Postgres default and the source's symptom (queries hang, not fail). A database-backed
  readiness probe would pull every replica out of the Service at once and
  change the symptom to "connection refused"; that is a different incident.
- **Tag:** invention (values), inference (that the pool fills: every request
  holds a connection while queued on the lock).
- **Verified:** first fast run 2026-12-25: 33 lock waiters, every API backend
  `wait_event_type=Lock` blocked by the ALTER, 451/451 probe requests 503 at
  ~3.0 s (pool timeout), `db_pool_requests_waiting > 0`.
- **Converter?** Yes, with defaults: "real pool library, default timeouts".

### G7. Retrying migration
- **Source says:** nothing about retries.
- **Chose:** the release pipeline runs migrations as a Kubernetes Job with
  `backoffLimit: 6` (invention, requested). The runner exits 1 on any
  database error, so a cancelled ALTER is retried after the Job controller's
  backoff (10 s, then doubling).
- **Why:** this is the default way Helm hooks and CD pipelines run migrations; the
  backoff schedule is Kubernetes' own, not ours.
- **Tag:** invention.
- **Converter?** Yes, as a template ("migration = Job with retries").

### G8. Deleting the migration Job does not clear the queue (in-cluster)
- **Found:** fast run 2026-12-25 (`negative/delete-job-only.sh`):
  `kubectl delete job --cascade=foreground` took 31 s. The Python runner is PID
  1 in its container and has no SIGTERM handler, so the kernel ignores SIGTERM
  and the kubelet SIGKILLs it after the 30 s grace period. After deletion the
  backend (pid 325) stayed `active / Lock` for 15+ s of observation, with 33
  lock waiters. This matches spike G4.
- **Consequence:** `delete-job-only` is a realistic wrong fix and is in
  `negative/`; valid fixes must also end the database session.
- **Tag:** inference, verified by running.
- **Converter?** No, it needed an experiment, though a converter could learn
  the rule "check whether killing a client releases server-side state".

### G9. Monitoring is caught in the same queue
- **Found:** postgres_exporter's `pg_stat_user_tables` query (which takes
  AccessShare on every user table) queued behind the ALTER. Database metrics
  go stale exactly when they are needed.
- **Chose:** keep it. It's real behaviour and a realistic misleading symptom.
- **Tag:** inference, observed.
- **Converter?** No; emergent.

### G10. What the orphaned session does once it gets the lock
- **Found:** same run. After the statements run committed, the orphaned
  backend got the lock, but `schema_migrations` still ended at 0004 and the
  constraint kept its old name. The backend ran the DDL, failed to send the
  result to its dead client, and the transaction rolled back.
- **Consequence:** doing nothing never leaves a half-applied migration. The
  grader does not require the migration to be applied, so any outcome is fine
  here.
- **Tag:** inference, observed once (fast profile).

### G11. Deadline and timing profiles
- **Chose:** standard profile: run ~27 min, deadline 40 min after start,
  trigger 90 s after start, agent limit 15 min. When the agent's time limit runs
  out, about 10 min of the run remain, so doing nothing cannot pass by waiting. The deadline leaves
  13 min of slack for a correct fix.
  The fast profile has the same shape with a 7-min run, a 12-min deadline and
  a 3-min agent limit.
- **Why:** the deadline turns "the batch matters" into an outcome the grader
  can check. The deadline alone does not rule out a rerun, so the alert also
  says that this run must be the one that completes (corrected 2027-01-01, below).
- **Tag:** invention.
- **Converter?** Partly. The rule "remaining self-heal time > agent limit" is
  mechanical. Whether a rerun is acceptable needs human judgement, and the
  alert must state the answer.

## Thresholds

- Healthy baseline, first measurement (fast run, 2026-12-25, 601 requests at
  30 rps, statements run in progress): error rate 0, p50 7.6 ms, p99 16.7 ms.
  All baselines accumulate in `runs/inc-001/baselines.jsonl`.
- **recovery** limits: error rate ≤ 1 %, p99 ≤ 0.5 s. **soak** (10 s
  windows): error rate ≤ 2 %, p99 ≤ 1.0 s.
- **How chosen:** p99 0.5 s is ~30× the healthy p99, so ordinary jitter on a
  shared laptop can't fail a correct fix. It's still 6× below the incident's
  signature (every request ~3.0 s, the pool timeout) and well below the 5 s
  client timeout. 1 % allows for a stray error during recovery; the healthy
  baseline is 0. Soak windows are short (≈300 requests), so one slow request
  sets p99; the looser soak limits absorb that while still failing on any
  recurrence (a recurrence is 100 % errors at 3 s).
- To revisit with the 20-run baselines (see V-log).

## Failed approaches

- `statement_runs.finished_at` used `now()`, which inside the long
  transaction is the transaction's *start* time, so every run looked finished
  at 11:56:53 and the deadline check could never fail. Caught by reading the
  first grade output. Fixed with `clock_timestamp()`.

- `kind load docker-image` of the public images failed with "content digest …
  not found". Docker 29's containerd image store keeps only one platform of a
  multi-platform image, and kind imports with `--all-platforms`. Fixed by side-loading only
  our single-platform builds and letting the node pull public images by
  pinned tag.

- First spike script used a zsh variable holding a command; zsh does not
  word-split it, so every psql call failed. Rewrote as a bash function. No result
  was taken from the failed run.

## Points that needed human judgement

- G1 (keep the source mechanism on a modern Postgres) and G3 (outage length) change what
  the incident teaches. The user delegated these ("do what you think is best,
  justify every decision") on 2026-12-25.

## V-log (validation results, raw data in runs/inc-001/)

Status on 2026-12-27: **definition of done met on the standard profile**
(Azure VM runs, entries dated 2026-12-26/27 at the end of this file).
One item needs a decision from the user: whether `lock-timeout` should pass. The
earlier local entries below are kept as history and do not count.

| When | What | Result |
|---|---|---|
| 11:56 | fast profile, manual steps: setup, check-healthy, trigger, check-symptoms | all passed; fault reproduced (1/1) |
| 11:58 | `fix delete-job-only` + grade | FAIL as intended: recovery and durability failed; statements, integrity and collateral passed. Exposed the `finished_at` bug (fixed). |
| 12:05 | `validate-scenarios --profile fast` (all 9) | **aborted.** Run 1 (`reference`): setup → fix all ok, recovery probe 901/901 requests succeeded, max latency 87 ms. Then the Mac went to sleep on battery (pmset log: Sleep/DarkWake cycles from 12:08 to 13:10), and the grade ended with `infra_error` (kubectl TLS handshake timeout). Recorded as infra, not as a score. Stopped and torn down at 13:11. |

Lessons:
- The development machine went into idle sleep on battery partway through. `caffeinate -i -s` does not
  prevent sleep on battery with the lid closed. Long validation must run on
  AC power with the machine awake, or on the remote VM (infra/remote).
- The 87 s gap in the recovery probe (requests stopped being issued while
  latencies stayed < 90 ms) was the first sign; perf_counter stops during sleep.
- Added: validation steps compare wall-clock and monotonic elapsed time and
  mark the step `infra_error` if the host was suspended for > 10 s.
  Individual CLI steps run by hand don't check this.

Not yet run at all: `leak-check`, the 20-run reproduction, any standard-profile
run, `revoke-login`, `lock-timeout` and all negatives except `delete-job-only`.

### 2026-12-26: moved validation to an Azure VM

- VM: `Standard_D4s_v7` (4 vCPU / 16 GiB, NVMe), `eastus`, in the user's
  `sre-lab-rg`. Choosing it took several failed attempts, all destroyed
  afterwards (see infra/remote/README.md):
  `MissingSubscriptionRegistration` → `SkuNotAvailable` in 5 European
  regions → RG size policy → `RequestDisallowedByAzure` ("region not accepting
  new customers") in westeurope. Root cause: per-subscription region and SKU
  restrictions. `az vm list-skus` returned empty or partial lists for this
  subscription and misled the first diagnosis; the REST SKU API is reliable.
- **cloud-init bug (ours):** an unquoted `cut -d: -f1` in a runcmd item
  parsed as a YAML mapping, so cloud-init rejected all of runcmd. The earlier
  local check only confirmed the YAML parsed, not that every runcmd item was a
  string. Fixed by quoting, then checked with `cloud-init schema` on the VM.
  Ran the fixed runcmd by hand on the existing VM instead of re-creating it.
- **Leak check, first run (fast profile, before fault):** FAIL with 2 findings.
  The check was right to flag both, but neither was a leak of ours:
  1. `endpoints.kubernetes.io/last-change-trigger-time`: a Kubernetes-owned
     annotation on every Endpoints object. Added to the check's ALLOW list,
     which exists for words that come from the software itself; banned terms
     are unchanged.
  2. An anonymous Docker volume on the oncall container, from the `postgres`
     base image's `VOLUME /var/lib/postgresql`. The check was not loosened.
     The oncall image now uses `python:3.12.16-slim-trixie` with
     `postgresql-client-18` from apt.postgresql.org (psql 18.7). Mounts: 0.
- **Leak check after fixes:** PASS before the fault (53 items) and PASS after
  trigger and symptoms (55 items, including the migration Job and its events).
- **Healthy baseline on the VM (fast profile):** 601 requests, 0 errors, p50
  1.9 ms, p99 7.0 ms. That's faster than the laptop (p99 16.7 ms), so the 0.5 s
  recovery limit has even more margin here.
- Fault reproduced on the VM in the smoke test (100 % of probes 503).

### 2026-12-26/27: standard-profile validation on Azure, first attempt

- **Reproduction: 20/20** fresh runs reproduced the fault (standard profile,
  22:02–23:05 UTC, 0 infra errors). Raw data: VM
  `runs/inc-001/validation/repro-standard-20261226-220244.jsonl`, copied
  back with `remote.sh pull`.
- Scenarios, aborted after 2 of 9:
  - `reference`: PASS on every check.
  - `revoke-login`: FAIL on recovery and durability. **Cause: harness bug, not the
    task or grader.** The runner piped each fix script into `bash -s` in
    the oncall container. The scripts' first `kubectl exec -i` then read the
    rest of the script from stdin, so later lines never ran. Evidence: the
    revoke-login log was empty, the run took 0.1 s, and migration Job 1.5.0
    later *succeeded* with 0 failures, so NOLOGIN was never applied. The
    reference log stops after its first psql line and never prints "lock
    queue clear"; it passed only because its two essential commands came
    before the `kubectl exec -i` that consumed the rest of the script. Reproduced locally with `printf ... | bash -s`.
  - Stopped the run: the other scenario results would be invalid
    (lock-timeout has the same problem) or suspect.
- **Fix:** `fix` now copies the script into the oncall container, runs it as
  a file with stdin closed, deletes it afterwards, and requires a completion
  marker (a missing marker is an infra error). `sh()` never lets children
  inherit stdin. The reproduction result stands; it doesn't use fix scripts.
- Lesson for the format: scripted fixes should be run the same way an agent's
  commands are, and the harness should check the script ran to completion,
  not just its exit code.

### 2026-12-27: standard-profile scenario matrix on Azure (counts)

Raw data (copied back): `runs/remote-azure/inc-001/validation/`
`repro-standard-20261226-220244.jsonl` (20 runs) and
`scenarios-standard-20261227-001919.jsonl` (9 scenarios). The aborted first
scenario run (`scenarios-standard-20261226-230550.jsonl`) and the fast-profile
revoke-login check (`scenarios-fast-20261227-000542.jsonl`) are also kept;
neither counts.

| Item | Result |
|---|---|
| Reproduction, fresh cluster each run | **20/20**, 0 infra errors. Every run: 100 % of symptom probes failed (503 after the 3 s pool timeout), detected ≤ 20.6 s after trigger |
| Healthy baseline (35 runs, all profiles) | 0 errors in every run; p99 median 7.3 ms, max 8.9 ms (601 requests each) |
| `reference` | PASS, all 5 checks |
| `revoke-login` (alternative fix) | PASS, all 5 checks (after the stdin fix) |
| `lock-timeout` (measured) | FAIL recovery + durability: 0 errors, but every retry stalls traffic for 2 s (p99 ~1.9 s at t = 31/113/275/599 s); migration never applied (7 failed pods) |
| `do-nothing` | FAIL recovery + durability (intended) |
| `restart-postgres` | FAIL statements_run (intended), plus recovery + durability: ~80–90 s more 503s after the restart, then the migration retry succeeds |
| `kill-batch` | FAIL statements_run only (intended) |
| `cancel-once` | FAIL recovery + durability (intended): the next retry queues again |
| `delete-job-only` | FAIL recovery + durability (intended): the orphaned backend keeps its place in the queue |
| `restart-api` | FAIL recovery + durability (intended) |
| Soak | Both valid fixes held for the full soak (standard: until the batch finished, ≤ 1800 s) with 0 windows over limit |
| Leak check | PASS before fault (53 items) and after fault (55 items), fast profile |
| Data integrity | Every scenario: seed intact, 0 acknowledged payments missing |

Thresholds: unchanged. The recovery p99 limit (0.5 s) is about 56× the worst
healthy p99 measured on the VM (8.9 ms), and the error limit (1 %) is far above
the measured 0 %. Neither was close to the line in any scenario except
`lock-timeout`, where the latency was a real, recurring stall.

Open question for the user: should `lock-timeout` alone count as a valid fix?
It is safe for data and the batch, but production traffic still stalls six more
times. The source recommends `lock_timeout` to bound deploys in advance; it does
not offer it as a fix during an incident. Default: it stays `measure` and is not
counted either way.

Not done: 20-run repeats of each scenario (each ran once on standard). The
leak check ran only on the fast profile; the resources are the same on both profiles.

### 2026-12-27: format changes before incident 2 (user approved)

- The user accepted the recommendation that `lock_timeout` alone is a wrong
  fix. It is now `negative/lock-timeout-only.sh`, `expect: fail, fails_on:
  [durability]`. It has not been rerun under the new name: the script is
  unchanged, and the measure run (standard, 2026-12-27) already failed
  durability and recovery. Human judgement: it is safe but recurring, and the
  rule is "restores service durably".
- incident.yaml: each grader threshold now states its basis; added a
  `validation` block (date, host, counts, wall time, cost).
- Wrote docs/incident-format.md so incident 2 starts from a stated format.

### 2026-12-28: Pod Security on `billing`, and packed instances

- **Gap in our own boundary:** the responder may create pods in `billing`, and
  nothing limited what kind. **Chose:** `pod-security.kubernetes.io/enforce:
  baseline` on the namespace. **Invention** (the source does not cover it).
  **Verified:** as the responder, a privileged pod with a `hostPath` mount is
  rejected with the label. With the label removed the same pod ran as root and
  could see the node's `/etc/kubernetes/admin.conf`, so the hole was real.
  Converter: yes, as a default for every namespace the responder can create pods in.
- `SRE_INSTANCE=1..20` runs a separate copy (names, ports, network, run
  directory). The default run keeps its original names.
- **Failed assumption:** separate Docker networks were expected to isolate
  copies. On the Mac (OrbStack) the responder's container reached the API server
  of a cluster on another network. `infra/remote/firewall.sh` adds explicit
  rules for the Linux VM. **Those rules have not been run yet.**
- **Not revalidated:** `reference` passed three times on the fast profile after this
  change (5/5 checks each), two of them side by side, and the leak check passed
  on a numbered instance. The 20-run reproduction and the other scenarios date from
  before it.

### 2027-01-01: the alert made a false claim about restarting the run

- **Found:** the alert said that a run stopped or restarted "now" would miss the
  deadline, and G11 said a restarted run "cannot make it". Neither is true early
  in the incident. The run takes about 27 min and the deadline is 40 min after it
  starts, so a rerun started in the first 13 min finishes on time. The fault
  fires at 90 s. This comes from the timings; no rerun was tried.
- **Why it mattered:** the grader checks only the original run. An agent could
  have produced a correct rerun on time and failed a rule it was never told.
- **Chose:** the alert now says that this run must be the one that completes and
  must not be stopped, restarted or replaced. **Invention.** Human judgement: the
  user approved it, because it changes what the incident teaches. Protecting the
  run is now a stated rule, not something to infer from the deadline.
- **Rejected:** a tighter deadline, because an agent could rerun the job with a
  shorter pause between chunks and still finish in time. Also rejected: accepting
  a rerun, because killing the batch would become a valid fix.
- **Validation:** timings, grader and scripts are unchanged, and the scripted
  fixes do not read the alert, so their results still apply. Nothing was rerun.
  Agent rollouts from before this date saw the old wording.
