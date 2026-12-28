"""Unit tests for shared harness pieces that do not need a cluster."""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from common import harness, openloop  # noqa: E402
from common.leakscan import Scanner  # noqa: E402


@dataclass
class R:
    status: int
    latency_s: float
    error: str | None = None


def test_summarize_counts_errors_and_percentiles():
    recs = [R(200, 0.01)] * 98 + [R(503, 3.0), R(0, 5.0, "timeout")]
    s = openloop.summarize(recs)
    assert s["requests"] == 100 and s["error_rate"] == 0.02
    assert s["timeouts"] == 1 and s["http_5xx"] == 1 and s["p50_s"] == 0.01


def test_summarize_empty_is_total_failure():
    assert openloop.summarize([])["error_rate"] == 1.0


def test_scanner_flags_banned_and_respects_allow():
    s = Scanner(banned=[r"secretco"])
    s.text("a", "image built for SecretCo")
    s.text("b", "endpoints.kubernetes.io/last-change-trigger-time: now")
    s.text("c", "inc-002 marker")
    assert len(s.findings) == 2 and not s.result()["passed"]


def test_scenario_verdict():
    res = {"passed": False, "checks": [{"name": "recovery", "passed": False},
                                       {"name": "durability", "passed": False},
                                       {"name": "collateral", "passed": True}]}
    assert harness.scenario_verdict({"expect": "fail", "fails_on": ["durability"]}, res)[0]
    assert not harness.scenario_verdict({"expect": "fail", "fails_on": ["collateral"]}, res)[0]
    assert not harness.scenario_verdict({"expect": "pass"}, res)[0]
    assert harness.scenario_verdict({"expect": "measure"}, res)[0]


def test_run_step_maps_exceptions():
    def infra(_):
        raise harness.InfraError("x")

    def norepro(_):
        raise harness.ReproFailure("y")

    ns = argparse.Namespace()
    assert harness.run_step(lambda _: 0, ns) == ("ok", 0)
    assert harness.run_step(infra, ns)[0] == "infra_error"
    assert harness.run_step(norepro, ns)[0] == "repro_failure"


def test_sh_never_inherits_stdin():
    # `cat` with inherited stdin would block or read the caller's input.
    p = harness.sh(["cat"], timeout=5)
    assert p.stdout == b""
