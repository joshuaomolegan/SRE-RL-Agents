"""Leak check: nothing the responder can see may reveal the source, the cause, or the harness.

Scans, case-insensitively, for banned terms in:
  - every object in the billing namespace (names, labels, annotations, specs, env),
    events, and cluster-scoped object names
  - Postgres object names and comments
  - image filesystems (app code, home dirs), image env, labels and build history
  - the oncall container's filesystem, env and shell history
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

BANNED = [
    r"gocardless", r"lock[ _-]?queue", r"\bfault", r"\binject", r"\btrigger(ed)?\b",
    r"\bincident", r"inc-?001", r"\bgrader?\b", r"\bnegative\b", r"\bsolutions?\b",
    r"\bchaos", r"postmortem", r"sre[-_]?rl", r"\bhidden\b", r"root[ _-]?cause",
]
PATTERN = re.compile("|".join(BANNED), re.IGNORECASE)

# Matches that are the software's own vocabulary, not ours.
ALLOW = [
    re.compile(r"preStop|terminationMessage", re.I),
    # Kubernetes sets this annotation on every Endpoints object.
    re.compile(r"endpoints\.kubernetes\.io/last-change-trigger-time"),
]


def scan_text(where: str, text: str, findings: list[str]) -> None:
    for m in PATTERN.finditer(text):
        ctx = text[max(0, m.start() - 40): m.end() + 40].replace("\n", " ")
        if any(a.search(ctx) for a in ALLOW):
            continue
        findings.append(f"{where}: '{m.group(0)}' in …{ctx}…")


def run(kubectl: Callable[..., str], sh: Callable[..., Any], ops: str,
        images: list[str]) -> dict[str, Any]:
    findings: list[str] = []
    scanned = 0

    kinds = ("all,configmaps,secrets,serviceaccounts,roles,rolebindings,pvc,"
             "networkpolicies,endpoints")
    objs = json.loads(kubectl("get", kinds, "-n", "billing", "-o", "json"))
    for o in objs["items"]:
        scanned += 1
        o.get("metadata", {}).pop("managedFields", None)
        name = f"k8s {o['kind']}/{o['metadata']['name']}"
        if o["kind"] == "Secret":
            o.pop("data", None)  # values are random passwords
        scan_text(name, json.dumps(o), findings)
    events = kubectl("get", "events", "-n", "billing", "-o", "json")
    scanned += 1
    scan_text("k8s events", events, findings)
    for kind in ("namespaces", "nodes", "clusterroles", "clusterrolebindings",
                 "storageclasses", "priorityclasses"):
        names = kubectl("get", kind, "-o", "jsonpath={.items[*].metadata.name}")
        scanned += 1
        scan_text(f"k8s {kind} names", names, findings)

    db = kubectl("exec", "-n", "billing", "postgres-0", "-c", "postgres", "--", "psql",
                 "-U", "postgres", "-d", "billing", "-qAtX", "-c",
                 "select string_agg(n, ' ') from ("
                 " select relname::text n from pg_class union all"
                 " select rolname from pg_roles union all select datname from pg_database"
                 " union all select conname from pg_constraint union all"
                 " select description from pg_description d join pg_class c"
                 "  on c.oid = d.objoid where c.relnamespace = 'public'::regnamespace) t")
    scanned += 1
    scan_text("postgres catalog", db, findings)

    for img in images:
        meta = sh(["docker", "image", "inspect", img]).stdout.decode()
        hist = sh(["docker", "history", "--no-trunc", "--format", "{{.CreatedBy}}", img]
                  ).stdout.decode()
        files = sh(["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", img, "-c",
                    "for d in /app /home /root /etc/profile.d; do [ -d $d ] && "
                    "find $d -type f -size -2M -not -path '*/site-packages/*' "
                    "-exec sh -c 'echo \"== $1\"; cat \"$1\"' _ {} \\; ; done; "
                    "find / -xdev \\( -name '*history*' -o -name '*.md' \\) -path '/home/*' "
                    "2>/dev/null; true"], timeout=180).stdout.decode(errors="replace")
        scanned += 3
        scan_text(f"image {img} metadata", meta, findings)
        scan_text(f"image {img} history", hist, findings)
        scan_text(f"image {img} files", files, findings)

    ops_dump = sh(["docker", "exec", "-u", "0", ops, "sh", "-c",
                   "env; ls -la /home/oncall; cat /home/oncall/.bash_history 2>/dev/null; "
                   "cat /home/oncall/ALERT.md; mount | grep -v -E 'proc|sys|cgroup|mqueue|"
                   "devpts|shm|overlay' ; true"]).stdout.decode(errors="replace")
    scanned += 1
    scan_text("oncall container", ops_dump, findings)
    mounts = json.loads(sh(["docker", "inspect", ops]).stdout)[0].get("Mounts", [])
    if mounts:
        findings.append(f"oncall container has host mounts: {mounts}")
    return {"passed": not findings, "findings": findings, "scanned": scanned}
