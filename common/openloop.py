"""Open-loop load engine and latency summary, shared by incidents' load generators.

Requests are issued at a fixed rate regardless of how fast earlier ones finish,
so a stalled backend shows up as timeouts rather than as reduced offered load.
Each incident supplies `fire()`, which performs one request and returns a record
with `status` (HTTP status, 0 for transport error), `latency_s` and `error`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol


class HasOutcome(Protocol):
    status: int
    latency_s: float
    error: str | None


async def run(fire: Callable[[], Awaitable[Any]], rate: float, duration: float | None,
              sink: Callable[[Any], None], stop: asyncio.Event, drain_s: float) -> None:
    pending: set[asyncio.Task] = set()
    interval = 1.0 / rate
    start = time.perf_counter()
    i = 0
    while not stop.is_set():
        if duration is not None and time.perf_counter() - start >= duration:
            break
        delay = start + i * interval - time.perf_counter()
        if delay > 0:
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                break
            except TimeoutError:
                pass
        task = asyncio.create_task(fire())
        task.add_done_callback(lambda t: sink(t.result()))
        pending.add(task)
        task.add_done_callback(pending.discard)
        i += 1
    if pending:
        await asyncio.wait(pending, timeout=drain_s)


def summarize(records: Sequence[HasOutcome], ok: tuple[int, ...] = (200, 201)
              ) -> dict[str, float | int]:
    if not records:
        return {"requests": 0, "error_rate": 1.0, "p50_s": float("inf"), "p99_s": float("inf")}
    lat = sorted(r.latency_s for r in records)
    good = [r for r in records if r.status in ok]

    def pct(p: float) -> float:
        return lat[min(len(lat) - 1, int(p * len(lat)))]

    return {
        "requests": len(records),
        "error_rate": round(1 - len(good) / len(records), 4),
        "p50_s": round(pct(0.50), 4),
        "p99_s": round(pct(0.99), 4),
        "timeouts": sum(1 for r in records if r.error == "timeout"),
        "http_5xx": sum(1 for r in records if r.status >= 500),
    }
