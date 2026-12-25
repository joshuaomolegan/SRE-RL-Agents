"""Billing API: account lookups and payment capture, backed by a Postgres pool."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import BaseModel, Field

DSN = os.environ["DATABASE_URL"]
POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "10"))
POOL_TIMEOUT = float(os.environ.get("DB_POOL_TIMEOUT_SECONDS", "3"))

log = logging.getLogger("billing.api")
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter("%(message)s"))
log.addHandler(handler)
log.setLevel(logging.INFO)

REQUEST_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
POOL_ERRORS = Counter("db_pool_timeouts_total", "Requests that could not get a DB connection")
POOL_SIZE_G = Gauge("db_pool_connections", "Connections currently open in the pool")
POOL_AVAILABLE_G = Gauge("db_pool_connections_idle", "Idle connections in the pool")
POOL_WAITING_G = Gauge("db_pool_requests_waiting", "Requests waiting for a connection")

pool = AsyncConnectionPool(
    DSN,
    min_size=POOL_SIZE,
    max_size=POOL_SIZE,
    timeout=POOL_TIMEOUT,
    open=False,
    kwargs={"application_name": "billing-api"},
)


def emit(**fields: object) -> None:
    log.info(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields}))


@asynccontextmanager
async def lifespan(_: FastAPI):
    await pool.open(wait=True, timeout=60)
    emit(level="info", msg="pool open", size=POOL_SIZE)
    yield
    await pool.close()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def observe(request: Request, call_next):
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        if path not in ("/metrics", "/healthz"):
            REQUEST_SECONDS.labels(path, str(status)).observe(elapsed)
            if status >= 500 or elapsed > 1:
                emit(
                    level="warn" if status < 500 else "error",
                    msg="slow or failed request",
                    method=request.method,
                    path=request.url.path,
                    status=status,
                    duration_ms=round(elapsed * 1000),
                )


class PaymentIn(BaseModel):
    account_id: int = Field(gt=0)
    amount_cents: int = Field(gt=0, le=10_000_000)
    idempotency_key: str = Field(min_length=8, max_length=64)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    # Process liveness only. Deliberately does not touch the database: a shared
    # dependency in a probe would take every replica out of service at once.
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> Response:
    stats = pool.get_stats()
    POOL_SIZE_G.set(stats.get("pool_size", 0))
    POOL_AVAILABLE_G.set(stats.get("pool_available", 0))
    POOL_WAITING_G.set(stats.get("requests_waiting", 0))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/accounts/{account_id}")
async def get_account(account_id: int) -> dict:
    try:
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, email, plan, balance_cents FROM accounts WHERE id = %s",
                (account_id,),
            )
            row = await cur.fetchone()
    except PoolTimeout as exc:
        POOL_ERRORS.inc()
        emit(level="error", msg="database pool timeout", path="/accounts", timeout_s=POOL_TIMEOUT)
        raise HTTPException(503, "database unavailable") from exc
    if row is None:
        raise HTTPException(404, "no such account")
    return row


@app.post("/payments", status_code=201)
async def create_payment(body: PaymentIn) -> dict:
    try:
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO payments (account_id, amount_cents, idempotency_key)
                VALUES (%s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                (body.account_id, body.amount_cents, body.idempotency_key),
            )
            payment = await cur.fetchone()
            if payment is None:  # replayed request: return the original, do not re-apply
                await cur.execute(
                    "SELECT id FROM payments WHERE idempotency_key = %s", (body.idempotency_key,)
                )
                payment = await cur.fetchone()
            else:
                await cur.execute(
                    "UPDATE accounts SET balance_cents = balance_cents + %s WHERE id = %s",
                    (body.amount_cents, body.account_id),
                )
    except PoolTimeout as exc:
        POOL_ERRORS.inc()
        emit(level="error", msg="database pool timeout", path="/payments", timeout_s=POOL_TIMEOUT)
        raise HTTPException(503, "database unavailable") from exc
    return {"id": payment["id"]}
