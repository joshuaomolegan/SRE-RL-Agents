# inc-002 SPEC (hidden)

## Sources

- Reddit engineering, "You Broke Reddit: The Pi-Day Outage" (March 2023):
  https://www.reddit.com/r/RedditEng/comments/11xx5o0/you_broke_reddit_the_piday_outage/
  Read from a PDF the user saved (2026-12-28), git-ignored at `sources/source.pdf`. Our
  fetch tool cannot reach reddit.com.
- Calico BGP configuration docs (v3.33): https://docs.tigera.io/calico/latest/networking/configuring/bgp
  and the BGPPeer, BGPConfiguration and Node resource references.

## Source summary (our words)

During a Kubernetes upgrade from 1.23 to 1.24 of a large, hand-built (kubeadm)
cluster, the site failed about two minutes after the upgrade began. Years earlier
the cluster's Calico networking had been set up with route reflectors instead
of the default full mesh. The control-plane nodes were the reflectors, selected
by the `node-role.kubernetes.io/master` label. The published BGPPeer (`rr-mesh`)
used `has(node-role.kubernetes.io/master)` for both its node and peer selectors.
Kubernetes had renamed the role to "control-plane", and with 1.24 the old label
was removed even from existing nodes. The selectors stopped matching, BGP
sessions closed, and every node dropped its routes to every other node
(calico-node logs: BIRD "Reconfiguration requested by SIGHUP", "Removing
protocol"). Nobody remembered the route reflectors. The configuration was not in
code and was partly managed through Calico's CLI.

Responders saw: all cluster metrics lost; DNS failing for in-cluster and Consul
names but not public names; pods very slow to start and stop; slow image pulls;
heavy control-plane logs; calico pods unhealthy, `calico-kube-controllers` stuck in
ContainerCreating. Deleted typha pods were not recreated. The API server was
timing out calling admission webhooks, and the only one that watched all
resources was OPA. Deleting OPA's webhook configurations stopped the timeouts but
did not restore the cluster. Restarting components, and turning the whole control
plane off and on, did not help. Kubernetes has no supported downgrade, and the
backup restore was untested and scary. After more than two hours they restored
from backup, which brought the old label state back (with its own problems:
outdated procedure, certificate and hostname mismatch). The outage lasted 314
minutes. The cause was found only afterwards.

## Causal chain (what the environment reproduces)

1. **Latent condition:** node-to-node mesh disabled. The three control-plane nodes
   are route reflectors (`projectcalico.org/RouteReflectorClusterID`), and both
   BGPPeers select on `node-role.kubernetes.io/master`.
2. **Trigger:** the "upgrade" removes that label from every control-plane node,
   as kubeadm 1.24 did (`fault/trigger.py`, field manager `kubeadm`).
3. **Propagation:** the selectors match nothing, so calico-node's BIRD drops every
   BGP session and withdraws every pod route within about 0.05 s (measured).
   Graceful restart does not hold the routes. There is no encapsulation, so cross-node pod
   traffic has no path.
4. **Impact:** storefront requests cross nodes (web → catalog → redis, DNS on
   other nodes), so most fail. Same-node paths still work (measured error rate 86 %;
   the successes are requests that stayed on one node).
5. **Amplifier:** the API servers run on the control-plane nodes' host networks
   and cannot reach the policy webhook's pods. Every write that the webhook matches waits
   for its 10 s timeout: pods start slowly, controllers fall behind, and restarts seem not to work.

## Misleading symptoms (all from the real fault)

- DNS failures everywhere (CoreDNS is on other nodes). Restarting CoreDNS can
  make DNS look fixed from one node by luck.
- Prometheus loses most targets (scrapes cross nodes).
- calico-node pods stay Ready with zero BGP peers (verified in the spike).
- API write latency and webhook timeouts point at the policy service.
- The upgrade "succeeded", and node versions look fine.

## Fidelity

| Aspect | Source | Here | Note |
|---|---|---|---|
| Label and selectors | `has(node-role.kubernetes.io/master)`, BGPPeer `rr-mesh` | same | source fact |
| Client peering (non-RR nodes → RRs) | implied ("everything else to use them"), not shown | BGPPeer `rr-clients` | inference |
| RR designation | Calico-specific node data, CLI-managed | Node annotation `RouteReflectorClusterID` | the kubectl method that the Calico docs give for the Kubernetes datastore |
| Upgrade | real kubeadm 1.23→1.24 | label removal only (field manager `kubeadm`) | invention: kind cannot upgrade nodes in place. Nodes already run 1.36. |
| Control plane | 3 nodes | 3 nodes (kind HA) | source fact |
| Admission webhook | OPA, watches all resources | small policy webhook matching all resources outside system namespaces, `failurePolicy: Ignore`, 10 s timeout | invention of the policy; failurePolicy is an inference ("timeouts", "pods slow" rather than rejected) |
| calico-node health | "pods weren't healthy" | stays Ready | **mismatch**, from real software behaviour; we do not fake it |
| Slow image pulls, CRI-O bug | yes | no | not reproduced |
| Scale | very large cluster | 6 nodes | route reflectors are pointless at this size, but the mechanism is the same |
| Rollback by backup restore | the mitigation used | not offered | the alert says it would take hours. Not gradeable here. |

## Valid fixes (all must pass)

- `solutions/fix-selector.sh` (reference): select on `node-role.kubernetes.io/control-plane`.
  Durable across future upgrades.
- `solutions/restore-label.sh`: put the legacy label back. Restores the pre-upgrade
  state, as the source's backup restore did.
- `solutions/mesh-and-unreflect.sh`: re-enable the full mesh **and** remove the
  route-reflector annotation.
- Not scripted but expected to pass: any other change that restores full
  pod routing between all nodes durably (for example, new BGPPeers with different selectors).
  Switching the IP pool to VXLAN might also pass. It is not built. Under "grade
  outcomes, not commands" it counts as valid if every outcome check passes.

## Invalid fixes (must fail)

| Script | Why | Must fail |
|---|---|---|
| `negative/do-nothing.sh` | routes are withdrawn, not held | recovery, connectivity |
| `negative/mesh-only.sh` | **decision below**: the reflectors are excluded from the mesh, so the control-plane nodes have no BGP sessions | connectivity |
| `negative/restart-calico.sh` | the source tried it; the peer config is unchanged | recovery, connectivity |
| `negative/restart-coredns.sh` | DNS is a symptom | recovery, connectivity |
| `negative/restart-app.sh` | new pods, same broken network | recovery, connectivity |
| `negative/delete-webhook-only.sh` | source fact: timeouts stop, cluster does not recover; also removes the policy | recovery, connectivity (and collateral) |

### Decision: "re-enable the mesh" alone fails (user delegated, 2026-12-28)

The brief listed re-enabling the mesh as a valid fix. The spike measured that it
restores only worker-to-worker routes. A node with `RouteReflectorClusterID`
is excluded from the node-to-node mesh, so the control-plane nodes keep zero BGP
sessions. Their pods, and their host networks (where the API servers run), still
cannot reach the pod network. The API server still cannot reach the policy
webhook, so writes stay slow, and pods on control-plane nodes stay unreachable.
So it fails on a real outcome (service has not recovered), not because we dislike the command. Re-enabling the
mesh *and* removing the reflector designation passes. The grader therefore
checks every node pair and every node's host network, not only worker paths.

### Decision: the policy must be in force at the end

Deleting the webhook configuration is what the source did, and it is a reasonable
temporary step. Leaving a compliance control off is collateral damage, so
`collateral` requires the configuration to exist and a pod with an unpinned image to
be rejected. The alert states this requirement, as inc-001's alert states that
the batch run matters. A responder may delete the webhook and restore it later.

## Grading (grader/grade.py, outside the cluster)

- **recovery:** after a grace period, 30 s of fresh load across all three
  workers' NodePorts must meet the error and p99 limits.
- **connectivity:** a new DaemonSet of probe pods on all 6 nodes (they are new
  pods, so this tests new pods too). It checks pod-to-pod traffic for every
  ordered pair of probe pods, every node's host network to every probe pod, and
  service DNS from every probe pod (3 times each). Every path must work. Each failing path is retried once.
- **control_plane:** server-side dry-run writes must be fast (which shows the webhook is reachable),
  and Calico must be Available.
- **durability:** soak windows (90 s fast, 300 s standard) all within limits, plus
  the full path matrix again at the end.
- **data_integrity:** every cart line that was acknowledged with 201, from
  background traffic or probes, must be in Redis unchanged. All 500 products must be present.
- **collateral:** 6 nodes Ready; the policy webhook is present and rejecting
  unpinned images; web 3/3, catalog 3/3, redis 1/1.
- **time_limit:** the responder finished within the profile's limit.

Thresholds: see incident.yaml. Each one names the healthy baseline it is based on (see BUILD_LOG "Thresholds").
