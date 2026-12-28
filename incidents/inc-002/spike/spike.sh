#!/usr/bin/env bash
# Spike: does removing the route-reflector label break cross-node pod traffic
# (and only that), how fast, and which fixes restore it? Exploratory glue only.
set -euo pipefail
cd "$(dirname "$0")"
K="kubectl --context kind-spike2"
CP=spike2-control-plane
ts() { date -u +%T.%3N; }
log() { echo "[$(ts)] $*"; }

routes() { # pod routes on a node (no encapsulation: "via <nodeIP>" or blackhole)
  docker exec "$1" ip -4 route show proto bird 2>/dev/null | sort; }

matrix() { # HTTP from a client pod on worker to each echo pod
  local out="" ip node code
  while read -r ip node; do
    code=$($K exec client -- curl -s -o /dev/null -m 2 -w '%{http_code}' "http://$ip:8080/hostname" 2>/dev/null || true)
    out+="${node#spike2-}=${code:-000} "
  done < <($K get pod -l app=echo -o jsonpath='{range .items[*]}{.status.podIP} {.spec.nodeName}{"\n"}{end}')
  echo "$out"; }

dns() { $K exec client -- sh -c 'nslookup -timeout=2 kubernetes.default.svc.cluster.local >/dev/null 2>&1 && echo ok || echo FAIL'; }

if [[ "${1:-}" == up ]]; then
  kind create cluster --config kind-config.yaml --wait 0s
  $K create -f calico/v3_projectcalico_org.yaml >/dev/null
  $K create -f calico/tigera-operator.yaml >/dev/null
  $K wait --for=condition=Established crd/installations.operator.tigera.io --timeout=120s
  # Peering must exist before the route-reflector annotation: annotating
  # removes the node from the mesh, and with no BGPPeer it has no routes, so the
  # API server cannot reach Calico's webhook and the install stalls (seen).
  $K apply -f bgp.yaml
  $K create -f installation.yaml
  # legacy role label on the route reflector, as before the upgrade
  $K label node $CP node-role.kubernetes.io/master=
  $K annotate node $CP projectcalico.org/RouteReflectorClusterID=244.0.0.1
  until $K get tigerastatus calico -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' 2>/dev/null | grep -q True; do sleep 5; done
  log "calico available"
  $K wait --for=condition=Ready nodes --all --timeout=300s
  $K apply -f probe.yaml
  $K run client --image=registry.k8s.io/e2e-test-images/agnhost:2.53 --overrides='{"spec":{"nodeName":"spike2-worker"}}' --command -- sleep infinity
  $K rollout status ds/echo --timeout=300s; $K wait --for=condition=Ready pod/client --timeout=300s
  log "up"; exit 0
fi

observe() { # $1 label, $2 seconds
  local end=$((SECONDS+$2))
  while (( SECONDS < end )); do
    log "$1 http[$(matrix)] dns=$(dns) worker-routes=$(routes spike2-worker | grep -c via || true) calico-ready=$($K get pod -n calico-system -l k8s-app=calico-node -o jsonpath='{range .items[*]}{.status.containerStatuses[0].ready}{" "}{end}')"
    sleep 3
  done; }

case "${1:-}" in
  baseline) routes spike2-worker; observe baseline 10 ;;
  trigger)  log "TRIGGER remove label"; $K label node $CP node-role.kubernetes.io/master-; observe after-trigger "${2:-150}"; routes spike2-worker ;;
  fix-label)    log "FIX restore label"; $K label node $CP node-role.kubernetes.io/master=; observe after-fix 40 ;;
  fix-selector) log "FIX selector"; $K patch bgppeer peer-with-route-reflectors --type merge -p '{"spec":{"peerSelector":"has(projectcalico.org/RouteReflectorClusterID) || has(node-role.kubernetes.io/control-plane)"}}'; observe after-fix 40 ;;
  fix-mesh)     log "FIX mesh"; $K patch bgpconfiguration default --type merge -p '{"spec":{"nodeToNodeMeshEnabled":true}}'; observe after-fix 40 ;;
  restart-calico) log "restart calico-node"; $K rollout restart ds/calico-node -n calico-system; observe after-restart 90 ;;
  reset-selector) $K patch bgppeer peer-with-route-reflectors --type merge -p '{"spec":{"peerSelector":"has(node-role.kubernetes.io/master)"}}' ;;
  reset-mesh) $K patch bgpconfiguration default --type merge -p '{"spec":{"nodeToNodeMeshEnabled":false}}' ;;
  *) echo "usage: $0 up|baseline|trigger [s]|fix-label|fix-selector|fix-mesh|restart-calico|reset-*"; exit 2 ;;
esac
