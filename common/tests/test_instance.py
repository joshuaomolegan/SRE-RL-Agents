"""Instances must not share anything that is unique on a machine."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common import harness, instance, nodeimage  # noqa: E402

INC = Path(__file__).resolve().parents[2] / "incidents" / "inc-002"


def test_default_instance_keeps_original_names(monkeypatch):
    monkeypatch.delenv("SRE_INSTANCE", raising=False)
    h = harness.Harness(INC, cluster="shop", ops_container="shop-oncall")
    assert (h.cluster, h.ops_container, h.network) == ("shop", "shop-oncall", "kind")
    assert h.runs == harness.REPO / "runs" / "inc-002"
    assert h.node_name("shop-worker2") == "shop-worker2"
    assert instance.port(30080) == 30080


def test_numbered_instance_gets_its_own(monkeypatch):
    monkeypatch.setenv("SRE_INSTANCE", "3")
    h = harness.Harness(INC, cluster="shop", ops_container="shop-oncall")
    assert (h.cluster, h.ops_container, h.network) == ("shop-3", "shop-3-oncall", "lab-3")
    assert h.node_name("shop-control-plane2") == "shop-3-control-plane2"
    assert "instances/3" in str(h.runs)


def test_ports_never_collide_or_reach_the_ephemeral_range(monkeypatch):
    seen = set()
    for i in range(instance.MAX + 1):
        monkeypatch.setenv("SRE_INSTANCE", str(i))
        for base in (30080, 30081, 30082, 30083, 30090):
            p = instance.port(base)
            assert p < 32768 and p not in seen
            seen.add(p)


@pytest.mark.parametrize("bad", ["-1", "21", "x"])
def test_bad_instance_is_rejected(monkeypatch, bad):
    monkeypatch.setenv("SRE_INSTANCE", bad)
    with pytest.raises(ValueError):
        instance.index()


@pytest.mark.parametrize("ref,full", [
    ("billing:1.4.0", "docker.io/library/billing:1.4.0"),
    ("prom/prometheus:v3", "docker.io/prom/prometheus:v3"),
    ("quay.io/calico/node:v3", "quay.io/calico/node:v3"),
])
def test_canonical_image_names(ref, full):
    assert nodeimage.canonical(ref) == full
