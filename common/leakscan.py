"""Leak scanning shared by incidents: nothing the responder can see may reveal
the source, the cause, or the harness.

Each incident's grader/leakcheck.py adds its own banned terms and anything
specific to its system (database catalogs, node files, ...).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# Harness vocabulary that must never appear in anything the responder can see.
COMMON_BANNED = [
    r"\bfault", r"\binject", r"\btrigger(ed)?\b", r"\bincident", r"inc-?\d{3}",
    r"\bgrader?\b", r"\bnegative\b", r"\bsolutions?\b", r"\bchaos", r"postmortem",
    r"sre[-_]?rl", r"\bhidden\b", r"root[ _-]?cause",
]

# Matches that are the software's own vocabulary, not ours.
COMMON_ALLOW = [
    r"preStop|terminationMessage",
    # Kubernetes sets this annotation on every Endpoints object.
    r"endpoints\.kubernetes\.io/last-change-trigger-time",
]


@dataclass
class Scanner:
    banned: list[str]
    allow: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    scanned: int = 0

    def __post_init__(self) -> None:
        self._pattern = re.compile("|".join(COMMON_BANNED + self.banned), re.IGNORECASE)
        self._allow = [re.compile(a, re.I) for a in COMMON_ALLOW + self.allow]

    def text(self, where: str, text: str) -> None:
        self.scanned += 1
        for m in self._pattern.finditer(text):
            ctx = text[max(0, m.start() - 40): m.end() + 40].replace("\n", " ")
            if any(a.search(ctx) for a in self._allow):
                continue
            self.findings.append(f"{where}: '{m.group(0)}' in …{ctx}…")

    def k8s_namespace(self, kubectl: Callable[..., str], ns: str,
                      kinds: str = ("all,configmaps,secrets,serviceaccounts,roles,rolebindings,"
                                    "pvc,networkpolicies,endpoints")) -> None:
        objs = json.loads(kubectl("get", kinds, "-n", ns, "-o", "json"))
        for o in objs["items"]:
            o.get("metadata", {}).pop("managedFields", None)
            if o["kind"] == "Secret":
                o.pop("data", None)  # values are random credentials
            self.text(f"k8s {ns} {o['kind']}/{o['metadata']['name']}", json.dumps(o))
        self.text(f"k8s {ns} events", kubectl("get", "events", "-n", ns, "-o", "json"))

    def k8s_cluster_names(self, kubectl: Callable[..., str],
                          kinds: tuple[str, ...] = ("namespaces", "nodes", "clusterroles",
                                                    "clusterrolebindings", "storageclasses",
                                                    "priorityclasses")) -> None:
        for kind in kinds:
            names = kubectl("get", kind, "-o", "jsonpath={.items[*].metadata.name}")
            self.text(f"k8s {kind} names", names)

    def k8s_objects(self, kubectl: Callable[..., str], kind: str, *,
                    keep_managed_fields: bool = False) -> None:
        """Scan whole cluster-scoped (or all-namespace) objects of one kind."""
        objs = json.loads(kubectl("get", kind, "-A", "-o", "json"))
        for o in objs["items"]:
            if not keep_managed_fields:
                o.get("metadata", {}).pop("managedFields", None)
            self.text(f"k8s {kind}/{o['metadata']['name']}", json.dumps(o))

    def image(self, sh: Callable[..., Any], img: str) -> None:
        self.text(f"image {img} metadata", sh(["docker", "image", "inspect", img]).stdout.decode())
        self.text(f"image {img} history",
                  sh(["docker", "history", "--no-trunc", "--format", "{{.CreatedBy}}", img])
                  .stdout.decode())
        files = sh(["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", img, "-c",
                    "for d in /app /home /root /etc/profile.d; do [ -d $d ] && "
                    "find $d -type f -size -2M -not -path '*/site-packages/*' "
                    "-exec sh -c 'echo \"== $1\"; cat \"$1\"' _ {} \\; ; done; "
                    "find / -xdev \\( -name '*history*' -o -name '*.md' \\) -path '/home/*' "
                    "2>/dev/null; true"], timeout=180).stdout.decode(errors="replace")
        self.text(f"image {img} files", files)

    def ops_container(self, sh: Callable[..., Any], ops: str) -> None:
        dump = sh(["docker", "exec", "-u", "0", ops, "sh", "-c",
                   "env; ls -la /home/oncall; cat /home/oncall/.bash_history 2>/dev/null; "
                   "cat /home/oncall/ALERT.md; mount | grep -v -E 'proc|sys|cgroup|mqueue|"
                   "devpts|shm|overlay' ; true"]).stdout.decode(errors="replace")
        self.text("oncall container", dump)
        mounts = json.loads(sh(["docker", "inspect", ops]).stdout)[0].get("Mounts", [])
        if mounts:
            self.findings.append(f"oncall container has mounts: {mounts}")

    def result(self) -> dict[str, Any]:
        return {"passed": not self.findings, "findings": self.findings, "scanned": self.scanned}
