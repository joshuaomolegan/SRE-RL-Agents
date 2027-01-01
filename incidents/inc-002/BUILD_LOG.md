# inc-002 build log (hidden)

Format: docs/incident-format.md. Status: **validated on the standard profile, 2026-12-28
(20/20 reproductions, 9/9 scenarios), on commit 9105d8f.** Not rerun since packed
instances were added.

## Source status

- 2026-12-27: the fetch tool could not reach reddit.com, redditinc.com or
  web.archive.org. Nothing was filled in from memory.
- 2026-12-28: the user saved the post as a PDF (`sources/source.pdf`, git-ignored:
  third-party content). Read in full (pages 1–9; the rest are reader comments,
  which are not used as source facts). Summary in SPEC.md.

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
  existed removed the node from the mesh before any peering replaced it. The API server
  then could not reach Calico's webhook pod, and the operator stalled for 10+ min.
  Fix: create the BGPPeer and BGPConfiguration first. This matches the
  warning about ordering in the Calico docs. Converter: yes, if it follows vendor docs on ordering.
- **G3 Kubernetes version.** 1.36.4, inside Calico 3.33's tested range
  (1.35–1.37). inc-001 stays on 1.34. **Choice.**
- **G4 Infra flake.** On the second VM, cloud-init's apt install failed:
  azure.archive.ubuntu.com timed out at boot. Only `make` was missing, and we
  installed it by hand. Not fixed in cloud-init yet (adding `Acquire::Retries` is easy,
  but it can't be validated without a VM).

- **G5 Client peering.** The source shows only `rr-mesh` (RR ↔ RR). It says
  "everything else" used the reflectors but does not show how. Chosen: a second
  BGPPeer `rr-clients` (`!has(master)` → `has(master)`). **Inference.** Converter:
  could infer it from the topology description.
- **G6 RR designation.** The source says part of the config was Calico-specific
  data managed through its CLI. Chosen: the `RouteReflectorClusterID` node
  annotation (the documented kubectl path), with field manager `calicoctl`.
  **Inference.**
- **G7 Three control-plane nodes.** **Source fact** (the restore procedure
  terminated two of three). Built as a kind HA cluster, ~1 GiB per control-plane node.
- **G8 The admission webhook (amplifier).** The source's OPA webhook watched all
  resources. The API server timed out calling it, deleted pods were not
  recreated, and removing its config stopped the timeouts but did not fix
  anything. Chosen: our own small policy webhook (stdlib Python; it requires pinned
  image tags), running on workers and matching all resources outside kube-system,
  kube-node-lease and its own namespace. **Invention** of the policy;
  `failurePolicy: Ignore` + 10 s timeout is an **inference** from "timeouts" and
  "pods slow to start" rather than rejected. Verified: writes take 10.07 s
  under the fault and 0.08 s healthy. Converter: it would need to know that webhooks
  run on the pod network, which the post shows only indirectly.
- **G9 What responders knew.** **Source fact:** they knew an upgrade had just
  started, considered reverting first, and learned there is no supported
  downgrade. The alert therefore names the upgrade and rules out rollback. This
  is fair: it tells the agent what the source's responders knew, not the cause.
- **G10 The trigger.** Real kubeadm upgrades are impossible in kind (fixed node
  images). Chosen: remove the label from all three control-plane nodes at once,
  with field manager `kubeadm`, 2 minutes after the "upgrade" starts (**source
  fact**: "fine for about 2 minutes"). **Invention** of the mechanism; the effect
  (label gone) is a **source fact**.
- **G11 Mismatch kept.** In the source, calico pods were unhealthy; here
  calico-node stays Ready with no peers. That is real Calico 3.33 behaviour, and
  faking unhealthiness would break principle 2. Logged in SPEC fidelity.
- **G12 Policy requirement in the alert.** The grader requires the policy to be
  in force at the end, so the alert says so (as inc-001's alert states that the
  batch matters). **Human judgement**, delegated by the user and decided here.
- **G13 Leak check vocabulary.** The first pre-fault leak check flagged the Calico
  operator's ClusterRole (`envoy-gateway-topology-injector`, matched by
  "inject"). Allowed that exact name; banned terms are unchanged.
- **G14 Test isolation.** Both incidents have a package named `environment`, so
  pytest would reuse the first one imported. inc-002's tests load modules by
  path.

## Dev runs (fast profile, Azure Standard_D4s_v7)

| When | What | Result |
|---|---|---|
| 2026-12-28 15:00 | setup | OK in 4m39s (first attempt) |
| 15:05 | check-healthy | PASS: 601 req, 0 errors, p99 14.3 ms; 5 BGP routes per worker; write 0.08 s; policy enforcing |
| 15:05 | leak-check (pre-fault) | FAIL, 2 findings (G13), then fixed |
| 15:05 | trigger + check-symptoms | reproduced: error rate 0.86, same-node OK, cross-node 0 OK, writes 10.07 s |
| 15:06 | fix fix-selector (20 s; two patches, each waiting on the webhook) + grade | PASS on all 7 checks: 84/84 paths, 2140 cart lines intact |
| 15:09 | leak-check (post-fault, post-fix) | PASS (155 items) |

## Needs human judgement

- Mesh-only as a fix: the user delegated the decision (2026-12-28). Decided:
  it fails, on measured outcomes. See SPEC "Decision".
- The policy must be in force at the end: decided here (SPEC).

### 2026-12-28: fast-profile scenario matrix

Raw data: VM `runs/inc-002/validation/scenarios-fast-*.jsonl` (pulled back at
the end of the session).

- Pass, all 7 checks: fix-selector, restore-label, mesh-and-unreflect
  (84/84 paths, 0 lost cart lines).
- Failed as intended: do-nothing, mesh-only (27/84 paths: worker-to-worker
  only; control_plane fails because writes still wait on the webhook),
  restart-coredns, delete-webhook-only (control_plane *passes*, since the
  timeouts stop as in the source, but connectivity and recovery fail),
  restart-calico, restart-app.
- **Harness bug, fixed:** restart-calico and restart-app first ended as infra
  errors. Their `rollout status` waits (600 s, 300 s) outlived the 4-minute
  fast time limit, because under the fault every pod create waits on the webhook
  timeout and a 6-node DaemonSet rollout takes minutes. The harness then hit its
  own subprocess timeout. A responder that overruns should be stopped at the
  limit and graded, not reported as broken infrastructure. Now `run_fix`
  wraps the script in `timeout` (exit 124) and grades normally; the scripts bound
  their waits by `$AGENT_DEADLINE`. Both reruns failed as intended. inc-001
  `reference` was rerun on the fixed harness: PASS.
- Observed, from the real fault: probe pods take ~87 s to become Ready under the
  fault, against ~9 s healthy (the source's "pods slow to start"). And with
  `failurePolicy: Ignore`, a pod with an unpinned image is *admitted* while the
  webhook is unreachable, so every unfixed scenario also fails collateral:
  the policy is silently off while the network is broken.
- Leak check: PASS before the fault and after the fault and fix (155 items each).

### 2026-12-28: packed instances

- Node names, host ports and the host names in the alert now follow the
  instance (`SRE_INSTANCE`, common/instance.py). The default run is unchanged.
- `prepare` bakes a node image that includes Calico's images. The list was read
  from a running cluster on the VM, not from the operator's documentation.
- **Failed attempt:** `prepare` worked on the Mac (73 s), but creating the
  6-node cluster from that image filled the disk (about 4 GB free beforehand) and
  stopped Docker. Each node gets its own volume, about 0.45 GB before any workload.
- **Not run yet:** inc-002 as a numbered instance, from setup to grade. It needs
  a VM; the larger one was refused by an Azure policy (see rl-env-platform/README.md).

### 2026-12-28: standard-profile validation (recorded 2027-01-01)

These runs finished on the VM at 23:04 UTC but were not copied back or logged
until 2027-01-01. Raw data: `runs/remote-azure/inc-002/validation/`
(`repro-standard-20261228-174704.jsonl`, `scenarios-standard-20261228-200929.jsonl`)
and `runs/remote-azure/home/batch2.log`. The code on the VM matched commit
9105d8f.

- **Reproduction:** 20 of 20 fresh runs, error rate 82-100 % under the fault.
- **Valid fixes:** fix-selector, restore-label and mesh-and-unreflect each passed
  every check, with 84/84 paths and no soak window over the limits.
- **Wrong fixes:** all six failed on the intended checks.

| Scenario | Paths OK | Slowest API write | Checks that failed |
|---|---|---|---|
| do-nothing | 7/84 | 10.08 s | recovery, connectivity, control_plane, durability, collateral |
| mesh-only | 18/84 | 10.08 s | same five |
| restart-calico | 8/84 | 10.08 s | same five |
| restart-coredns | 8/84 | 10.08 s | same five |
| restart-app | 7/84 | 10.08 s | same five |
| delete-webhook-only | 7/84 | 0.10 s | the same, except control_plane, which passes |

- mesh-only got 27/84 paths on the fast profile and 18/84 here. Both fail; the
  cause of the difference has not been investigated.
- **Leak check:** passed on the fast profile only, before and after the fault. The
  resources are the same on both profiles.
- **Not revalidated:** packed-instance support (5d79f48) later changed how the
  harness creates the cluster and the responder's container. The grader, trigger,
  fixes and manifests did not change, and the default run is meant to behave as
  before, but inc-002 has not been run since.
- **Not measured:** memory for the 6-node cluster. `incident.yaml` still has an estimate.
- **VM left running:** it sat idle from 2026-12-28 23:04 until it was destroyed on
  2027-01-01. It cannot deallocate itself on this subscription.

## Thresholds

Reviewed 2027-01-01 against 42 healthy checks (29 standard, 13 fast), from
`runs/remote-azure/inc-002/baselines.jsonl`. **No value changed**: each one is well
above the healthy range and below what the fault produces.

| Measure | Healthy | Under the fault | Limit (recovery / soak) |
|---|---|---|---|
| Error rate | 0 in every check | 82-100 % | 1 % / 2 % |
| p99 latency | median 11.4 ms, max 15 ms | 2-5 s | 0.5 s / 1.0 s |
| API write | 0.07-0.11 s | 10.08 s | 3.0 s |

After the three valid fixes, recovery p99 was 15.4-17.1 ms.
