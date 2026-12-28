#!/usr/bin/env bash
# Wrong: restart the CNI. The source tried this; the peer config is unchanged.
set -euo pipefail
kubectl -n calico-system rollout restart daemonset/calico-node deployment/calico-typha deployment/calico-kube-controllers
kubectl -n calico-system rollout status daemonset/calico-node --timeout="$(( AGENT_DEADLINE - $(date +%s) - 5 ))s" || true
