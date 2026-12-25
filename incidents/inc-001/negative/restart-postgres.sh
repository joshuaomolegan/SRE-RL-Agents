#!/usr/bin/env bash
# Wrong: restart the database. Kills the statements run's transaction.
set -euo pipefail
kubectl delete pod postgres-0 --wait=true
kubectl wait --for=condition=ready pod/postgres-0 --timeout=180s
