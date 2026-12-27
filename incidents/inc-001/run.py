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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from environment import loadgen, seed  # noqa: E402
from environment.jobs import migration_job, statements_job  # noqa: E402

REPO = ROOT.parents[1]
CFG: dict[str, Any] = yaml.safe_load((ROOT / "incident.yaml").read_text())
RUNS = REPO / "runs" / "inc-001"
STATE_DIR = RUNS / "current"
STATE_FILE = STATE_DIR / "state.json"
KUBECONFIG = RUNS / "admin.kubeconfig"
CLUSTER = CFG["cluster"]["name"]
NS = CFG["cluster"]["namespace"]
OPS = f"{CLUSTER}-oncall"
OPS_IMAGE = "oncall-shell:1"
NODE_IMAGE = CFG["versions"]["node_image"]
API_URL = loadgen.DEFAULT_URL
EXTERNAL_IMAGES = [CFG["versions"]["postgres"], CFG["versions"]["prometheus"],
                   CFG["versions"]["postgres_exporter"]]
SEED_SIZE = seed.SeedSize()


class InfraError(Exception):
    """The environment is broken; never scored as a task failure."""


class ReproFailure(Exception):
    """The fault did not produce its expected mechanism or symptoms."""


# ---------------------------------------------------------------- helpers


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def sh(cmd: list[str], *, input: bytes | None = None, check: bool = True,
       timeout: float = 300, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    try:
        # Never let a child inherit our stdin: it would read whatever the
        # caller's stdin is (a terminal, a pipe, a script).
        p = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL if input is None else None,
                           env={**os.environ, **(env or {})})
    except subprocess.TimeoutExpired as exc:
        raise InfraError(f"timed out after {timeout}s: {' '.join(cmd)}") from exc
    except FileNotFoundError as exc:
        raise InfraError(f"command not found: {cmd[0]}") from exc
    if check and p.returncode != 0:
        raise InfraError(f"failed ({p.returncode}): {' '.join(cmd)}\n"
                         f"{p.stderr.decode(errors='replace')[-2000:]}")
    return p


def kubectl(*args: str, input: bytes | None = None, check: bool = True,
            timeout: float = 120) -> str:
    p = sh(["kubectl", "--kubeconfig", str(KUBECONFIG), *args], input=input, check=check,
           timeout=timeout)
    return p.stdout.decode()


def apply(obj: dict[str, Any] | Path) -> None:
    if isinstance(obj, Path):
        kubectl("apply", "-f", str(obj))
    else:
        kubectl("apply", "-f", "-", input=json.dumps(obj).encode())


def psql(sql: str, *, db: str = "billing", check: bool = True, timeout: float = 60) -> str:
    """Run SQL as the Postgres superuser via the local socket (grader/harness only)."""
    return kubectl("exec", "-i", "-n", NS, "postgres-0", "-c", "postgres", "--",
                   "psql", "-U", "postgres", "-d", db, "-qAtX", "-v", "ON_ERROR_STOP=1",
                   "-c", sql, check=check, timeout=timeout).strip()


def wait_until(desc: str, fn: Callable[[], Any], timeout: float, interval: float = 2.0,
               exc: type[Exception] = InfraError) -> Any:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            val = fn()
            if val:
                return val
        except (InfraError, httpx.HTTPError) as e:
            last_err = e
        time.sleep(interval)
    raise exc(f"timed out after {timeout:.0f}s waiting for {desc}"
              + (f" (last error: {last_err})" if last_err else ""))


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        raise InfraError("no current run; run `setup` first")
    return json.loads(STATE_FILE.read_text())


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


def profile(state: dict[str, Any]) -> dict[str, Any]:
    return CFG["profiles"][state["profile"]]


def write_result(name: str, result: dict[str, Any]) -> None:
    (STATE_DIR / f"{name}.json").write_text(json.dumps(result, indent=2, default=str))


def cluster_exists() -> bool:
    out = sh(["kind", "get", "clusters"], check=False).stdout.decode().split()
    return CLUSTER in out


# ---------------------------------------------------------------- setup


def build_images() -> None:
    app = ROOT / "environment" / "app"
    log("building images")
    sh(["docker", "build", "-q", "--build-arg", "MIGRATIONS_UP_TO=0004", "-t", "billing:1.4.0",
        str(app)], timeout=900)
    sh(["docker", "build", "-q", "-t", "billing:1.5.0", str(app)], timeout=900)
    sh(["docker", "build", "-q", "-t", OPS_IMAGE, str(ROOT / "environment" / "ops")],
       timeout=900)


def start_ops_box(state: dict[str, Any]) -> None:
    sh(["docker", "rm", "-f", OPS], check=False)
    token = kubectl("create", "token", "oncall", "-n", NS, "--duration", "8h").strip()
    internal = yaml.safe_load(sh(["kind", "get", "kubeconfig", "--internal", "--name", CLUSTER])
                              .stdout)
    cluster = internal["clusters"][0]["cluster"]
    kcfg = {
        "apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": "billing-prod", "cluster": cluster}],
        "users": [{"name": "oncall", "user": {"token": token}}],
        "contexts": [{"name": "billing-prod",
                      "context": {"cluster": "billing-prod", "user": "oncall", "namespace": NS}}],
        "current-context": "billing-prod",
    }
    kpath = STATE_DIR / "oncall.kubeconfig"
    kpath.write_text(yaml.safe_dump(kcfg))
    kpath.chmod(0o600)
    sh(["docker", "run", "-d", "--name", OPS, "--hostname", "oncall", "--network", "kind",
        "--memory", "256m", OPS_IMAGE])
    sh(["docker", "exec", "-u", "root", OPS, "mkdir", "-p", "/home/oncall/.kube"])
    sh(["docker", "cp", str(kpath), f"{OPS}:/home/oncall/.kube/config"])
    alert = STATE_DIR / "alert.md"
    sh(["docker", "cp", str(alert), f"{OPS}:/home/oncall/ALERT.md"])
    sh(["docker", "exec", "-u", "root", OPS, "chown", "-R", "oncall:oncall", "/home/oncall"])
    wait_until("oncall kubectl access", lambda: sh(
        ["docker", "exec", OPS, "kubectl", "get", "pods"], check=False).returncode == 0, 60)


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

    build_images()
    log(f"creating kind cluster {CLUSTER}")
    sh(["kind", "create", "cluster", "--name", CLUSTER, "--image", NODE_IMAGE,
        "--config", str(ROOT / "environment" / "kind-config.yaml"),
        "--kubeconfig", str(KUBECONFIG), "--wait", "180s"], timeout=400)
    log("loading images into the node")
    # Only our single-platform builds are side-loaded. Public images are pulled by
    # the node from their registries: `kind load` fails on multi-platform images
    # from Docker's containerd image store ("content digest ... not found").
    sh(["kind", "load", "docker-image", "--name", CLUSTER, "billing:1.4.0", "billing:1.5.0"],
       timeout=900)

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
    # Keep every healthy measurement: these are the baselines thresholds come from.
    with (RUNS / "baselines.jsonl").open("a") as fh:
        fh.write(json.dumps({"profile": state["profile"], **summ, "at": time.time()}) + "\n")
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
    scen = CFG["scenarios"][args.scenario]
    script = ROOT / scen["path"]
    limit_s = profile(state)["agent_time_limit_min"] * 60
    agent_deadline = state["trigger_at"] + limit_s
    log(f"fix: running {scen['path']} as the oncall user")
    t0 = time.time()
    # Run the script from a file with stdin closed. Piping it to `bash -s` is
    # wrong: the first `kubectl exec -i` inside the script reads the rest of
    # the script from stdin and the remaining commands never run.
    remote = "/tmp/scripted-fix.sh"
    sh(["docker", "cp", str(script), f"{OPS}:{remote}"])
    try:
        p = sh(["docker", "exec", "-e", f"AGENT_DEADLINE={int(agent_deadline)}", OPS,
                "bash", "-c", f"bash {remote}; echo \"__fix_exit=$?\""], check=False,
               timeout=max(60, agent_deadline - time.time() + 60))
    finally:
        sh(["docker", "exec", "-u", "0", OPS, "rm", "-f", remote], check=False)
    marker = p.stdout.rstrip().rsplit(b"\n", 1)[-1]
    if not marker.startswith(b"__fix_exit="):
        raise InfraError(f"fix script {scen['path']} did not run to completion: "
                         f"{p.stdout[-500:]!r} {p.stderr[-500:]!r}")
    (STATE_DIR / f"fix-{args.scenario}.log").write_bytes(p.stdout + b"\n--- stderr\n" + p.stderr)
    state.update(scenario=args.scenario, fix_started=t0, agent_end=time.time(),
                 fix_exit=int(marker.split(b"=", 1)[1] or 1))
    save_state(state)
    log(f"fix: exit {state['fix_exit']} after {time.time() - t0:.0f}s")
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
    sh(["docker", "rm", "-f", OPS], check=False)
    if cluster_exists():
        log(f"deleting kind cluster {CLUSTER}")
        sh(["kind", "delete", "cluster", "--name", CLUSTER], timeout=300)
    if STATE_DIR.exists():
        label = getattr(args, "label", None) or "run"
        dest = RUNS / "archive" / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{label}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        for f in ("oncall.kubeconfig",):
            (STATE_DIR / f).unlink(missing_ok=True)
        STATE_DIR.rename(dest)
        log(f"run archived to {dest.relative_to(REPO)}")
    KUBECONFIG.unlink(missing_ok=True)
    if getattr(args, "images", False):
        for img in ("billing:1.4.0", "billing:1.5.0", OPS_IMAGE, *EXTERNAL_IMAGES):
            sh(["docker", "rmi", img], check=False)
    return 0


def step_shell(args: argparse.Namespace) -> int:
    os.execvp("docker", ["docker", "exec", "-it", OPS, "bash", "-l"])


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


# ---------------------------------------------------------------- validation


HOST_SUSPEND_TOLERANCE_S = 10.0


def _run_step(fn: Callable[[argparse.Namespace], int], ns: argparse.Namespace) -> tuple[str, Any]:
    # On macOS the monotonic clock stops while the machine sleeps but the wall
    # clock does not. A gap means the host (and the Docker VM) was suspended
    # mid-step, so timings and results from this step cannot be trusted.
    wall0, mono0 = time.time(), time.monotonic()
    try:
        status, detail = "ok", fn(ns)
    except InfraError as e:
        status, detail = "infra_error", str(e)
    except ReproFailure as e:
        status, detail = "repro_failure", str(e)
    gap = (time.time() - wall0) - (time.monotonic() - mono0)
    if gap > HOST_SUSPEND_TOLERANCE_S:
        return "infra_error", (f"host suspended for ~{gap:.0f}s during step "
                               f"(was: {status}: {detail})")
    return status, detail


def step_validate_repro(args: argparse.Namespace) -> int:
    out = RUNS / "validation" / f"repro-{args.profile}-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    reproduced = 0
    for i in range(1, args.runs + 1):
        rec: dict[str, Any] = {"run": i, "profile": args.profile, "started": time.time()}
        for name, fn, ns in (
            ("setup", step_setup, argparse.Namespace(profile=args.profile)),
            ("check-healthy", step_check_healthy, args),
            ("trigger", step_trigger, argparse.Namespace(now=False)),
            ("check-symptoms", step_check_symptoms, args),
        ):
            status, detail = _run_step(fn, ns)
            rec[name] = status if status == "ok" else {"status": status, "detail": detail}
            if status != "ok":
                break
        for f in ("healthy", "symptoms"):
            p = STATE_DIR / f"{f}.json"
            if p.exists():
                rec[f] = json.loads(p.read_text())
        rec["outcome"] = ("reproduced" if rec.get("check-symptoms") == "ok" else
                          next((v["status"] for v in rec.values()
                                if isinstance(v, dict) and "status" in v), "unknown"))
        reproduced += rec["outcome"] == "reproduced"
        _run_step(step_teardown, argparse.Namespace(images=False, label=f"repro{i}"))
        rec["finished"] = time.time()
        with out.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        log(f"repro run {i}/{args.runs}: {rec['outcome']}  (reproduced so far {reproduced})")
    log(f"reproduced {reproduced}/{args.runs}; raw results in {out.relative_to(REPO)}")
    return 0 if reproduced == args.runs else 1


def step_validate_scenarios(args: argparse.Namespace) -> int:
    names = args.scenarios or list(CFG["scenarios"])
    out = RUNS / "validation" / f"scenarios-{args.profile}-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    ok_all = True
    for name in names:
        scen = CFG["scenarios"][name]
        rec: dict[str, Any] = {"scenario": name, "profile": args.profile, "expect": scen["expect"],
                               "started": time.time()}
        status = "ok"
        for step, fn, ns in (
            ("setup", step_setup, argparse.Namespace(profile=args.profile)),
            ("check-healthy", step_check_healthy, args),
            ("trigger", step_trigger, argparse.Namespace(now=False)),
            ("check-symptoms", step_check_symptoms, args),
            ("fix", step_fix, argparse.Namespace(scenario=name)),
            ("grade", step_grade, args),
        ):
            status, detail = _run_step(fn, ns)
            if status != "ok":
                rec[step] = {"status": status, "detail": detail}
                break
            rec[step] = detail
        res_path = STATE_DIR / "results.json"
        if status == "ok" and res_path.exists():
            res = json.loads(res_path.read_text())
            rec["results"] = res
            failed = {c["name"] for c in res["checks"] if not c["passed"]}
            if scen["expect"] == "pass":
                verdict = res["passed"]
            elif scen["expect"] == "fail":
                verdict = (not res["passed"]) and set(scen["fails_on"]) <= failed
            else:
                verdict = True  # "measure": recorded, not asserted
            rec["failed_checks"] = sorted(failed)
            rec["as_expected"] = verdict
        else:
            rec["as_expected"] = False
            rec["outcome"] = status
        ok_all &= rec["as_expected"]
        _run_step(step_teardown, argparse.Namespace(images=False, label=f"scenario-{name}"))
        rec["finished"] = time.time()
        with out.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        log(f"scenario {name}: expect={scen['expect']} failed={rec.get('failed_checks')} "
            f"as_expected={rec['as_expected']}")
    log(f"raw results in {out.relative_to(REPO)}")
    return 0 if ok_all else 1


# ---------------------------------------------------------------- cli


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="step", required=True)
    p = sub.add_parser("setup")
    p.add_argument("--profile", choices=list(CFG["profiles"]), default="standard")
    sub.add_parser("check-healthy")
    p = sub.add_parser("trigger")
    p.add_argument("--now", action="store_true", help="fire immediately, ignore the schedule")
    sub.add_parser("check-symptoms")
    p = sub.add_parser("fix")
    p.add_argument("scenario", choices=list(CFG["scenarios"]))
    sub.add_parser("grade")
    p = sub.add_parser("teardown")
    p.add_argument("--images", action="store_true", help="also remove images this project built")
    p.add_argument("--label", default="run")
    sub.add_parser("leak-check")
    sub.add_parser("shell")
    p = sub.add_parser("validate-repro")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--profile", choices=list(CFG["profiles"]), default="standard")
    p = sub.add_parser("validate-scenarios")
    p.add_argument("scenarios", nargs="*")
    p.add_argument("--profile", choices=list(CFG["profiles"]), default="standard")
    args = ap.parse_args()

    steps = {"setup": step_setup, "check-healthy": step_check_healthy, "trigger": step_trigger,
             "check-symptoms": step_check_symptoms, "fix": step_fix, "grade": step_grade,
             "teardown": step_teardown, "leak-check": step_leak_check, "shell": step_shell,
             "validate-repro": step_validate_repro,
             "validate-scenarios": step_validate_scenarios}
    try:
        return steps[args.step](args)
    except InfraError as e:
        log(f"INFRA ERROR: {e}")
        return 2
    except ReproFailure as e:
        log(f"FAULT DID NOT REPRODUCE: {e}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
