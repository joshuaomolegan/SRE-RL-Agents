"""Open-loop load generator for the billing API. Runs on the host, outside the cluster.

Requests are issued at a fixed rate regardless of how fast earlier ones finish
(open loop), so a stalled backend shows up as timeouts rather than as reduced
offered load. Every request is recorded as one JSON line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import signal
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from common import instance, openloop  # noqa: E402

DEFAULT_URL = f"http://127.0.0.1:{instance.port(30080)}"
CLIENT_TIMEOUT_S = 5.0
WRITE_FRACTION = 0.3


@dataclass
class Record:
    t: float  # unix start time
    route: str
    status: int  # HTTP status, or 0 for a transport error / client timeout
    latency_s: float
    error: str | None = None
    key: str | None = None  # payment idempotency key
    amount: int | None = None
    account_id: int | None = None
    payment_id: int | None = None


async def one_request(client: httpx.AsyncClient, rng: random.Random, n_accounts: int) -> Record:
    acct = rng.randrange(1, n_accounts + 1)
    start = time.time()
    t0 = time.perf_counter()
    if rng.random() < WRITE_FRACTION:
        key = f"lg-{uuid.uuid4().hex}"
        amount = rng.randrange(100, 50_000)
        rec = Record(start, "POST /payments", 0, 0.0, key=key, amount=amount, account_id=acct)
        req = client.post("/payments", json={"account_id": acct, "amount_cents": amount,
                                             "idempotency_key": key})
    else:
        rec = Record(start, "GET /accounts", 0, 0.0, account_id=acct)
        req = client.get(f"/accounts/{acct}")
    try:
        resp = await req
        rec.status = resp.status_code
        if resp.status_code == 201:
            rec.payment_id = resp.json()["id"]
    except httpx.TimeoutException:
        rec.error = "timeout"
    except httpx.HTTPError as exc:
        rec.error = type(exc).__name__
    rec.latency_s = time.perf_counter() - t0
    return rec


async def run(url: str, rate: float, duration: float | None, n_accounts: int,
              sink, stop: asyncio.Event, seed: int | None = None) -> None:
    rng = random.Random(seed)
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=url, timeout=CLIENT_TIMEOUT_S, limits=limits) as client:
        await openloop.run(lambda: one_request(client, rng, n_accounts), rate, duration, sink,
                           stop, drain_s=CLIENT_TIMEOUT_S + 1)


def probe(seconds: float, rate: float = 30.0, url: str = DEFAULT_URL,
          n_accounts: int = 20_000, out: Path | None = None) -> list[Record]:
    """Run a fresh, bounded burst of load and return the records."""
    records: list[Record] = []
    fh = out.open("a") if out else None

    def sink(r: Record) -> None:
        records.append(r)
        if fh:
            fh.write(json.dumps(asdict(r)) + "\n")

    try:
        asyncio.run(run(url, rate, seconds, n_accounts, sink, asyncio.Event()))
    finally:
        if fh:
            fh.close()
    return records


def load_records(path: Path) -> list[Record]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        if line.strip():
            out.append(Record(**json.loads(line)))
    return out


def summarize(records: list[Record]) -> dict[str, float | int]:
    return openloop.summarize(records)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--rate", type=float, default=30.0)
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--accounts", type=int, default=20_000)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    stop = asyncio.Event()
    fh = args.out.open("a", buffering=1)

    def sink(r: Record) -> None:
        fh.write(json.dumps(asdict(r)) + "\n")

    async def amain() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await run(args.url, args.rate, args.duration, args.accounts, sink, stop)

    asyncio.run(amain())
    fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
