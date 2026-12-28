#!/usr/bin/env bash
# Wrong: re-enable the full mesh but leave the route-reflector designation.
# Workers mesh with each other, but the control-plane nodes (still reflectors)
# have no BGP sessions, so the API server still cannot reach pod-network
# webhooks and pods on those nodes stay cut off.
set -euo pipefail
kubectl patch bgpconfiguration default --type merge -p '{"spec":{"nodeToNodeMeshEnabled":true}}'
