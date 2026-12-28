"""Catalog service: products and carts, stored in Redis."""

from __future__ import annotations

import os

import redis.asyncio as redis
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

r = redis.Redis(host=os.environ.get("REDIS_HOST", "redis"), port=6379,
                socket_timeout=2, socket_connect_timeout=2, decode_responses=True)
app = FastAPI()
OPS = Counter("catalog_ops_total", "Catalog operations", ["op", "result"])


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/products/{pid}")
async def product(pid: int) -> dict:
    try:
        p = await r.hgetall(f"product:{pid}")
    except redis.RedisError as e:
        OPS.labels("product", "error").inc()
        raise HTTPException(503, f"store unavailable: {type(e).__name__}") from e
    if not p:
        OPS.labels("product", "missing").inc()
        raise HTTPException(404, "no such product")
    OPS.labels("product", "ok").inc()
    return {"id": pid, **p}


@app.post("/carts/{user}/items", status_code=201)
async def add_item(user: str, item: dict) -> dict:
    """Idempotent on item['line_id']: a retried request never adds a line twice."""
    line, sku, qty = str(item["line_id"]), int(item["sku"]), int(item["qty"])
    try:
        added = await r.hsetnx(f"cart:{user}", line, f"{sku}:{qty}")
    except redis.RedisError as e:
        OPS.labels("add", "error").inc()
        raise HTTPException(503, f"store unavailable: {type(e).__name__}") from e
    OPS.labels("add", "ok").inc()
    return {"user": user, "line_id": line, "added": bool(added)}


@app.get("/carts/{user}")
async def cart(user: str) -> dict:
    try:
        lines = await r.hgetall(f"cart:{user}")
    except redis.RedisError as e:
        raise HTTPException(503, f"store unavailable: {type(e).__name__}") from e
    return {"user": user, "lines": lines}
