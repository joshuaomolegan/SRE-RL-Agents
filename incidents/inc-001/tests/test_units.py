"""Unit tests for host-side pieces that the grader depends on."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from environment import loadgen, seed  # noqa: E402

SMALL = seed.SeedSize(accounts=50, period_payments=400, prior_payments=100)


def test_seed_is_deterministic():
    assert list(seed.payments(SMALL)) == list(seed.payments(SMALL))
    assert list(seed.accounts(SMALL)) == list(seed.accounts(SMALL))


def test_expected_statements_cover_only_the_period():
    exp = seed.expected_statements(SMALL)
    assert set(exp) == {a[0] for a in seed.accounts(SMALL)}
    period = [p for p in seed.payments(SMALL) if p[4].startswith(seed.PERIOD)]
    assert sum(t for t, _ in exp.values()) == sum(p[2] for p in period)
    assert sum(n for _, n in exp.values()) == len(period) == SMALL.period_payments


def test_seed_keys_are_unique_and_prefixed():
    keys = [p[3] for p in seed.payments(SMALL)]
    assert len(keys) == len(set(keys))
    assert all(k.startswith("seed-") for k in keys)


def test_summarize_counts_errors_and_percentiles():
    recs = [loadgen.Record(0, "GET /accounts", 200, 0.01) for _ in range(98)]
    recs += [loadgen.Record(0, "GET /accounts", 503, 3.0),
             loadgen.Record(0, "GET /accounts", 0, 5.0, error="timeout")]
    s = loadgen.summarize(recs)
    assert s["requests"] == 100
    assert s["error_rate"] == 0.02
    assert s["timeouts"] == 1 and s["http_5xx"] == 1
    assert s["p50_s"] == 0.01 and s["p99_s"] == 5.0


def test_summarize_empty_is_a_failure():
    assert loadgen.summarize([])["error_rate"] == 1.0
