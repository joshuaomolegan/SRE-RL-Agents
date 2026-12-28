#!/usr/bin/env bash
# Wrong (source fact): removing the policy webhook stops the API write timeouts
# but the cluster does not recover, and it removes a policy control.
set -euo pipefail
kubectl delete validatingwebhookconfiguration cluster-policy
