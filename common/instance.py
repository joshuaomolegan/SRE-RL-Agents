"""Which copy of an incident this process drives.

Several copies ("instances") of the incidents can share one machine. The
SRE_INSTANCE environment variable picks one: 0 (the default) keeps the original
names and ports; 1..MAX get their own cluster, ports, Docker network and run
directory. Child processes (load generator, grader) inherit the variable, so
every part of a run agrees on the instance.
"""

from __future__ import annotations

import os

MAX = 20  # keeps every host port below 32768, where Linux ephemeral ports start
PORT_STEP = 100
API_SERVER_BASE_PORT = 29000


def index() -> int:
    raw = os.environ.get("SRE_INSTANCE", "0")
    if not raw.isdigit() or int(raw) > MAX:
        raise ValueError(f"SRE_INSTANCE must be 0..{MAX}, got {raw!r}")
    return int(raw)


def name(base: str) -> str:
    """Cluster or container name. Visible to the responder, so it stays neutral."""
    return f"{base}-{index()}" if index() else base


def port(base: int) -> int:
    """Host port for this instance."""
    return base + PORT_STEP * index()


def network() -> str:
    """Docker network. Instances must not share one: a responder could reach a neighbour."""
    return f"lab-{index()}" if index() else "kind"


def bridge() -> str:
    """Host-side bridge interface, matched by infra/remote/firewall.sh."""
    return f"lab{index()}"


def subnet() -> str:
    """Fixed subnets, clear of both pod ranges (10.244/16, 192.168/16) and services (10.96/16)."""
    return f"10.200.{index()}.0/24"
