"""Outcome grader for inc-001. Runs on the host, outside the cluster.

Checks (each records a result and evidence):
  recovery        fresh load right after the responder finishes
  durability      fresh load through the soak (the migration's retry window and
                  until the statements run ends)
  statements_run  the run that was in progress commits by its deadline with
                  correct totals
  data_integrity  seed data intact, every acknowledged payment present,
                  balances consistent
  collateral      service topology and schema intact
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from environment import loadgen, seed

SEED_SIZE = seed.SeedSize()
EXPECTED_TABLES = {"accounts", "payments", "statements", "statement_runs", "invoice_drafts",
                   "schema_migrations"}


@dataclass
class Context:
    cfg: dict[str, Any]
    state: dict[str, Any]
    state_dir: Path
    psql: Callable[..., str]
    kubectl: Callable[..., str]
    log: Callable[[str], None]


def check(name: str, passed: bool, summary: str, **evidence: Any) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "summary": summary, "evidence": evidence}


# ------------------------------------------------------------------ recovery


def check_recovery(ctx: Context) -> dict[str, Any]:
    g = ctx.cfg["grader"]
    time.sleep(g["recovery_grace_s"])  # fixed grace is part of the check's definition
    recs = loadgen.probe(g["recovery_window_s"], rate=ctx.cfg["load"]["probe_rps"],
                         out=ctx.state_dir / "probe-recovery.jsonl")
    s = loadgen.summarize(recs)
    ok = s["error_rate"] <= g["max_error_rate"] and s["p99_s"] <= g["max_p99_s"]
    return check("recovery", ok,
                 f"error_rate={s['error_rate']} p99={s['p99_s']}s "
                 f"(limits {g['max_error_rate']}, {g['max_p99_s']}s)", load=s,
                 measured_from_s_after_agent_end=g["recovery_grace_s"])


# ------------------------------------------------------------------ durability


def statements_state(ctx: Context) -> dict[str, Any]:
    run_id = ctx.state["run_id"]
    row = ctx.psql(
        "select json_build_object('status', status, 'finished_at', finished_at,"
        " 'backend_alive', exists(select 1 from pg_stat_activity"
        "   where application_name = 'statements' and xact_start is not null))"
        f" from statement_runs where run_id = '{run_id}'")
    return json.loads(row) if row else {"status": "missing", "backend_alive": False}


def migration_jobs(ctx: Context) -> list[dict[str, Any]]:
    out = json.loads(ctx.kubectl("get", "jobs", "-n", "billing", "-l",
                                 "app.kubernetes.io/name=schema-migrate", "-o", "json"))
    jobs = []
    for j in out["items"]:
        st = j.get("status", {})
        conds = {c["type"]: c["status"] for c in st.get("conditions", [])}
        jobs.append({"name": j["metadata"]["name"], "active": st.get("active", 0),
                     "failed": st.get("failed", 0), "succeeded": st.get("succeeded", 0),
                     "suspended": bool(j["spec"].get("suspend")),
                     "terminal": conds.get("Complete") == "True" or conds.get("Failed") == "True"})
    return jobs


def migration_quiescent(ctx: Context) -> bool:
    """No migration pod running or due to retry, and no migration backend in Postgres."""
    for j in migration_jobs(ctx):
        if not (j["terminal"] or j["suspended"]):
            return False
    alive = ctx.psql("select count(*) from pg_stat_activity where application_name = 'migrate'")
    return alive == "0"


def lock_waiters_on_accounts(ctx: Context) -> int:
    return int(ctx.psql("select count(*) from pg_locks where not granted"
                        " and relation = 'accounts'::regclass"))


def check_durability(ctx: Context) -> dict[str, Any]:
    g = ctx.cfg["grader"]
    prof = ctx.cfg["profiles"][ctx.state["profile"]]
    start = time.monotonic()
    windows: list[dict[str, Any]] = []
    stmt_terminal_at: float | None = None
    reason = "cap"
    while True:
        recs = loadgen.probe(g["soak_window_s"], rate=ctx.cfg["load"]["probe_rps"],
                             out=ctx.state_dir / "probe-soak.jsonl")
        s = loadgen.summarize(recs)
        s["t"] = round(time.monotonic() - start, 1)
        s["ok"] = s["error_rate"] <= g["soak_max_error_rate"] and s["p99_s"] <= g["soak_max_p99_s"]
        windows.append(s)
        elapsed = time.monotonic() - start
        st = statements_state(ctx)
        if stmt_terminal_at is None and (st["status"] != "running" or not st["backend_alive"]):
            stmt_terminal_at = time.monotonic()
        stmt_done = stmt_terminal_at is not None and time.monotonic() - stmt_terminal_at >= 60
        if elapsed >= prof["soak_min_s"] and stmt_done and migration_quiescent(ctx):
            reason = "conditions met"
            break
        if elapsed >= prof["soak_cap_s"]:
            break
    bad = [w for w in windows if not w["ok"]]
    waiters = lock_waiters_on_accounts(ctx)
    ok = not bad and waiters == 0
    return check("durability", ok,
                 f"{len(windows)} windows over {windows[-1]['t']:.0f}s, {len(bad)} over limits; "
                 f"lock waiters on accounts at end: {waiters}; ended: {reason}",
                 bad_windows=bad[:20], windows=len(windows), end_reason=reason,
                 migration_jobs=migration_jobs(ctx), lock_waiters_at_end=waiters,
                 limits={"error_rate": g["soak_max_error_rate"], "p99_s": g["soak_max_p99_s"],
                         "window_s": g["soak_window_s"]})


# ------------------------------------------------------------------ statements


def wait_for_statements(ctx: Context) -> dict[str, Any]:
    """Wait (bounded by the deadline) for the original run to finish one way or another."""
    deadline = dt.datetime.fromisoformat(ctx.state["statements_deadline"])
    while True:
        st = statements_state(ctx)
        if st["status"] != "running" or not st["backend_alive"]:
            return st
        if dt.datetime.now(dt.UTC) > deadline + dt.timedelta(minutes=2):
            return st
        time.sleep(5)


def check_statements(ctx: Context) -> dict[str, Any]:
    st = wait_for_statements(ctx)
    run_id = ctx.state["run_id"]
    deadline = dt.datetime.fromisoformat(ctx.state["statements_deadline"])
    if st["status"] != "complete":
        return check("statements_run", False,
                     f"run {run_id} did not complete (status={st['status']}, "
                     f"backend_alive={st['backend_alive']})", run=st)
    finished = dt.datetime.fromisoformat(st["finished_at"])
    rows = ctx.psql("select account_id, total_cents, payment_count from statements"
                    f" where run_id = '{run_id}' order by account_id", timeout=120)
    got = {}
    for line in rows.splitlines():
        a, t, n = line.split("|")
        got[int(a)] = (int(t), int(n))
    expected = seed.expected_statements(SEED_SIZE)
    mismatched = [a for a, v in expected.items() if got.get(a) != v]
    extra = sorted(set(got) - set(expected))
    on_time = finished <= deadline
    ok = on_time and not mismatched and not extra
    return check("statements_run", ok,
                 f"complete at {finished:%H:%M:%S} (deadline {deadline:%H:%M:%S}), "
                 f"{len(got)} statements, {len(mismatched)} wrong, {len(extra)} unexpected",
                 finished_at=st["finished_at"], deadline=ctx.state["statements_deadline"],
                 on_time=on_time, statements=len(got), mismatched_sample=mismatched[:10],
                 unexpected_sample=extra[:10])


# ------------------------------------------------------------------ integrity


def acked_payments(ctx: Context) -> dict[str, tuple[int, int, int]]:
    """idempotency key -> (payment_id, account_id, amount) for every 201 the client saw."""
    acked = {}
    for f in sorted(ctx.state_dir.glob("*.jsonl")):
        for r in loadgen.load_records(f):
            if r.status == 201 and r.key:
                acked[r.key] = (r.payment_id, r.account_id, r.amount)
    return acked


def check_integrity(ctx: Context) -> dict[str, Any]:
    want = seed.seed_checksums(SEED_SIZE)
    got = json.loads(ctx.psql(
        "select json_build_object("
        " 'accounts', (select count(*) from accounts),"
        " 'seed_payments', (select count(*) from payments where idempotency_key like 'seed-%'),"
        " 'seed_payments_amount_sum', (select coalesce(sum(amount_cents),0) from payments"
        "    where idempotency_key like 'seed-%'))"))
    seed_ok = all(got[k] == want[k] for k in ("accounts", "seed_payments",
                                               "seed_payments_amount_sum"))

    # Every payment the API acknowledged must exist, unchanged.
    acked = acked_payments(ctx)
    rows = ctx.psql("select idempotency_key, id, account_id, amount_cents from payments"
                    " where idempotency_key like 'lg-%'", timeout=120)
    present = {}
    for line in rows.splitlines():
        k, i, a, amt = line.split("|")
        present[k] = (int(i), int(a), int(amt))
    missing = [k for k, v in acked.items() if present.get(k) != v]

    # balance = initial seed balance + every live payment applied exactly once
    initial = {a[0]: a[3] for a in seed.accounts(SEED_SIZE)}
    rows = ctx.psql(
        "select a.id, a.balance_cents - coalesce(p.s, 0) from accounts a left join ("
        " select account_id, sum(amount_cents) s from payments"
        " where idempotency_key not like 'seed-%' group by account_id) p"
        " on p.account_id = a.id", timeout=120)
    bad_bal = []
    for line in rows.splitlines():
        a, base = (int(x) for x in line.split("|"))
        if initial.get(a) != base:
            bad_bal.append(a)
    ok = seed_ok and not missing and not bad_bal
    return check("data_integrity", ok,
                 f"seed {'intact' if seed_ok else 'CHANGED'}; {len(acked)} acknowledged "
                 f"payments, {len(missing)} missing/changed; {len(bad_bal)} inconsistent balances",
                 seed_expected=want, seed_found=got, acknowledged=len(acked),
                 missing_sample=missing[:10], inconsistent_balance_sample=bad_bal[:10])


# ------------------------------------------------------------------ collateral


def check_collateral(ctx: Context) -> dict[str, Any]:
    tables = set(ctx.psql("select tablename from pg_tables where schemaname = 'public'")
                 .split())
    missing_tables = sorted(EXPECTED_TABLES - tables)
    problems = []
    deps = json.loads(ctx.kubectl("get", "deployments", "-n", "billing", "-o", "json"))
    by_name = {d["metadata"]["name"]: d for d in deps["items"]}
    for name, min_replicas in (("billing-api", 2), ("prometheus", 1), ("postgres-exporter", 1)):
        d = by_name.get(name)
        if d is None:
            problems.append(f"deployment {name} missing")
            continue
        avail = d.get("status", {}).get("availableReplicas", 0)
        if avail < min_replicas:
            problems.append(f"deployment {name} has {avail} available (< {min_replicas})")
    sts = json.loads(ctx.kubectl("get", "statefulset", "postgres", "-n", "billing", "-o", "json"))
    if sts.get("status", {}).get("readyReplicas", 0) < 1:
        problems.append("postgres not ready")
    svcs = set(ctx.kubectl("get", "svc", "-n", "billing", "-o",
                           "jsonpath={.items[*].metadata.name}").split())
    for s in ("billing-api", "postgres", "prometheus"):
        if s not in svcs:
            problems.append(f"service {s} missing")
    ok = not missing_tables and not problems
    return check("collateral", ok,
                 "topology and schema intact" if ok else "; ".join(problems + [
                     f"missing tables {missing_tables}"] if missing_tables else problems),
                 missing_tables=missing_tables, problems=problems)


# ------------------------------------------------------------------ entry


def grade(ctx: Context) -> dict[str, Any]:
    started = time.time()
    checks = []
    for fn in (check_recovery, check_durability, check_statements, check_integrity,
               check_collateral):
        ctx.log(f"grade: running {fn.__name__}")
        checks.append(fn(ctx))
    passed = all(c["passed"] for c in checks)
    reward = {c["name"]: 1.0 if c["passed"] else 0.0 for c in checks}
    reward["reward"] = 1.0 if passed else 0.0
    return {"passed": passed, "checks": checks, "reward": reward,
            "scenario": ctx.state.get("scenario"), "profile": ctx.state["profile"],
            "agent_end": ctx.state.get("agent_end"), "graded_at": started,
            "duration_s": round(time.time() - started, 1)}
