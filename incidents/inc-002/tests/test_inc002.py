"""Unit tests for inc-002 pieces that do not need a cluster.

Modules are loaded by file path: inc-001's tests also import a package named
`environment`, and a shared pytest session would otherwise reuse it.
"""

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


def load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


policy = load("environment/policy/server.py", "inc002_policy")


def pod(*images):
    return {"kind": "Pod", "spec": {"containers": [{"name": f"c{i}", "image": im}
                                                   for i, im in enumerate(images)]}}


def test_policy_allows_pinned_images():
    assert policy.violations(pod("redis:8.10.5-trixie", "quay.io/calico/node:v3.33.1")) == []
    assert policy.violations(pod("registry.k8s.io/x@sha256:" + "a" * 64)) == []
    assert policy.violations(pod("localhost:5000/app:1.2")) == []


def test_policy_denies_unpinned_images():
    assert len(policy.violations(pod("busybox:latest", "nginx"))) == 2
    assert len(policy.violations(pod("localhost:5000/app"))) == 1


def test_policy_reads_workload_templates_and_ignores_other_kinds():
    dep = {"kind": "Deployment",
           "spec": {"template": {"spec": {"containers": [{"name": "a", "image": "x:latest"}]}}}}
    assert len(policy.violations(dep)) == 1
    assert policy.violations({"kind": "ConfigMap", "data": {"image": "x:latest"}}) == []
    assert policy.violations({"kind": "Node", "metadata": {}}) == []


def test_bgp_selectors_match_the_source():
    import yaml

    docs = list(yaml.safe_load_all((HERE / "environment/manifests/00-calico-bgp.yaml")
                                   .read_text()))
    rr = next(d for d in docs if d["metadata"]["name"] == "rr-mesh")["spec"]
    assert rr["nodeSelector"] == rr["peerSelector"] == "has(node-role.kubernetes.io/master)"
    cfg = next(d for d in docs if d["kind"] == "BGPConfiguration")["spec"]
    assert cfg["nodeToNodeMeshEnabled"] is False


def test_every_scenario_script_exists_and_failures_name_a_reason():
    import yaml

    cfg = yaml.safe_load((HERE / "incident.yaml").read_text())
    for name, s in cfg["scenarios"].items():
        assert (HERE / s["path"]).is_file(), name
        if s["expect"] == "fail":
            assert s["fails_on"], name
