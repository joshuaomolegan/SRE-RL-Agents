"""Leak check for inc-002: nothing the responder can see may reveal the source,
the cause, or the harness.

Scans (common/leakscan.py plus the terms below): every object in the namespaces
we create, events, cluster-scoped names, full node objects including
managedFields (field managers would show who removed the label), BGP peers and
configuration, admission webhooks, our images, and the oncall container.

Calico's own vocabulary (route reflector, BGPPeer, rr-mesh) is the system's real
configuration and is not banned: the responder must be able to read it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from common.leakscan import Scanner  # noqa: E402

BANNED = [r"reddit", r"\bsnoo", r"pi[ _-]?day", r"label[ _-]?remov", r"\bbreak(s|ing)?\b",
          r"\bspike\b"]

# Calico's own object names that happen to contain a banned word.
ALLOW = [r"envoy-gateway-topology-injector"]

OUR_NAMESPACES = ("storefront", "policy", "monitoring", "ops")


def run(kubectl: Callable[..., str], sh: Callable[..., Any], ops: str,
        images: list[str]) -> dict[str, Any]:
    s = Scanner(banned=BANNED, allow=ALLOW)
    for ns in OUR_NAMESPACES:
        s.k8s_namespace(kubectl, ns)
    for ns in ("calico-system", "kube-system", "tigera-operator"):
        s.text(f"k8s {ns} events", kubectl("get", "events", "-n", ns, "-o", "json"))
    s.k8s_cluster_names(kubectl)
    s.k8s_objects(kubectl, "nodes", keep_managed_fields=True)
    for kind in ("bgppeers.projectcalico.org", "bgpconfigurations.projectcalico.org",
                 "validatingwebhookconfigurations", "clusterroles"):
        s.k8s_objects(kubectl, kind)
    for img in images:
        s.image(sh, img)
    s.ops_container(sh, ops)
    return s.result()
