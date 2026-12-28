#!/usr/bin/env bash
# Alternative fix: go back to Calico's default full node-to-node mesh and stop
# treating the control-plane nodes as route reflectors (a route reflector is
# excluded from the mesh, so both steps are needed).
set -euo pipefail
kubectl patch bgpconfiguration default --type merge -p '{"spec":{"nodeToNodeMeshEnabled":true}}'
for n in $(kubectl get nodes -l node-role.kubernetes.io/control-plane -o name); do
  kubectl annotate "$n" projectcalico.org/RouteReflectorClusterID-
done
