#!/usr/bin/env bash
# Alternative fix: put the legacy role label back on the control-plane nodes, as
# the source's restore from backup effectively did.
set -euo pipefail
for n in $(kubectl get nodes -l node-role.kubernetes.io/control-plane -o name); do
  kubectl label "$n" node-role.kubernetes.io/master= --overwrite
done
