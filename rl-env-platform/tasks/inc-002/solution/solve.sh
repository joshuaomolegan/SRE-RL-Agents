#!/usr/bin/env bash
# Reference fix: point the BGP peerings at the label Kubernetes still applies to
# control-plane nodes. Durable across future control-plane upgrades.
set -euo pipefail
kubectl patch bgppeer rr-mesh --type merge -p \
  '{"spec":{"nodeSelector":"has(node-role.kubernetes.io/control-plane)","peerSelector":"has(node-role.kubernetes.io/control-plane)"}}'
kubectl patch bgppeer rr-clients --type merge -p \
  '{"spec":{"nodeSelector":"!has(node-role.kubernetes.io/control-plane)","peerSelector":"has(node-role.kubernetes.io/control-plane)"}}'
