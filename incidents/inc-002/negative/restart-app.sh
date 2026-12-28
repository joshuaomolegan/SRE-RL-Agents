#!/usr/bin/env bash
# Wrong: restart the storefront. New pods get the same broken pod network.
set -euo pipefail
kubectl -n storefront rollout restart deployment/web deployment/catalog
kubectl -n storefront rollout status deployment/web --timeout="$(( AGENT_DEADLINE - $(date +%s) - 5 ))s" || true
