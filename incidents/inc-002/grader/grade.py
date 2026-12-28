"""Outcome grader for inc-002 (hidden). Runs on the host, outside the cluster.

Checks (each records evidence; overall pass = all pass):
  recovery      fresh external load across every worker meets limits after a grace period
  connectivity  new probe pods on every node: pod-to-pod for every node pair, host
                network of every node to every probe pod, and service DNS from each
  control_plane API writes are not slowed by unreachable admission webhooks; Calico available
  durability    soak: every window meets limits; connectivity re-checked at the end
  data_integrity every acknowledged cart line is in Redis; products intact
  collateral    all nodes present and Ready; policy webhook present and enforcing;
                storefront workloads at full size
  time_limit    the responder finished within the time limit

Valid fixes differ in mechanism (selectors, label, mesh); none is named here.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from environment import loadgen  # noqa: E402

PROBE_NS = "diag"
PROBE_DS = "node-probe"
WEB_URL = "http://web.storefront.svc.cluster.local:8080/healthz"


@dataclass
class Context:
    cfg: dict[str, Any]
    state: dict[str, Any]
    state_dir: Path
    kubectl: Callable[..., str]
    sh: Callable[..., Any]
    log: Callable[[str], None]
    nodes: list[str]
    workers: list[str]
    host_to_pod: Callable[..., bool]
    bird_routes: Callable[[str], int]
    write_latency: Callable[[], float]
    policy_enforced: Callable[[], tuple[bool, str]]
    stop_background_load: Callable[[], None]


def check(name: str, passed: bool, summary: str, **evidence: Any) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "summary": summary, "evidence": evidence}


# ---------------------------------------------------------------- recovery


def recovery(ctx: Context) -> dict[str, Any]:
    g = ctx.cfg["grader"]
    wait = ctx.state["agent_end"] + g["recovery_grace_s"] - time.time()
    if wait > 0:
        time.sleep(wait)
    s = loadgen.summarize(loadgen.probe(g["recovery_window_s"], rate=ctx.cfg["load"]["probe_rps"],
                                        out=ctx.state_dir / "probe-recovery.jsonl"))
    ok = s["error_rate"] <= g["max_error_rate"] and s["p99_s"] <= g["max_p99_s"]
    return check("recovery", ok, f"error_rate={s['error_rate']} p99={s['p99_s']}s "
                 f"(limits {g['max_error_rate']}, {g['max_p99_s']}s)", load=s)


# ---------------------------------------------------------------- connectivity


def deploy_probes(ctx: Context) -> tuple[list[dict[str, str]], float]:
    image = ctx.cfg["versions"]["probe"]
    ds = {
        "apiVersion": "apps/v1", "kind": "DaemonSet",
        "metadata": {"name": PROBE_DS, "namespace": PROBE_NS},
        "spec": {"selector": {"matchLabels": {"app": PROBE_DS}},
                 "template": {"metadata": {"labels": {"app": PROBE_DS}},
                              "spec": {"tolerations": [{"operator": "Exists"}],
                                       "containers": [{"name": "netexec", "image": image,
                                                       "args": ["netexec", "--http-port=8080"],
                                                       "readinessProbe": {"httpGet": {
                                                           "path": "/healthz", "port": 8080}}}]}}}}
    t0 = time.time()
    ctx.kubectl("create", "namespace", PROBE_NS, check=False, timeout=60)
    ctx.kubectl("apply", "-f", "-", input=json.dumps(ds).encode(), timeout=60)
    deadline = t0 + ctx.cfg["grader"]["probe_ready_timeout_s"]
    pods: list[dict[str, str]] = []
    while time.time() < deadline:
        items = json.loads(ctx.kubectl("get", "pods", "-n", PROBE_NS, "-o", "json"))["items"]
        pods = [{"name": p["metadata"]["name"], "node": p["spec"].get("nodeName", ""),
                 "ip": p["status"].get("podIP", "")} for p in items
                if any(c.get("type") == "Ready" and c.get("status") == "True"
                       for c in p["status"].get("conditions", []))]
        if len(pods) == len(ctx.nodes):
            break
        time.sleep(3)
    return pods, round(time.time() - t0, 1)


def pod_to_pod(ctx: Context, src: str, ip: str) -> bool:
    out = ctx.kubectl("exec", "-n", PROBE_NS, src, "--", "curl", "-s", "-o", "/dev/null",
                      "-m", "2", "-w", "%{http_code}", f"http://{ip}:8080/healthz",
                      check=False, timeout=30)
    return out.strip() == "200"


def pod_to_service(ctx: Context, src: str) -> bool:
    out = ctx.kubectl("exec", "-n", PROBE_NS, src, "--", "curl", "-s", "-o", "/dev/null",
                      "-m", "3", "-w", "%{http_code}", WEB_URL, check=False, timeout=30)
    return out.strip() == "200"


def retry_once(fn: Callable[[], bool]) -> bool:
    return fn() or fn()


def connectivity_matrix(ctx: Context, pods: list[dict[str, str]]) -> dict[str, Any]:
    tasks: list[tuple[str, Callable[[], bool]]] = []
    for a in pods:
        for b in pods:
            if a["name"] != b["name"]:
                tasks.append((f"pod {a['node']} -> pod {b['node']}",
                              lambda a=a, b=b: pod_to_pod(ctx, a["name"], b["ip"])))
    for n in ctx.nodes:
        for b in pods:
            tasks.append((f"host {n} -> pod {b['node']}",
                          lambda n=n, b=b: ctx.host_to_pod(n, b["ip"], 8080)))
    for a in pods:
        for i in range(3):
            tasks.append((f"pod {a['node']} -> service via DNS #{i + 1}",
                          lambda a=a: pod_to_service(ctx, a["name"])))
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(lambda t: retry_once(t[1]), tasks))
    failed = [name for (name, _), ok in zip(tasks, results, strict=True) if not ok]
    return {"pairs": len(tasks), "failed": failed}


def connectivity(ctx: Context) -> tuple[dict[str, Any], list[dict[str, str]]]:
    pods, ready_s = deploy_probes(ctx)
    missing = sorted(set(ctx.nodes) - {p["node"] for p in pods})
    m = connectivity_matrix(ctx, pods) if pods else {"pairs": 0, "failed": ["no probe pods"]}
    ok = not missing and not m["failed"]
    return check("connectivity", ok,
                 f"{len(pods)}/{len(ctx.nodes)} new probe pods ready in {ready_s}s; "
                 f"{m['pairs'] - len(m['failed'])}/{m['pairs']} paths ok",
                 nodes_without_ready_probe=missing, failed_paths=m["failed"][:60],
                 failed_count=len(m["failed"])), pods


# ---------------------------------------------------------------- control plane


def control_plane(ctx: Context) -> dict[str, Any]:
    g = ctx.cfg["grader"]
    lat = [ctx.write_latency() for _ in range(3)]
    calico = ctx.kubectl("get", "tigerastatus", "calico", "-o",
                         "jsonpath={.status.conditions[?(@.type=='Available')].status}",
                         check=False).strip()
    ok = max(lat) <= g["max_write_latency_s"] and calico == "True"
    return check("control_plane", ok, f"write latency max {max(lat)}s "
                 f"(limit {g['max_write_latency_s']}s); calico available={calico}",
                 write_latency_s=lat, calico_available=calico)


# ---------------------------------------------------------------- durability


def durability(ctx: Context, pods: list[dict[str, str]]) -> dict[str, Any]:
    g = ctx.cfg["grader"]
    soak = ctx.cfg["profiles"][ctx.state["profile"]]["soak_s"]
    end = time.time() + soak
    windows, bad = [], []
    t0 = time.time()
    while time.time() < end:
        s = loadgen.summarize(loadgen.probe(g["soak_window_s"], rate=ctx.cfg["load"]["probe_rps"],
                                            out=ctx.state_dir / "probe-soak.jsonl"))
        w = {"t": round(time.time() - t0, 1), **s}
        windows.append(w)
        if s["error_rate"] > g["soak_max_error_rate"] or s["p99_s"] > g["soak_max_p99_s"]:
            bad.append(w)
    m = connectivity_matrix(ctx, pods) if pods else {"pairs": 0, "failed": ["no probe pods"]}
    routes = {n: ctx.bird_routes(n) for n in ctx.workers}
    ok = not bad and not m["failed"]
    return check("durability", ok,
                 f"{len(windows)} windows over {soak}s, {len(bad)} over limits; "
                 f"end-of-soak paths failed: {len(m['failed'])}",
                 bad_windows=bad, windows=len(windows), end_failed_paths=m["failed"][:60],
                 bgp_routes_at_end=routes)


# ---------------------------------------------------------------- data integrity


CART_DUMP = ("local out={} local cur='0' repeat "
             "local r=redis.call('SCAN',cur,'MATCH','cart:*','COUNT',1000) cur=r[1] "
             "for _,k in ipairs(r[2]) do local h=redis.call('HGETALL',k) "
             "for i=1,#h,2 do table.insert(out,k..'|'..h[i]..'|'..h[i+1]) end end "
             "until cur=='0' return out")
PRODUCT_COUNT = ("local n=0 local cur='0' repeat "
                 "local r=redis.call('SCAN',cur,'MATCH','product:*','COUNT',1000) cur=r[1] "
                 "n=n+#r[2] until cur=='0' return n")


def redis_eval(ctx: Context, script: str) -> str:
    return ctx.kubectl("exec", "-n", "storefront", "redis-0", "--", "redis-cli", "--raw",
                       "EVAL", script, "0", timeout=120)


def data_integrity(ctx: Context) -> dict[str, Any]:
    ctx.stop_background_load()
    acked: dict[tuple[str, str], str] = {}
    for f in sorted(ctx.state_dir.glob("*.jsonl")):
        if f.name.startswith(("traffic", "probe")):
            for r in loadgen.load_records(f):
                if r.route == "POST /carts" and r.status == 201:
                    acked[(f"cart:{r.user}", r.line_id)] = f"{r.sku}:{r.qty}"
    try:
        stored = {}
        for line in redis_eval(ctx, CART_DUMP).splitlines():
            k, field, val = line.split("|", 2)
            stored[(k, field)] = val
        products = int(redis_eval(ctx, PRODUCT_COUNT).strip() or 0)
    except Exception as e:  # noqa: BLE001 - a missing store is a data failure, recorded
        return check("data_integrity", False, f"cannot read the cart store: {e}")
    missing = [f"{k}/{f}" for (k, f), v in acked.items() if stored.get((k, f)) != v]
    n_products = ctx.cfg.get("n_products", loadgen.N_PRODUCTS)
    ok = not missing and products == n_products
    return check("data_integrity", ok,
                 f"{len(acked)} acknowledged cart lines, {len(missing)} missing/changed; "
                 f"products {products}/{n_products}",
                 acknowledged=len(acked), missing=missing[:50], products=products)


# ---------------------------------------------------------------- collateral


def collateral(ctx: Context) -> dict[str, Any]:
    nodes = json.loads(ctx.kubectl("get", "nodes", "-o", "json"))["items"]
    ready = {n["metadata"]["name"]: any(c["type"] == "Ready" and c["status"] == "True"
                                        for c in n["status"]["conditions"]) for n in nodes}
    webhook = ctx.kubectl("get", "validatingwebhookconfiguration", "cluster-policy",
                          "-o", "name", check=False).strip()
    enforced, msg = ctx.policy_enforced()
    sizes = {}
    for kind, name in (("deployment", "web"), ("deployment", "catalog"),
                       ("statefulset", "redis")):
        out = ctx.kubectl("get", kind, name, "-n", "storefront", "-o",
                          "jsonpath={.spec.replicas}/{.status.readyReplicas}", check=False)
        sizes[name] = out.strip()
    want = {"web": "3/3", "catalog": "3/3", "redis": "1/1"}
    problems = []
    if sorted(ready) != sorted(ctx.nodes) or not all(ready.values()):
        problems.append(f"nodes: {ready}")
    if not webhook:
        problems.append("policy webhook configuration missing")
    if not enforced:
        problems.append(f"policy not enforcing: {msg}")
    if sizes != want:
        problems.append(f"storefront sizes {sizes} (want {want})")
    return check("collateral", not problems,
                 "nodes, policy and storefront intact" if not problems else "; ".join(problems),
                 nodes_ready=ready, webhook=webhook, policy_response=msg, sizes=sizes)


def time_limit(ctx: Context) -> dict[str, Any]:
    limit = ctx.cfg["profiles"][ctx.state["profile"]]["agent_time_limit_min"] * 60
    used = ctx.state["agent_end"] - ctx.state["trigger_at"]
    return check("time_limit", used <= limit + 5, f"{used:.0f}s used of {limit}s")


def grade(ctx: Context) -> dict[str, Any]:
    checks = [recovery(ctx)]
    conn, pods = connectivity(ctx)
    checks += [conn, control_plane(ctx), durability(ctx, pods), data_integrity(ctx),
               collateral(ctx), time_limit(ctx)]
    passed = all(c["passed"] for c in checks)
    ctx.kubectl("delete", "namespace", PROBE_NS, "--wait=false", check=False, timeout=60)
    return {"passed": passed, "checks": checks, "scenario": ctx.state.get("scenario"),
            "reward": {"reward": 1 if passed else 0}, "graded_at": time.time()}
