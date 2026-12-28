"""Lifecycle runner for inc-001.

    uv run python incidents/inc-001/run.py <step> [options]

Steps (each runnable on its own, state is kept in runs/inc-001/current):
    setup, check-healthy, trigger, check-symptoms, fix <scenario>, grade,
    teardown, leak-check, shell, validate-repro, validate-scenarios

Exit codes: 0 pass, 1 task failure (check failed), 2 infrastructure error,
3 fault did not reproduce.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parents[1]))

from environment import loadgen, seed  # noqa: E402
from environment.jobs import migration_job, statements_job  # noqa: E402

from common import harness, nodeimage  # noqa: E402
from common.harness import InfraError, ReproFailure, log, sh, wait_until  # noqa: E402, F401

H = harness.Harness(ROOT, cluster="sre-lab", ops_container="sre-lab-oncall")
CFG = H.cfg
assert CFG["cluster"]["name"] == H.base_cluster
REPO = harness.REPO
RUNS = H.runs
STATE_DIR = H.state_dir
STATE_FILE = H.state_file
KUBECONFIG = H.kubeconfig
CLUSTER = H.cluster
NS = CFG["cluster"]["namespace"]
OPS = H.ops_container
OPS_IMAGE = "oncall-shell:1"
NODE_IMAGE = CFG["versions"]["node_image"]
API_URL = loadgen.DEFAULT_URL
EXTERNAL_IMAGES = [CFG["versions"]["postgres"], CFG["versions"]["prometheus"],
                   CFG["versions"]["postgres_exporter"]]
APP_IMAGES = ["billing:1.4.0", "billing:1.5.0"]
SEED_SIZE = seed.SeedSize()

kubectl = H.kubectl
apply = H.apply
load_state = H.load_state
save_state = H.save_state
profile = H.profile
write_result = H.write_result
cluster_exists = H.cluster_exists


def psql(sql: str, *, db: str = "billing", check: bool = True, timeout: float = 60) -> str:
    """Run SQL as the Postgres superuser via the local socket (grader/harness only)."""
    return kubectl("exec", "-i", "-n", NS, "postgres-0", "-c", "postgres", "--",
                   "psql", "-U", "postgres", "-d", db, "-qAtX", "-v", "ON_ERROR_STOP=1",
                   "-c", sql, check=check, timeout=timeout).strip()


# ---------------------------------------------------------------- setup


def build_images() -> None:
    app = ROOT / "environment" / "app"
    log("building images")
    sh(["docker", "build", "-q", "--build-arg", "MIGRATIONS_UP_TO=0004", "-t", "billing:1.4.0",
        str(app)], timeout=900)
    sh(["docker", "build", "-q", "-t", "billing:1.5.0", str(app)], timeout=900)
    sh(["docker", "build", "-q", "-t", OPS_IMAGE, str(ROOT / "environment" / "ops")],
       timeout=900)


def step_prepare(args: argparse.Namespace) -> int:
    build_images()
    tag = nodeimage.bake(NODE_IMAGE, EXTERNAL_IMAGES, APP_IMAGES)
    nodeimage.marker(ROOT.name).write_text(tag)
    log(f"node image ready: {tag}")
    return 0


def start_ops_box(state: dict[str, Any]) -> None:
    token = kubectl("create", "token", "oncall", "-n", NS, "--duration", "8h").strip()
    H.start_ops_box(image=OPS_IMAGE, token=token, context="billing-prod", namespace=NS,
                    alert=STATE_DIR / "alert.md")


def render_alert(state: dict[str, Any]) -> None:
    deadline = dt.datetime.fromisoformat(state["statements_deadline"])
    text = (ROOT / "alert.md").read_text().format(
        deadline_utc=deadline.strftime("%H:%M UTC"),
        api_host=f"{CLUSTER}-control-plane",
    )
    (STATE_DIR / "alert.md").write_text(text)


def start_background_load(state: dict[str, Any]) -> None:
    out = STATE_DIR / "traffic.jsonl"
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "environment" / "loadgen.py"), "--out", str(out),
         "--rate", str(CFG["load"]["background_rps"])],
        stdout=(STATE_DIR / "loadgen.log").open("w"), stderr=subprocess.STDOUT,
        start_new_session=True)
    state["loadgen_pid"] = proc.pid


def stop_background_load(state: dict[str, Any]) -> None:
    pid = state.get("loadgen_pid")
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            os.kill(pid, 0)
            time.sleep(0.2)
    except ProcessLookupError:
        pass


def step_setup(args: argparse.Namespace) -> int:
    for tool in ("docker", "kind", "kubectl"):
        if not shutil.which(tool):
            raise InfraError(f"{tool} not installed")
    if cluster_exists() or STATE_FILE.exists():
        log("removing previous run")
        step_teardown(argparse.Namespace(images=False, label="superseded"))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    prof = CFG["profiles"][args.profile]
    state: dict[str, Any] = {"profile": args.profile, "setup_started": time.time()}
    save_state(state)

    baked = H.prebaked_image()
    if not baked:
        build_images()
    log(f"creating kind cluster {CLUSTER}")
    H.create_cluster(image=baked or NODE_IMAGE, wait="180s", timeout=600,
                     config=ROOT / "environment" / "kind-config.yaml")
    # Only our single-platform builds are side-loaded. Public images are pulled by
    # the node from their registries: `kind load` fails on multi-platform images
    # from Docker's containerd image store ("content digest ... not found").
    if not baked:
        log("loading images into the node")
        sh(["kind", "load", "docker-image", "--name", CLUSTER, *APP_IMAGES], timeout=900)

    manifests = ROOT / "environment" / "manifests"
    apply(manifests / "00-namespace.yaml")
    apply(manifests / "10-postgres.yaml")
    kubectl("rollout", "status", "-n", NS, "statefulset/postgres", "--timeout=300s",
            timeout=320)
    wait_until("billing database", lambda: psql("select 1", check=False) == "1", 120)

    log("applying release 1.4.0 migrations")
    apply(migration_job("1.4.0"))
    kubectl("wait", "-n", NS, "--for=condition=complete", "job/schema-migrate-1-4-0",
            "--timeout=180s", timeout=200)

    log("loading seed data")
    for table, cols, rows in (
        ("accounts", "id,email,plan,balance_cents", seed.accounts(SEED_SIZE)),
        ("payments", "id,account_id,amount_cents,idempotency_key,created_at",
         seed.payments(SEED_SIZE)),
    ):
        kubectl("exec", "-i", "-n", NS, "postgres-0", "-c", "postgres", "--", "psql",
                "-U", "postgres", "-d", "billing", "-v", "ON_ERROR_STOP=1", "-qc",
                f"\\copy {table}({cols}) from stdin with csv", input=seed.csv_bytes(rows),
                timeout=300)
    psql("select setval('payments_id_seq', (select max(id) from payments)); analyze;")

    apply(manifests / "20-api.yaml")
    apply(manifests / "30-monitoring.yaml")
    apply(manifests / "40-oncall-rbac.yaml")
    for d in ("billing-api", "postgres-exporter", "prometheus"):
        kubectl("rollout", "status", "-n", NS, f"deployment/{d}", "--timeout=300s",
                timeout=320)
    wait_until("API serving", lambda: httpx.get(f"{API_URL}/accounts/1", timeout=3)
               .status_code == 200, 120)

    start_background_load(state)
    save_state(state)

    run_id = str(uuid.uuid4())
    log(f"starting statements run {run_id}")
    apply(statements_job(seed.PERIOD, run_id, prof["statements_chunk_size"],
                         prof["statements_chunk_pause_s"]))

    def run_holding_lock() -> str:
        return psql(
            "select r.started_at from statement_runs r where r.run_id = "
            f"'{run_id}' and r.status = 'running' and exists ("
            " select 1 from pg_locks l join pg_stat_activity a using (pid)"
            " where a.application_name = 'statements' and l.relation = 'accounts'::regclass"
            " and l.mode = 'AccessShareLock' and l.granted)", check=False)

    started = wait_until("statements run holding its snapshot", run_holding_lock, 180)
    started_at = dt.datetime.fromisoformat(started.replace(" ", "T"))
    deadline = started_at + dt.timedelta(minutes=prof["statements_deadline_min"])
    state.update(run_id=run_id, statements_started_at=started_at.isoformat(),
                 statements_deadline=deadline.isoformat(), setup_finished=time.time())
    render_alert(state)
    start_ops_box(state)
    save_state(state)
    log("setup complete")
    return 0


# ---------------------------------------------------------------- checks


def step_check_healthy(args: argparse.Namespace) -> int:
    state = load_state()
    g = CFG["grader"]
    recs = loadgen.probe(20, rate=CFG["load"]["probe_rps"],
                         out=STATE_DIR / "probe-healthy.jsonl")
    summ = loadgen.summarize(recs)
    waiters = int(psql("select count(*) from pg_locks where not granted"))
    run_status = psql(f"select status from statement_runs where run_id = '{state['run_id']}'")
    holder = psql("select count(*) from pg_stat_activity where application_name='statements'"
                  " and xact_start is not null")
    checks = {
        "api_error_rate": summ["error_rate"] <= g["max_error_rate"],
        "api_p99": summ["p99_s"] <= g["max_p99_s"],
        "no_lock_waiters": waiters == 0,
        "statements_running": run_status == "running" and holder == "1",
    }
    result = {"passed": all(checks.values()), "checks": checks, "load": summ,
              "lock_waiters": waiters, "statements_status": run_status, "at": time.time()}
    write_result("healthy", result)
    H.record_baseline(state["profile"], summ)
    log(f"healthy: {json.dumps(result['checks'])} load={summ}")
    if not result["passed"]:
        raise InfraError(f"environment not healthy before fault: {result}")
    return 0


def step_trigger(args: argparse.Namespace) -> int:
    state = load_state()
    from fault import trigger  # hidden; imported only here

    started = dt.datetime.fromisoformat(state["statements_started_at"])
    fire_at = started + dt.timedelta(seconds=profile(state)["trigger_after_s"])
    wait = (fire_at - dt.datetime.now(dt.UTC)).total_seconds()
    if wait > 0 and not args.now:
        log(f"trigger scheduled for {fire_at:%H:%M:%S} UTC ({wait:.0f}s)")
        time.sleep(wait)  # a schedule, not a readiness wait
    apply(trigger.manifest())
    state["trigger_at"] = time.time()
    save_state(state)
    log("trigger: release 1.5.0 migration job created")
    return 0


def lock_chain() -> list[dict[str, Any]]:
    out = psql(
        "select json_agg(row_to_json(t)) from ("
        " select a.pid, a.application_name, a.usename, a.wait_event_type, a.state,"
        "  pg_blocking_pids(a.pid) as blocked_by, left(a.query, 80) as query"
        " from pg_stat_activity a where a.datname = 'billing' and a.pid <> pg_backend_pid()"
        " and (a.wait_event_type = 'Lock' or a.application_name in ('statements','migrate'))"
        ") t")
    return json.loads(out) if out else []


def step_check_symptoms(args: argparse.Namespace) -> int:
    state = load_state()

    def alter_blocked_by_statements() -> list[dict[str, Any]]:
        chain = lock_chain()
        stmt = {r["pid"] for r in chain if r["application_name"] == "statements"}
        alter = [r for r in chain if r["application_name"] == "migrate"
                 and r["wait_event_type"] == "Lock" and stmt & set(r["blocked_by"])]
        return chain if alter else []

    chain = wait_until("migration waiting on the statements run's lock",
                       alter_blocked_by_statements, 90, exc=ReproFailure)
    # Let the API's pool fill: requests queue behind the ALTER until every
    # connection is stuck, then new requests time out on the pool.
    pool_full = wait_until("API pool exhausted", lambda: _pool_waiting() > 0, 60,
                           exc=ReproFailure)
    recs = loadgen.probe(15, rate=CFG["load"]["probe_rps"],
                         out=STATE_DIR / "probe-symptoms.jsonl")
    summ = loadgen.summarize(recs)
    api_waiters = sum(1 for r in lock_chain() if r["application_name"] == "billing-api")
    checks = {
        "alter_waits_on_statements": True,
        "api_queries_queued_on_lock": api_waiters >= 1,
        "api_failing": summ["error_rate"] >= 0.5,
        "pool_exhausted": pool_full > 0,
    }
    result = {"passed": all(checks.values()), "checks": checks, "load": summ,
              "lock_chain": chain, "api_lock_waiters": api_waiters,
              "seconds_after_trigger": round(time.time() - state["trigger_at"], 1)}
    write_result("symptoms", result)
    log(f"symptoms: {json.dumps(checks)} load={summ}")
    if not result["passed"]:
        raise ReproFailure(f"symptoms incomplete: {checks}")
    return 0


def _pool_waiting() -> float:
    """Sum of db_pool_requests_waiting across API pods, read via the API pods directly."""
    total = 0.0
    pods = kubectl("get", "pods", "-n", NS, "-l", "app=billing-api", "-o",
                   "jsonpath={.items[*].metadata.name}").split()
    for pod in pods:
        out = kubectl("exec", "-n", NS, pod, "--", "python", "-c",
                      "import urllib.request;print(urllib.request.urlopen("
                      "'http://127.0.0.1:8080/metrics',timeout=5).read().decode())",
                      check=False, timeout=30)
        for line in out.splitlines():
            if line.startswith("db_pool_requests_waiting "):
                total += float(line.split()[1])
    return total


# ---------------------------------------------------------------- fix / grade


def step_fix(args: argparse.Namespace) -> int:
    state = load_state()
    limit_s = profile(state)["agent_time_limit_min"] * 60
    state.update(H.run_fix(args.scenario, agent_deadline=state["trigger_at"] + limit_s))
    save_state(state)
    return 0


def step_grade(args: argparse.Namespace) -> int:
    from grader import grade  # hidden; imported only here

    state = load_state()
    state.setdefault("agent_end", time.time())
    save_state(state)
    ctx = grade.Context(cfg=CFG, state=state, state_dir=STATE_DIR, psql=psql,
                        kubectl=kubectl, log=log)
    results = grade.grade(ctx)
    write_result("results", results)
    (STATE_DIR / "reward.json").write_text(json.dumps(results["reward"], indent=2))
    for c in results["checks"]:
        log(f"grade: {c['name']}: {'PASS' if c['passed'] else 'FAIL'}  {c['summary']}")
    log(f"grade: overall {'PASS' if results['passed'] else 'FAIL'}")
    return 0 if results["passed"] else 1


# ---------------------------------------------------------------- teardown & misc


def step_teardown(args: argparse.Namespace) -> int:
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
        stop_background_load(state)
    H.remove_ops_box()
    H.delete_cluster()
    H.archive_run(getattr(args, "label", None) or "run")
    KUBECONFIG.unlink(missing_ok=True)
    if getattr(args, "images", False):
        for img in ("billing:1.4.0", "billing:1.5.0", OPS_IMAGE, *EXTERNAL_IMAGES):
            sh(["docker", "rmi", img], check=False)
    return 0


def step_shell(args: argparse.Namespace) -> int:
    return H.shell()


def step_leak_check(args: argparse.Namespace) -> int:
    from grader import leakcheck

    result = leakcheck.run(kubectl=kubectl, sh=sh, ops=OPS,
                           images=["billing:1.4.0", "billing:1.5.0", OPS_IMAGE])
    write_result("leak-check", result)
    for f in result["findings"]:
        log(f"leak: {f}")
    log(f"leak-check: {'PASS' if result['passed'] else 'FAIL'} "
        f"({result['scanned']} items scanned)")
    return 0 if result["passed"] else 1


# ---------------------------------------------------------------- cli

STEPS = harness.Steps(
    setup=step_setup, check_healthy=step_check_healthy, trigger=step_trigger,
    check_symptoms=step_check_symptoms, fix=step_fix, grade=step_grade,
    teardown=step_teardown, leak_check=step_leak_check, shell=step_shell,
    prepare=step_prepare)


if __name__ == "__main__":
    sys.exit(harness.main(H, STEPS, __doc__))
