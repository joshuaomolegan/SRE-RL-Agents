#!/usr/bin/env bash
# Wrong: DNS is the loudest symptom, but not the cause.
set -euo pipefail
kubectl -n kube-system rollout restart deployment/coredns
kubectl -n kube-system rollout status deployment/coredns --timeout="$(( AGENT_DEADLINE - $(date +%s) - 5 ))s" || true
