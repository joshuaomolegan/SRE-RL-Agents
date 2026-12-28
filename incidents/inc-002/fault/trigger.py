"""The upgrade step that breaks the network (hidden from the responder).

Kubernetes 1.24's kubeadm stopped applying the legacy control-plane role label
and removed it from existing control-plane nodes during upgrade (source: the
write-up; see SPEC). We do the same, as kubeadm would, on every control-plane
node at once. Nothing else changes.
"""

from __future__ import annotations

from collections.abc import Callable

LEGACY_LABEL = "node-role.kubernetes.io/master"


def fire(kubectl: Callable[..., str], control_plane_nodes: list[str]) -> None:
    for node in control_plane_nodes:
        kubectl("label", "node", node, f"{LEGACY_LABEL}-", "--field-manager=kubeadm")
