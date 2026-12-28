"""Open-loop load generator for the storefront. Runs on the host, outside the cluster.

Requests rotate across every worker's NodePort (one host port per worker, see
kind-config.yaml), as an external load balancer would. 80 % read a product,
20 % add a cart line with a unique line id; acknowledged (201) lines are
recorded so the grader can check none were lost. One JSON line per request.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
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

PORTS = tuple(instance.port(p) for p in (30081, 30082, 30083))
HOST = "127.0.0.1"
CLIENT_TIMEOUT_S = 5.0
WRITE_FRACTION = 0.2
N_PRODUCTS = 500
N_USERS = 2000


@dataclass
class Record:
    t: float
    route: str
    port: int
    status: int  # HTTP status, or 0 for a transport error / client timeout
    latency_s: float
    error: str | None = None
    user: str | None = None
    line_id: str | None = None
    sku: int | None = None
    qty: int | None = None


async def one_request(client: httpx.AsyncClient, port: int, rng: random.Random) -> Record:
    base = f"http://{HOST}:{port}"
    start, t0 = time.time(), time.perf_counter()
    if rng.random() < WRITE_FRACTION:
        user = f"u{rng.randrange(N_USERS)}"
        rec = Record(start, "POST /carts", port, 0, 0.0, user=user,
                     line_id=uuid.uuid4().hex, sku=rng.randrange(1, N_PRODUCTS + 1),
                     qty=rng.randrange(1, 5))
        req = client.post(f"{base}/carts/{user}/items",
                          json={"line_id": rec.line_id, "sku": rec.sku, "qty": rec.qty})
    else:
        rec = Record(start, "GET /products", port, 0, 0.0)
        req = client.get(f"{base}/products/{rng.randrange(1, N_PRODUCTS + 1)}")
    try:
        rec.status = (await req).status_code
    except httpx.TimeoutException:
        rec.error = "timeout"
    except httpx.HTTPError as exc:
        rec.error = type(exc).__name__
    rec.latency_s = time.perf_counter() - t0
    return rec


async def run(rate: float, duration: float | None, sink, stop: asyncio.Event,
              seed: int | None = None) -> None:
    rng = random.Random(seed)
    ports = itertools.cycle(PORTS)
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=60)
    async with httpx.AsyncClient(timeout=CLIENT_TIMEOUT_S, limits=limits) as client:
        await openloop.run(lambda: one_request(client, next(ports), rng), rate, duration, sink,
                           stop, drain_s=CLIENT_TIMEOUT_S + 1)


def probe(seconds: float, rate: float = 30.0, out: Path | None = None) -> list[Record]:
    """Run a fresh, bounded burst of load and return the records."""
    records: list[Record] = []
    fh = out.open("a") if out else None

    def sink(r: Record) -> None:
        records.append(r)
        if fh:
            fh.write(json.dumps(asdict(r)) + "\n")

    try:
        asyncio.run(run(rate, seconds, sink, asyncio.Event()))
    finally:
        if fh:
            fh.close()
    return records


def load_records(path: Path) -> list[Record]:
    if not path.exists():
        return []
    return [Record(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]


def summarize(records: list[Record]) -> dict[str, float | int]:
    return openloop.summarize(records)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=30.0)
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    stop = asyncio.Event()
    fh = args.out.open("a", buffering=1)

    async def amain() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await run(args.rate, args.duration, lambda r: fh.write(json.dumps(asdict(r)) + "\n"),
                  stop)

    asyncio.run(amain())
    fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
