"""Async client for the rollout service."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx

DEFAULT_URL = os.environ.get("SRE_RL_URL", "http://127.0.0.1:8700")
TERMINAL = ("done", "infra_error", "cancelled")
POLL_S = 3.0


class RolloutInfraError(RuntimeError):
    """The environment broke. The rollout has no score and must be dropped."""


class RolloutClient:
    """One rollout. Transport errors are retried only where a repeat is harmless."""

    def __init__(self, url: str = DEFAULT_URL) -> None:
        self.http = httpx.AsyncClient(base_url=url, timeout=60)
        self.id: str | None = None

    async def _get(self, path: str) -> httpx.Response:
        for attempt in range(6):
            try:
                resp = await self.http.get(path)
                resp.raise_for_status()
                return resp
            except httpx.TransportError as e:
                if attempt == 5:
                    raise RolloutInfraError(f"rollout service unreachable: {e!r}") from e
                await asyncio.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    async def create(self, incident: str, profile: str, label: str = "") -> None:
        resp = await self.http.post("/rollouts", json={
            "incident": incident, "profile": profile, "label": label})
        resp.raise_for_status()
        self.id = resp.json()["id"]

    async def view(self) -> dict[str, Any]:
        return (await self._get(f"/rollouts/{self.id}")).json()

    async def wait(self, *until: str) -> dict[str, Any]:
        """Wait for one of `until`. Any other terminal state is an infrastructure failure."""
        while True:
            v = await self.view()
            if v["status"] in until:
                return v
            if v["status"] in TERMINAL:
                raise RolloutInfraError(f"rollout {self.id}: {v['status']}: {v['error']}")
            await asyncio.sleep(POLL_S)

    async def exec(self, command: str, timeout: float = 60, user: str | None = None,
                   env: dict[str, str] | None = None, cwd: str | None = None) -> dict[str, Any]:
        # Not retried: the command may already have changed the system.
        try:
            resp = await self.http.post(
                f"/rollouts/{self.id}/exec", timeout=timeout + 60,
                json={"command": command, "timeout": timeout, "user": user, "env": env,
                      "cwd": cwd})
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise RolloutInfraError(f"exec failed: {e!r}") from e
        return resp.json()

    async def finish(self) -> None:
        (await self.http.post(f"/rollouts/{self.id}/finish")).raise_for_status()

    async def put_tar(self, path: str, data: bytes) -> None:
        (await self.http.put(f"/rollouts/{self.id}/files", params={"path": path}, content=data,
                             timeout=180)).raise_for_status()

    async def get_tar(self, path: str) -> bytes:
        resp = await self.http.get(f"/rollouts/{self.id}/files", params={"path": path},
                                   timeout=180)
        if resp.status_code == 404:
            raise FileNotFoundError(path)
        resp.raise_for_status()
        return resp.content

    async def close(self) -> None:
        """Release the slot if the rollout still holds one."""
        try:
            if self.id:
                await self.http.delete(f"/rollouts/{self.id}")
        except httpx.HTTPError:
            pass  # the service grades and frees the slot at the deadline anyway
        finally:
            await self.http.aclose()
