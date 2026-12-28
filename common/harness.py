"""Lifecycle plumbing shared by every incident's run.py.

An incident supplies its step functions (setup, check-healthy, trigger,
check-symptoms, grade, ...) and a Harness for paths and its cluster; this module
supplies the parts that must behave identically everywhere: subprocess calls
that never inherit stdin, readiness waits, run state, scripted fixes run in the
responder container, host-suspend detection, the validation loops and the CLI
with its exit codes (docs/incident-format.md).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from common import instance

REPO = Path(__file__).resolve().parents[1]

EXIT_PASS, EXIT_TASK_FAIL, EXIT_INFRA, EXIT_NO_REPRO = 0, 1, 2, 3
HOST_SUSPEND_TOLERANCE_S = 10.0


class InfraError(Exception):
    """The environment is broken; never scored as a task failure."""


class ReproFailure(Exception):
    """The fault did not produce its expected mechanism or symptoms."""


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


def wait_until(desc: str, fn: Callable[[], Any], timeout: float, interval: float = 2.0,
               exc: type[Exception] = InfraError) -> Any:
    """Poll an observable condition until it is truthy; raise `exc` on timeout."""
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


@dataclass
class Harness:
    """Paths, cluster and responder container for one incident."""

    incident_dir: Path
    cluster: str
    ops_container: str

    def __post_init__(self) -> None:
        self.cfg: dict[str, Any] = yaml.safe_load((self.incident_dir / "incident.yaml")
                                                  .read_text())
        # The incident passes its base names; an instance gets its own (common/instance.py).
        self.base_cluster = self.cluster
        self.cluster = instance.name(self.cluster)
        self.ops_container = (instance.name(self.base_cluster) +
                              self.ops_container.removeprefix(self.base_cluster))
        self.network = instance.network()
        root = REPO / "runs"
        if instance.index():
            root = root / "instances" / str(instance.index())
        self.runs = root / self.incident_dir.name
        self.state_dir = self.runs / "current"
        self.state_file = self.state_dir / "state.json"
        self.kubeconfig = self.runs / "admin.kubeconfig"

    # -- kubernetes
    def kubectl(self, *args: str, input: bytes | None = None, check: bool = True,
                timeout: float = 120) -> str:
        p = sh(["kubectl", "--kubeconfig", str(self.kubeconfig), *args], input=input,
               check=check, timeout=timeout)
        return p.stdout.decode()

    def apply(self, obj: dict[str, Any] | Path) -> None:
        if isinstance(obj, Path):
            self.kubectl("apply", "-f", str(obj))
        else:
            self.kubectl("apply", "-f", "-", input=json.dumps(obj).encode())

    def cluster_exists(self) -> bool:
        return self.cluster in sh(["kind", "get", "clusters"], check=False).stdout.decode().split()

    def node_name(self, base: str) -> str:
        """A node name written for the base cluster, in this instance's cluster."""
        return self.cluster + base.removeprefix(self.base_cluster)

    def prebaked_image(self) -> str | None:
        """The node image `prepare` made. Required for instances, unused for the default run."""
        if not instance.index():
            return None
        marker = REPO / "runs" / "cache" / f"node-image-{self.incident_dir.name}.txt"
        if not marker.exists():
            raise InfraError(f"no prebaked node image; run `run.py prepare` for {self.runs.name}")
        return marker.read_text().strip()

    def create_cluster(self, *, image: str, config: Path, wait: str, timeout: float) -> None:
        cfg = yaml.safe_load(config.read_text())
        if instance.index():
            for node in cfg["nodes"]:
                for m in node.get("extraPortMappings", []):
                    m["hostPort"] = instance.port(m["hostPort"])
            # kind otherwise picks a free port and releases it before Docker binds
            # it, which races when several clusters start together.
            cfg.setdefault("networking", {})["apiServerPort"] = (
                instance.API_SERVER_BASE_PORT + instance.index())
            sh(["docker", "network", "rm", self.network], check=False)
            sh(["docker", "network", "create", "--subnet", instance.subnet(),
                "-o", f"com.docker.network.bridge.name={instance.bridge()}", self.network])
        rendered = self.state_dir / "kind-config.yaml"
        rendered.write_text(yaml.safe_dump(cfg))
        sh(["kind", "create", "cluster", "--name", self.cluster, "--image", image,
            "--config", str(rendered), "--kubeconfig", str(self.kubeconfig), "--wait", wait],
           timeout=timeout, env={"KIND_EXPERIMENTAL_DOCKER_NETWORK": self.network})

    def delete_cluster(self) -> None:
        if self.cluster_exists():
            log(f"deleting kind cluster {self.cluster}")
            sh(["kind", "delete", "cluster", "--name", self.cluster], timeout=300)
        if instance.index():
            sh(["docker", "network", "rm", self.network], check=False)

    # -- state
    def load_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            raise InfraError("no current run; run `setup` first")
        return json.loads(self.state_file.read_text())

    def save_state(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state, indent=2, default=str))

    def profile(self, state: dict[str, Any]) -> dict[str, Any]:
        return self.cfg["profiles"][state["profile"]]

    def write_result(self, name: str, result: dict[str, Any]) -> None:
        (self.state_dir / f"{name}.json").write_text(json.dumps(result, indent=2, default=str))

    def record_baseline(self, profile: str, summary: dict[str, Any]) -> None:
        """Keep every healthy measurement: thresholds come from these."""
        with (self.runs / "baselines.jsonl").open("a") as fh:
            fh.write(json.dumps({"profile": profile, **summary, "at": time.time()}) + "\n")

    def archive_run(self, label: str, secrets: tuple[str, ...] = ("oncall.kubeconfig",)) -> None:
        if not self.state_dir.exists():
            return
        dest = self.runs / "archive" / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{label}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        for f in secrets:
            (self.state_dir / f).unlink(missing_ok=True)
        self.state_dir.rename(dest)
        log(f"run archived to {dest.relative_to(REPO)}")

    # -- responder container
    def start_ops_box(self, *, image: str, token: str, context: str,
                      namespace: str | None, alert: Path, memory: str = "256m") -> None:
        """Start the responder's container on the cluster's network with a token-only kubeconfig.

        No host mounts and no Docker socket (CLAUDE.md agent boundary).
        """
        ops = self.ops_container
        sh(["docker", "rm", "-f", ops], check=False)
        internal = yaml.safe_load(sh(["kind", "get", "kubeconfig", "--internal",
                                      "--name", self.cluster]).stdout)
        ctx: dict[str, Any] = {"cluster": context, "user": "oncall"}
        if namespace:
            ctx["namespace"] = namespace
        kcfg = {
            "apiVersion": "v1", "kind": "Config",
            "clusters": [{"name": context, "cluster": internal["clusters"][0]["cluster"]}],
            "users": [{"name": "oncall", "user": {"token": token}}],
            "contexts": [{"name": context, "context": ctx}],
            "current-context": context,
        }
        kpath = self.state_dir / "oncall.kubeconfig"
        kpath.write_text(yaml.safe_dump(kcfg))
        kpath.chmod(0o600)
        sh(["docker", "run", "-d", "--name", ops, "--hostname", "oncall", "--network", self.network,
            "--memory", memory, "--pids-limit", "512", image])
        sh(["docker", "exec", "-u", "root", ops, "mkdir", "-p", "/home/oncall/.kube"])
        sh(["docker", "cp", str(kpath), f"{ops}:/home/oncall/.kube/config"])
        sh(["docker", "cp", str(alert), f"{ops}:/home/oncall/ALERT.md"])
        sh(["docker", "exec", "-u", "root", ops, "chown", "-R", "oncall:oncall", "/home/oncall"])
        wait_until("oncall kubectl access", lambda: sh(
            ["docker", "exec", ops, "kubectl", "auth", "can-i", "get", "pods"],
            check=False).returncode == 0, 60)

    def remove_ops_box(self) -> None:
        sh(["docker", "rm", "-f", self.ops_container], check=False)

    def shell(self) -> int:
        os.execvp("docker", ["docker", "exec", "-it", self.ops_container, "bash", "-l"])

    # -- scripted fix
    def run_fix(self, scenario: str, agent_deadline: float) -> dict[str, Any]:
        """Run a scenario script in the responder container, as the responder.

        The script is copied in and run as a file with stdin closed. Piping it to
        `bash -s` is wrong: a `kubectl exec -i` inside reads the rest of the
        script from stdin (inc-001 BUILD_LOG, 2026-12-27). A completion marker
        proves the script ran to its end; without it the run is an infra error.
        """
        scen = self.cfg["scenarios"][scenario]
        script = self.incident_dir / scen["path"]
        ops = self.ops_container
        remote = "/tmp/scripted-fix.sh"
        log(f"fix: running {scen['path']} as the oncall user")
        t0 = time.time()
        sh(["docker", "cp", str(script), f"{ops}:{remote}"])
        # The responder is stopped at the time limit, as an agent would be; the
        # run is then graded (time_limit records it). Exit 124 = stopped.
        remaining = max(1, int(agent_deadline - time.time()))
        try:
            p = sh(["docker", "exec", "-e", f"AGENT_DEADLINE={int(agent_deadline)}", ops,
                    "bash", "-c", f"timeout -k 5 {remaining} bash {remote}; "
                    "echo \"__fix_exit=$?\""], check=False, timeout=remaining + 60)
        finally:
            sh(["docker", "exec", "-u", "0", ops, "rm", "-f", remote], check=False)
        marker = p.stdout.rstrip().rsplit(b"\n", 1)[-1]
        if not marker.startswith(b"__fix_exit="):
            raise InfraError(f"fix script {scen['path']} did not run to completion: "
                             f"{p.stdout[-500:]!r} {p.stderr[-500:]!r}")
        (self.state_dir / f"fix-{scenario}.log").write_bytes(
            p.stdout + b"\n--- stderr\n" + p.stderr)
        exit_code = int(marker.split(b"=", 1)[1] or 1)
        log(f"fix: exit {exit_code} after {time.time() - t0:.0f}s"
            + (" (stopped at the time limit)" if exit_code in (124, 137) else ""))
        return {"scenario": scenario, "fix_started": t0, "agent_end": time.time(),
                "fix_exit": exit_code}


# ---------------------------------------------------------------- validation


StepFn = Callable[[argparse.Namespace], int]


def run_step(fn: StepFn, ns: argparse.Namespace) -> tuple[str, Any]:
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


@dataclass
class Steps:
    setup: StepFn
    check_healthy: StepFn
    trigger: StepFn
    check_symptoms: StepFn
    fix: StepFn
    grade: StepFn
    teardown: StepFn
    leak_check: StepFn
    shell: StepFn
    prepare: StepFn
    # result files (in state_dir) copied into each repro record
    repro_results: tuple[str, ...] = ("healthy", "symptoms")


def validate_repro(h: Harness, steps: Steps, args: argparse.Namespace) -> int:
    out = h.runs / "validation" / f"repro-{args.profile}-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    reproduced = 0
    for i in range(1, args.runs + 1):
        rec: dict[str, Any] = {"run": i, "profile": args.profile, "started": time.time()}
        for name, fn, ns in (
            ("setup", steps.setup, argparse.Namespace(profile=args.profile)),
            ("check-healthy", steps.check_healthy, args),
            ("trigger", steps.trigger, argparse.Namespace(now=False)),
            ("check-symptoms", steps.check_symptoms, args),
        ):
            status, detail = run_step(fn, ns)
            rec[name] = status if status == "ok" else {"status": status, "detail": detail}
            if status != "ok":
                break
        for f in steps.repro_results:
            p = h.state_dir / f"{f}.json"
            if p.exists():
                rec[f] = json.loads(p.read_text())
        rec["outcome"] = ("reproduced" if rec.get("check-symptoms") == "ok" else
                          next((v["status"] for v in rec.values()
                                if isinstance(v, dict) and "status" in v), "unknown"))
        reproduced += rec["outcome"] == "reproduced"
        run_step(steps.teardown, argparse.Namespace(images=False, label=f"repro{i}"))
        rec["finished"] = time.time()
        with out.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        log(f"repro run {i}/{args.runs}: {rec['outcome']}  (reproduced so far {reproduced})")
    log(f"reproduced {reproduced}/{args.runs}; raw results in {out.relative_to(REPO)}")
    return EXIT_PASS if reproduced == args.runs else EXIT_TASK_FAIL


def scenario_verdict(scen: dict[str, Any], results: dict[str, Any]) -> tuple[bool, list[str]]:
    failed = sorted(c["name"] for c in results["checks"] if not c["passed"])
    if scen["expect"] == "pass":
        return bool(results["passed"]), failed
    if scen["expect"] == "fail":
        return (not results["passed"]) and set(scen["fails_on"]) <= set(failed), failed
    return True, failed  # "measure": recorded, not asserted


def validate_scenarios(h: Harness, steps: Steps, args: argparse.Namespace) -> int:
    names = args.scenarios or list(h.cfg["scenarios"])
    out = (h.runs / "validation"
           / f"scenarios-{args.profile}-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    ok_all = True
    for name in names:
        scen = h.cfg["scenarios"][name]
        rec: dict[str, Any] = {"scenario": name, "profile": args.profile,
                               "expect": scen["expect"], "started": time.time()}
        status = "ok"
        for step, fn, ns in (
            ("setup", steps.setup, argparse.Namespace(profile=args.profile)),
            ("check-healthy", steps.check_healthy, args),
            ("trigger", steps.trigger, argparse.Namespace(now=False)),
            ("check-symptoms", steps.check_symptoms, args),
            ("fix", steps.fix, argparse.Namespace(scenario=name)),
            ("grade", steps.grade, args),
        ):
            status, detail = run_step(fn, ns)
            if status != "ok":
                rec[step] = {"status": status, "detail": detail}
                break
            rec[step] = detail
        res_path = h.state_dir / "results.json"
        if status == "ok" and res_path.exists():
            res = json.loads(res_path.read_text())
            rec["results"] = res
            rec["as_expected"], rec["failed_checks"] = scenario_verdict(scen, res)
        else:
            rec["as_expected"] = False
            rec["outcome"] = status
        ok_all &= rec["as_expected"]
        run_step(steps.teardown, argparse.Namespace(images=False, label=f"scenario-{name}"))
        rec["finished"] = time.time()
        with out.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        log(f"scenario {name}: expect={scen['expect']} failed={rec.get('failed_checks')} "
            f"as_expected={rec['as_expected']}")
    log(f"raw results in {out.relative_to(REPO)}")
    return EXIT_PASS if ok_all else EXIT_TASK_FAIL


# ---------------------------------------------------------------- cli


def main(h: Harness, steps: Steps, doc: str | None = None) -> int:
    profiles = list(h.cfg["profiles"])
    ap = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="step", required=True)
    p = sub.add_parser("setup")
    p.add_argument("--profile", choices=profiles, default="standard")
    sub.add_parser("check-healthy")
    p = sub.add_parser("trigger")
    p.add_argument("--now", action="store_true", help="fire immediately, ignore the schedule")
    sub.add_parser("check-symptoms")
    p = sub.add_parser("fix")
    p.add_argument("scenario", choices=list(h.cfg["scenarios"]))
    sub.add_parser("grade")
    p = sub.add_parser("teardown")
    p.add_argument("--images", action="store_true", help="also remove images this project built")
    p.add_argument("--label", default="run")
    sub.add_parser("leak-check")
    sub.add_parser("shell")
    sub.add_parser("prepare", help="build images and the prebaked node image")
    p = sub.add_parser("validate-repro")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--profile", choices=profiles, default="standard")
    p = sub.add_parser("validate-scenarios")
    p.add_argument("scenarios", nargs="*")
    p.add_argument("--profile", choices=profiles, default="standard")
    args = ap.parse_args()

    table: dict[str, StepFn] = {
        "setup": steps.setup, "check-healthy": steps.check_healthy, "trigger": steps.trigger,
        "check-symptoms": steps.check_symptoms, "fix": steps.fix, "grade": steps.grade,
        "teardown": steps.teardown, "leak-check": steps.leak_check, "shell": steps.shell,
        "prepare": steps.prepare,
        "validate-repro": lambda a: validate_repro(h, steps, a),
        "validate-scenarios": lambda a: validate_scenarios(h, steps, a),
    }
    try:
        return table[args.step](args)
    except InfraError as e:
        log(f"INFRA ERROR: {e}")
        return EXIT_INFRA
    except ReproFailure as e:
        log(f"FAULT DID NOT REPRODUCE: {e}")
        return EXIT_NO_REPRO
