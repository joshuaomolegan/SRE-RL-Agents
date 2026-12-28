"""Leak check: nothing the responder can see may reveal the source, the cause, or the harness.

Scans, case-insensitively, for banned terms (common/leakscan.py plus the ones
below) in:
  - every object in the billing namespace (names, labels, annotations, specs, env),
    events, and cluster-scoped object names
  - Postgres object names and comments
  - image filesystems (app code, home dirs), image env, labels and build history
  - the oncall container's filesystem, env and shell history
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from common.leakscan import Scanner  # noqa: E402

BANNED = [r"gocardless", r"lock[ _-]?queue"]


def run(kubectl: Callable[..., str], sh: Callable[..., Any], ops: str,
        images: list[str]) -> dict[str, Any]:
    s = Scanner(banned=BANNED)
    s.k8s_namespace(kubectl, "billing")
    s.k8s_cluster_names(kubectl)
    s.text("postgres catalog", kubectl(
        "exec", "-n", "billing", "postgres-0", "-c", "postgres", "--", "psql",
        "-U", "postgres", "-d", "billing", "-qAtX", "-c",
        "select string_agg(n, ' ') from ("
        " select relname::text n from pg_class union all"
        " select rolname from pg_roles union all select datname from pg_database"
        " union all select conname from pg_constraint union all"
        " select description from pg_description d join pg_class c"
        "  on c.oid = d.objoid where c.relnamespace = 'public'::regnamespace) t"))
    for img in images:
        s.image(sh, img)
    s.ops_container(sh, ops)
    return s.result()
