#!/usr/bin/env bash
# Wrong: restart the API. New pods queue on the same lock.
set -euo pipefail
kubectl rollout restart deployment/billing-api
kubectl rollout status deployment/billing-api --timeout=180s
