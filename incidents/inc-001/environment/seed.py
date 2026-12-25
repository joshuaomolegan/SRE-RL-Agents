"""Deterministic seed data, generated on the host.

The grader regenerates the same rows to compute expected statements and
integrity checksums independently of anything in the cluster.
"""

from __future__ import annotations

import datetime as dt
import io
import random
from collections.abc import Iterator
from dataclasses import dataclass

SEED = 20261101
PERIOD = "2026-11"
PERIOD_START = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
PREV_START = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)
PLANS = ("starter", "growth", "scale")


@dataclass(frozen=True)
class SeedSize:
    accounts: int = 20_000
    period_payments: int = 200_000
    prior_payments: int = 50_000


def accounts(size: SeedSize) -> Iterator[tuple[int, str, str, int]]:
    rng = random.Random(SEED)
    for i in range(1, size.accounts + 1):
        yield (i, f"user{i}@example.com", rng.choice(PLANS), rng.randrange(0, 500_000))


def payments(size: SeedSize) -> Iterator[tuple[int, int, int, str, str]]:
    """(id, account_id, amount_cents, idempotency_key, created_at ISO)."""
    rng = random.Random(SEED + 1)
    pid = 0
    for start, days, count in (
        (PREV_START, 31, size.prior_payments),
        (PERIOD_START, 30, size.period_payments),
    ):
        for _ in range(count):
            pid += 1
            acct = rng.randrange(1, size.accounts + 1)
            amount = rng.randrange(100, 250_000)
            ts = start + dt.timedelta(seconds=rng.randrange(0, days * 86_400))
            yield (pid, acct, amount, f"seed-{pid:08d}", ts.isoformat())


def csv_bytes(rows: Iterator[tuple]) -> bytes:
    buf = io.StringIO()
    for r in rows:
        buf.write(",".join(str(v) for v in r))
        buf.write("\n")
    return buf.getvalue().encode()


def expected_statements(size: SeedSize) -> dict[int, tuple[int, int]]:
    """account_id -> (total_cents, payment_count) for PERIOD, from seed rows only.

    Payments created by live traffic are timestamped now(), i.e. after PERIOD,
    so they never belong in this period's statements.
    """
    out = {a[0]: (0, 0) for a in accounts(size)}
    for _, acct, amount, _, ts in payments(size):
        if ts.startswith(PERIOD):
            total, n = out[acct]
            out[acct] = (total + amount, n + 1)
    return out


def seed_checksums(size: SeedSize) -> dict[str, int]:
    accts = list(accounts(size))
    pays = list(payments(size))
    return {
        "accounts": len(accts),
        "accounts_initial_balance_sum": sum(a[3] for a in accts),
        "seed_payments": len(pays),
        "seed_payments_amount_sum": sum(p[2] for p in pays),
    }
