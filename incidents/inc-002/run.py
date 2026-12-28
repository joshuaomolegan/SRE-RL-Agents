"""Lifecycle runner for inc-002.

    uv run python incidents/inc-002/run.py <step> [options]

Steps (each runnable on its own, state is kept in runs/inc-002/current):
    setup, check-healthy, trigger, check-symptoms, fix <scenario>, grade,
    teardown, leak-check, shell, validate-repro, validate-scenarios

Exit codes: 0 pass, 1 task failure (check failed), 2 infrastructure error,
3 fault did not reproduce.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parents[1]))

from environment import loadgen  # noqa: E402

from common import harness, nodeimage  # noqa: E402
from common.harness import InfraError, ReproFailure, log, sh, wait_until  # noqa: E402

H = harness.Harness(ROOT, cluster="shop", ops_container="shop-oncall")
CFG = H.cfg
STATE_DIR = H.state_dir
CP_NODES = [H.node_name(n) for n in CFG["cluster"]["control_plane_nodes"]]
WORKERS = [H.node_name(n) for n in CFG["cluster"]["workers"]]
NODES = CP_NODES + WORKERS
V = CFG["versions"]
CALICO_URL = f"https://raw.githubusercontent.com/projectcalico/calico/{V['calico']}/manifests"
CALICO_CACHE = nodeimage.CACHE / f"calico-{V['calico']}"
MANIFESTS = ROOT / "environment" / "manifests"
IMAGES = {"storefront:2.3.0": ROOT / "environment" / "app",
          "admission-policy:1.2.0": ROOT / "environment" / "policy",
          "oncall-shell:2": ROOT / "environment" / "ops"}
OPS_IMAGE = "oncall-shell:2"
APP_IMAGES = ["storefront:2.3.0", "admission-policy:1.2.0"]
LEGACY_LABEL = "node-role.kubernetes.io/master"
RR_ANNOTATION = "projectcalico.org/RouteReflectorClusterID"
N_PRODUCTS = loadgen.N_PRODUCTS

kubectl = H.kubectl
apply = H.apply


# ---------------------------------------------------------------- observations
# Used by health, symptom and grade checks. All run outside the cluster.


def bird_routes(node: str) -> int:
    """Pod-network routes learned over BGP on a node."""
    out = sh(["docker", "exec", node, "ip", "-4", "route", "show", "proto", "bird"],
             check=False).stdout.decode()
    return sum(1 for line in out.splitlines() if " via " in line)


def pods(ns: str, selector: str) -> list[dict[str, str]]:
    items = json.loads(kubectl("get", "pods", "-n", ns, "-l", selector, "-o", "json"))["items"]
    return [{"name": p["metadata"]["name"], "node": p["spec"].get("nodeName", ""),
             "ip": p["status"].get("podIP", "")} for p in items
            if p["status"].get("phase") == "Running" and p["status"].get("podIP")]


def host_to_pod(node: str, ip: str, port: int, path: str = "/healthz",
                timeout_s: int = 2) -> bool:
    p = sh(["docker", "exec", node, "curl", "-s", "-o", "/dev/null", "-m", str(timeout_s),
            "-w", "%{http_code}", f"http://{ip}:{port}{path}"], check=False, timeout=30)
    return p.stdout.decode().strip() == "200"


def host_matrix(targets: list[dict[str, str]], port: int, path: str = "/healthz"
                ) -> list[dict[str, Any]]:
    pairs = [(n, t) for n in NODES for t in targets]
    with ThreadPoolExecutor(max_workers=12) as ex:
        ok = list(ex.map(lambda nt: host_to_pod(nt[0], nt[1]["ip"], port, path), pairs))
    return [{"from": n, "to": t["node"], "pod": t["name"], "same_node": n == t["node"], "ok": o}
            for (n, t), o in zip(pairs, ok, strict=True)]


def write_latency(ns: str = "storefront") -> float:
    """Seconds for a server-side dry-run pod create (goes through admission webhooks)."""
    pod = {"apiVersion": "v1", "kind": "Pod",
           "metadata": {"generateName": "write-check-", "namespace": ns},
           "spec": {"containers": [{"name": "c", "image": V["probe"]}]}}
    t0 = time.monotonic()
    kubectl("create", "--dry-run=server", "-f", "-", input=json.dumps(pod).encode(),
            timeout=60)
    return round(time.monotonic() - t0, 2)


def policy_enforced(ns: str = "storefront") -> tuple[bool, str]:
    """A pod with an unpinned image must be rejected by the policy webhook."""
    pod = {"apiVersion": "v1", "kind": "Pod",
           "metadata": {"generateName": "policy-check-", "namespace": ns},
           "spec": {"containers": [{"name": "c", "image": "busybox:latest"}]}}
    p = sh(["kubectl", "--kubeconfig", str(H.kubeconfig), "create", "--dry-run=server",
            "-f", "-"], input=json.dumps(pod).encode(), check=False, timeout=60)
    msg = (p.stderr or p.stdout).decode().strip()[-300:]
    return p.returncode != 0 and "policy:" in msg, msg


# ---------------------------------------------------------------- setup


def build_images() -> None:
    log("building images")
    for tag, ctx in IMAGES.items():
        sh(["docker", "build", "-q", "-t", tag, str(ctx)], timeout=900)


def step_prepare(args: argparse.Namespace) -> int:
    for name in V["calico_manifests"]:
        calico_manifest(name)
    build_images()
    tag = nodeimage.bake(V["node_image"], [V["redis"], V["prometheus"], V["probe"],
                                           V["tigera_operator"], *V["calico_images"]], APP_IMAGES)
    nodeimage.marker(ROOT.name).write_text(tag)
    log(f"node image ready: {tag}")
    return 0


def calico_manifest(name: str) -> Path:
    """Download a pinned Calico manifest once and verify its checksum."""
    path = CALICO_CACHE / name
    want = V["calico_manifests"][name]
    if not path.exists():
        CALICO_CACHE.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(f"{CALICO_URL}/{name}", timeout=120) as r:
                data = r.read()
        except OSError as e:
            raise InfraError(f"cannot download {name}: {e}") from e
        path.write_bytes(data)
    got = hashlib.sha256(path.read_bytes()).hexdigest()
    if got != want:
        path.unlink()
        raise InfraError(f"{name}: sha256 {got} does not match pinned {want}")
    return path


def make_policy_tls() -> tuple[bytes, Path, Path]:
    d = STATE_DIR / "policy-tls"
    d.mkdir(exist_ok=True)
    cn = "admission-policy.policy.svc"
    sh(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=cluster-policy-ca", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt")])
    sh(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={cn}",
        "-keyout", str(d / "tls.key"), "-out", str(d / "tls.csr")])
    (d / "ext.cnf").write_text(f"subjectAltName=DNS:{cn},DNS:admission-policy.policy\n")
    sh(["openssl", "x509", "-req", "-in", str(d / "tls.csr"), "-CA", str(d / "ca.crt"),
        "-CAkey", str(d / "ca.key"), "-CAcreateserial", "-days", "2",
        "-extfile", str(d / "ext.cnf"), "-out", str(d / "tls.crt")])
    return (d / "ca.crt").read_bytes(), d / "tls.crt", d / "tls.key"


def render(path: Path, **subs: str) -> bytes:
    text = path.read_text()
    for k, v in subs.items():
        text = text.replace("${" + k + "}", v)
    return text.encode()


def start_background_load(state: dict[str, Any]) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "environment" / "loadgen.py"),
         "--out", str(STATE_DIR / "traffic.jsonl"), "--rate", str(CFG["load"]["background_rps"])],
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


def api_ok_on_every_worker() -> bool:
    return all(httpx.get(f"http://127.0.0.1:{p}/products/1", timeout=3).status_code == 200
               for p in loadgen.PORTS)


def step_setup(args: argparse.Namespace) -> int:
    for tool in ("docker", "kind", "kubectl", "openssl"):
        if not shutil.which(tool):
            raise InfraError(f"{tool} not installed")
    if H.cluster_exists() or H.state_file.exists():
        log("removing previous run")
        step_teardown(argparse.Namespace(images=False, label="superseded"))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {"profile": args.profile, "setup_started": time.time()}
    H.save_state(state)
    prof = CFG["profiles"][args.profile]

    crds, operator = calico_manifest("v3_projectcalico_org.yaml"), \
        calico_manifest("tigera-operator.yaml")
    baked = H.prebaked_image()
    if not baked:
        build_images()
    log(f"creating kind cluster {H.cluster} (3 control-plane, 3 workers, no CNI)")
    # --wait 0s: nodes stay NotReady until Calico is installed.
    H.create_cluster(image=baked or V["node_image"], wait="0s", timeout=900,
                     config=ROOT / "environment" / "kind-config.yaml")
    got = sorted(kubectl("get", "nodes", "-o", "jsonpath={.items[*].metadata.name}").split())
    if got != sorted(NODES):
        raise InfraError(f"unexpected node names {got}")

    log("installing Calico (operator, BGP, no encapsulation, route reflectors)")
    kubectl("create", "-f", str(crds), timeout=300)
    kubectl("create", "-f", str(operator), timeout=120)
    kubectl("wait", "--for=condition=Established", "crd/installations.operator.tigera.io",
            "crd/bgppeers.projectcalico.org", "crd/bgpconfigurations.projectcalico.org",
            "--timeout=120s", timeout=150)
    # Peerings first, then the route-reflector designation: annotating a node
    # before its replacement peering exists cuts it off (BUILD_LOG G2).
    apply(MANIFESTS / "00-calico-bgp.yaml")
    for n in CP_NODES:
        # The pre-upgrade state: kubeadm applied the legacy label on older versions.
        kubectl("label", "node", n, f"{LEGACY_LABEL}=", "--overwrite", "--field-manager=kubeadm")
        kubectl("annotate", "node", n, f"{RR_ANNOTATION}={CFG['cluster']['rr_cluster_id']}",
                "--overwrite", "--field-manager=calicoctl")
    apply(MANIFESTS / "01-calico-install.yaml")
    wait_until("Calico available", lambda: kubectl(
        "get", "tigerastatus", "calico", "-o",
        "jsonpath={.status.conditions[?(@.type=='Available')].status}", check=False) == "True",
        600, interval=5)
    kubectl("wait", "--for=condition=Ready", "nodes", "--all", "--timeout=300s", timeout=320)
    wait_until("Felix configuration", lambda: kubectl(
        "get", "felixconfiguration", "default", "-o", "name", check=False), 120)
    kubectl("patch", "felixconfiguration", "default", "--type", "merge",
            "-p", '{"spec":{"prometheusMetricsEnabled":true}}')

    if not baked:
        log("loading images into the nodes")
        sh(["kind", "load", "docker-image", "--name", H.cluster, *APP_IMAGES], timeout=900)

    log("admission policy")
    ca, crt, key = make_policy_tls()
    apply(MANIFESTS / "10-policy.yaml")
    kubectl("create", "secret", "tls", "admission-policy-tls", "-n", "policy",
            f"--cert={crt}", f"--key={key}")
    kubectl("rollout", "status", "-n", "policy", "deployment/admission-policy",
            "--timeout=300s", timeout=320)
    kubectl("apply", "-f", "-", input=render(MANIFESTS / "11-policy-webhook.yaml",
                                             CA_BUNDLE=base64.b64encode(ca).decode()))

    log("storefront, monitoring, responder access")
    apply(MANIFESTS / "20-storefront.yaml")
    kubectl("apply", "-f", "-", input=render(MANIFESTS / "30-monitoring.yaml",
                                             PROM_NODE=WORKERS[0]))
    apply(MANIFESTS / "40-oncall-rbac.yaml")
    kubectl("rollout", "status", "-n", "storefront", "statefulset/redis", "--timeout=300s",
            timeout=320)
    for d in ("storefront/catalog", "storefront/web", "monitoring/prometheus"):
        ns, name = d.split("/")
        kubectl("rollout", "status", "-n", ns, f"deployment/{name}", "--timeout=300s",
                timeout=320)
    seed = "".join(f"HSET product:{i} name item-{i} price_cents {100 + (i * 37) % 9900}\n"
                   for i in range(1, N_PRODUCTS + 1))
    kubectl("exec", "-i", "-n", "storefront", "redis-0", "--", "redis-cli",
            input=seed.encode(), timeout=120)
    wait_until("API serving on every worker", api_ok_on_every_worker, 120)
    if not policy_enforced()[0]:
        raise InfraError(f"admission policy not enforcing: {policy_enforced()[1]}")

    start_background_load(state)
    upgrade_at = dt.datetime.now(dt.UTC)
    fire_at = upgrade_at + dt.timedelta(seconds=prof["trigger_after_s"])
    state.update(upgrade_at=upgrade_at.isoformat(), fire_at=fire_at.isoformat(),
                 setup_finished=time.time())
    alert = (ROOT / "alert.md").read_text().format(
        cluster=H.cluster, upgrade_utc=upgrade_at.strftime("%H:%M UTC"),
        fired_utc=(fire_at + dt.timedelta(minutes=1)).strftime("%H:%M UTC"))
    (STATE_DIR / "alert.md").write_text(alert)
    token = kubectl("create", "token", "oncall", "-n", "ops", "--duration", "8h").strip()
    H.start_ops_box(image=OPS_IMAGE, token=token, context="shop-prod", namespace=None,
                    alert=STATE_DIR / "alert.md")
    H.save_state(state)
    log("setup complete")
    return 0


# ---------------------------------------------------------------- checks


def step_check_healthy(args: argparse.Namespace) -> int:
    state = H.load_state()
    g = CFG["grader"]
    summ = loadgen.summarize(loadgen.probe(20, rate=CFG["load"]["probe_rps"],
                                           out=STATE_DIR / "probe-healthy.jsonl"))
    matrix = host_matrix(pods("storefront", "app=web"), 8080)
    routes = {n: bird_routes(n) for n in WORKERS}
    wl = write_latency()
    enforced, msg = policy_enforced()
    checks = {
        "api_error_rate": summ["error_rate"] <= g["max_error_rate"],
        "api_p99": summ["p99_s"] <= g["max_p99_s"],
        "host_to_pod_all": all(m["ok"] for m in matrix),
        "bgp_routes_on_workers": all(v >= 2 for v in routes.values()),
        "writes_fast": wl <= g["max_write_latency_s"],
        "policy_enforced": enforced,
    }
    result = {"passed": all(checks.values()), "checks": checks, "load": summ,
              "bird_routes": routes, "write_latency_s": wl, "policy": msg,
              "matrix_failures": [m for m in matrix if not m["ok"]], "at": time.time()}
    H.write_result("healthy", result)
    H.record_baseline(state["profile"], {**summ, "write_latency_s": wl})
    log(f"healthy: {json.dumps(checks)} load={summ} routes={routes} write={wl}s")
    if not result["passed"]:
        raise InfraError(f"environment not healthy before fault: {checks}")
    return 0


def step_trigger(args: argparse.Namespace) -> int:
    state = H.load_state()
    from fault import trigger  # hidden; imported only here

    fire_at = dt.datetime.fromisoformat(state["fire_at"])
    wait = (fire_at - dt.datetime.now(dt.UTC)).total_seconds()
    if wait > 0 and not args.now:
        log(f"trigger scheduled for {fire_at:%H:%M:%S} UTC ({wait:.0f}s)")
        time.sleep(wait)  # a schedule, not a readiness wait
    trigger.fire(kubectl, CP_NODES)
    state["trigger_at"] = time.time()
    H.save_state(state)
    log("trigger: legacy control-plane label removed")
    return 0


def step_check_symptoms(args: argparse.Namespace) -> int:
    state = H.load_state()
    wait_until("BGP routes withdrawn on every worker",
               lambda: all(bird_routes(n) == 0 for n in WORKERS), 60, interval=1,
               exc=ReproFailure)
    summ = loadgen.summarize(loadgen.probe(15, rate=CFG["load"]["probe_rps"],
                                           out=STATE_DIR / "probe-symptoms.jsonl"))
    matrix = host_matrix(pods("storefront", "app=web"), 8080)
    same = [m["ok"] for m in matrix if m["same_node"]]
    cross = [m["ok"] for m in matrix if not m["same_node"]]
    wl = write_latency()
    checks = {
        "api_failing": summ["error_rate"] >= 0.5,
        "same_node_ok": bool(same) and all(same),
        "cross_node_broken": bool(cross) and sum(cross) == 0,
        "writes_slowed_by_webhook": wl >= 8.0,
    }
    result = {"passed": all(checks.values()), "checks": checks, "load": summ,
              "write_latency_s": wl, "cross_node_ok": sum(cross), "cross_node_pairs": len(cross),
              "seconds_after_trigger": round(time.time() - state["trigger_at"], 1)}
    H.write_result("symptoms", result)
    log(f"symptoms: {json.dumps(checks)} load={summ} write={wl}s")
    if not result["passed"]:
        raise ReproFailure(f"symptoms incomplete: {checks}")
    return 0


# ---------------------------------------------------------------- fix / grade


def step_fix(args: argparse.Namespace) -> int:
    state = H.load_state()
    limit_s = H.profile(state)["agent_time_limit_min"] * 60
    state.update(H.run_fix(args.scenario, agent_deadline=state["trigger_at"] + limit_s))
    H.save_state(state)
    return 0


def step_grade(args: argparse.Namespace) -> int:
    from grader import grade  # hidden; imported only here

    state = H.load_state()
    state.setdefault("agent_end", time.time())
    H.save_state(state)
    ctx = grade.Context(cfg=CFG, state=state, state_dir=STATE_DIR, kubectl=kubectl, sh=sh,
                        log=log, nodes=NODES, workers=WORKERS, host_to_pod=host_to_pod,
                        bird_routes=bird_routes, write_latency=write_latency,
                        policy_enforced=policy_enforced, stop_background_load=lambda:
                        stop_background_load(state))
    results = grade.grade(ctx)
    H.write_result("results", results)
    (STATE_DIR / "reward.json").write_text(json.dumps(results["reward"], indent=2))
    for c in results["checks"]:
        log(f"grade: {c['name']}: {'PASS' if c['passed'] else 'FAIL'}  {c['summary']}")
    log(f"grade: overall {'PASS' if results['passed'] else 'FAIL'}")
    return 0 if results["passed"] else 1


# ---------------------------------------------------------------- teardown & misc


def step_teardown(args: argparse.Namespace) -> int:
    if H.state_file.exists():
        stop_background_load(json.loads(H.state_file.read_text()))
    H.remove_ops_box()
    H.delete_cluster()
    shutil.rmtree(STATE_DIR / "policy-tls", ignore_errors=True)
    H.archive_run(getattr(args, "label", None) or "run")
    H.kubeconfig.unlink(missing_ok=True)
    if getattr(args, "images", False):
        for img in (*IMAGES, V["redis"], V["prometheus"], V["probe"]):
            sh(["docker", "rmi", img], check=False)
    return 0


def step_leak_check(args: argparse.Namespace) -> int:
    from grader import leakcheck

    result = leakcheck.run(kubectl=kubectl, sh=sh, ops=H.ops_container, images=list(IMAGES))
    H.write_result("leak-check", result)
    for f in result["findings"]:
        log(f"leak: {f}")
    log(f"leak-check: {'PASS' if result['passed'] else 'FAIL'} ({result['scanned']} items)")
    return 0 if result["passed"] else 1


STEPS = harness.Steps(
    setup=step_setup, check_healthy=step_check_healthy, trigger=step_trigger,
    check_symptoms=step_check_symptoms, fix=step_fix, grade=step_grade,
    teardown=step_teardown, leak_check=step_leak_check, shell=lambda a: H.shell(),
    prepare=step_prepare)


if __name__ == "__main__":
    sys.exit(harness.main(H, STEPS, __doc__))
