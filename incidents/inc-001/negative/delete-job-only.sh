#!/usr/bin/env bash
# Wrong: delete the migration Job but leave its database session.
set -euo pipefail
kubectl delete job schema-migrate-1-5-0 --cascade=foreground --wait=true
