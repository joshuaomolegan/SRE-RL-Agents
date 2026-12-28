"""Storefront web tier: the public API. Every request calls the catalog service."""

from __future__ import annotations

import os
import time

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

CATALOG = os.environ.get("CATALOG_URL", "http://catalog:8080")
UPSTREAM_TIMEOUT_S = float(os.environ.get("UPSTREAM_TIMEOUT_S", "2"))

app = FastAPI()
client = httpx.AsyncClient(base_url=CATALOG, timeout=UPSTREAM_TIMEOUT_S)
REQS = Counter("web_requests_total", "Requests served", ["route", "code"])
UPSTREAM = Counter("web_upstream_errors_total", "Catalog call failures", ["reason"])
LAT = Histogram("web_request_seconds", "Request latency", ["route"])


async def upstream(method: str, path: str, route: str, **kw) -> Response:
    t0 = time.perf_counter()
    try:
        r = await client.request(method, path, **kw)
        code, body = r.status_code, r.content
    except httpx.ConnectError as e:
        UPSTREAM.labels("connect").inc()
        code, body = 502, f'{{"error":"catalog unreachable: {type(e).__name__}"}}'.encode()
    except httpx.TimeoutException:
        UPSTREAM.labels("timeout").inc()
        code, body = 504, b'{"error":"catalog timeout"}'
    REQS.labels(route, str(code)).inc()
    LAT.labels(route).observe(time.perf_counter() - t0)
    return Response(body, status_code=code, media_type="application/json")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/products/{pid}")
async def product(pid: int) -> Response:
    return await upstream("GET", f"/products/{pid}", "GET /products")


@app.post("/carts/{user}/items")
async def add_item(user: str, item: dict) -> Response:
    return await upstream("POST", f"/carts/{user}/items", "POST /carts", json=item)


@app.get("/carts/{user}")
async def cart(user: str) -> Response:
    if not user.isalnum():
        return JSONResponse({"error": "bad user"}, status_code=400)
    return await upstream("GET", f"/carts/{user}", "GET /carts")
