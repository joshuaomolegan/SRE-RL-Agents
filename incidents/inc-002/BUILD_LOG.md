# inc-002 build log (hidden)

Format: docs/incident-format.md. Status: **spike done, build not started.**

## Source status

- The source write-up (Reddit engineering, Pi-Day outage, 2023) **has not been
  read.** reddit.com, redditinc.com and web.archive.org are all refused by the
  fetch tool (2026-12-27). Under CLAUDE.md, gaps are not filled from memory.
  So far, every "source fact" below comes from the user's brief, not the post.
  Needed from the user: the post text, or a mirror that can be fetched.

## Spike, 2026-12-28 (Azure Standard_D4s_v7, eastus; VM destroyed afterwards)

Setup: kind v0.33.0, `kindest/node:v1.36.4`, 1 control-plane + 3 workers,
Calico v3.33.1 (operator v1.44.1, native v3 CRDs), `bgp: Enabled`,
`encapsulation: None`, node-to-node mesh off. One BGPPeer `nodeSelector:
all()`, `peerSelector: has(node-role.kubernetes.io/master)`. The control-plane
node carries that label (added at setup) and
`projectcalico.org/RouteReflectorClusterID`. Trigger: remove the label.
Files: `spike/`. Raw output is in the session transcript only; the spike was
exploratory, not validation.

| Question | Result | How verified |
|---|---|---|
| Same-node pod traffic after trigger | keeps working (HTTP 200) | curl from client pod to echo pod on its node |
| Cross-node pod traffic | fails (timeout) to all 3 other nodes | same, every 3 s for 150 s |
| DNS from pods | fails (CoreDNS on other nodes) | nslookup from client |
| How fast routes disappear | **~0.05 s** after the API update (3/3 runs, routes confirmed present before each) | 0.1 s poll of `ip route show proto bird` on a worker |
| Graceful-restart delay (120 s default) | does **not** apply: the peering is removed from config, not dropped | as above |
| calico-node readiness | stays Ready on all nodes with zero BGP peers | pod status, before and after restart |
| New pod created under fault | unreachable from other nodes | pod pinned to worker3 |
| Fix: restore label | restored in ≤ 8 s | probe matrix |
| Fix: change selector (`has(projectcalico.org/RouteReflectorClusterID) \|\| has(node-role.kubernetes.io/control-plane)`) | restored in ≤ 7 s | probe matrix |
| Fix: re-enable mesh only | **partial**: workers OK, but the route-reflector node has **0 BGP sessions** (an RR is excluded from the mesh), so its pods and its host network (API server → webhooks) stay cut off | BIRD `show protocols`, routes on CP |
| Fix: mesh on + remove RR annotation | restored, new pod reachable | probe matrix |
| Wrong: restart calico-node | no effect | probe matrix after rollout |
| Wrong: restart app pods | no effect | probe matrix |
| Wrong: restart CoreDNS | no fix; **DNS looks fixed by luck** from a node that got a new CoreDNS replica | nslookup; pod placement |

Resource use: control plane ~1.0 GiB, workers ~0.35–0.47 GiB each, ~2.3 GiB
in total; images 1.3 GB.

## Gaps and choices so far

- **G1 Route reflector placement and label.** Brief: selectors depend on a
  node label that the upgrade removes. Chosen: the RR is the control-plane node,
  selected by `node-role.kubernetes.io/master` (the label Kubernetes stopped
  applying after the move to `control-plane`). **Inference** from the brief plus
  Kubernetes history; check against the post. Converter: needs the post.
- **G2 Setup order (failed approach).** Annotating the RR before the BGPPeer
  existed removed the node from the mesh with no replacement. The API server
  then could not reach Calico's webhook pod, and the operator stalled for 10+ min.
  Fix: create the BGPPeer and BGPConfiguration first. Matches the Calico docs'
  ordering warning. Converter: yes, if it follows vendor docs on ordering.
- **G3 Kubernetes version.** 1.36.4, inside Calico 3.33's tested range
  (1.35–1.37). inc-001 stays on 1.34. **Choice.**
- **G4 Infra flake.** On the second VM, cloud-init's apt install failed:
  azure.archive.ubuntu.com timed out at boot. Only `make` was missing; installed
  it by hand. Not fixed in cloud-init yet (adding `Acquire::Retries` is easy,
  but it can't be validated without a VM).

## Needs human judgement

- Is "re-enable the mesh" on its own a valid fix? The brief lists it as valid,
  but the spike shows it leaves the RR node isolated unless the RR annotation is
  also removed. Recommendation: grade connectivity between every node pair, plus
  from the control-plane host network, so mesh-only fails and mesh plus
  annotation removal passes.
