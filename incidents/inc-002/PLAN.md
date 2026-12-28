# inc-002 build plan (hidden; superseded by SPEC.md once built)

Blocked on: the source text (BUILD_LOG "Source status"), and the mesh-only
grading decision.

## Environment

- kind 1 control-plane + 3 workers (~2.3 GiB with Calico; budget 4 GiB with
  the app). Calico as in the spike, set up in the order the spike showed.
- App: a small storefront with 3 services spread across workers by
  anti-affinity (web → catalog → a Redis-backed cart). Every user request
  crosses nodes, as in a real cluster. NodePort on every node.
- Telemetry: Prometheus (app request metrics, Calico Felix metrics),
  application logs. No fake signals: DNS errors, timeouts and Ready-but-broken
  calico-node all come from the real fault.
- Trigger: a "control-plane upgrade" step that relabels nodes to the current
  convention and removes the legacy role label, as the upgrade did. Whether
  the alert mentions the upgrade depends on what the post says responders knew.

## Grading (outside the cluster)

- Recovery: external load on every node's NodePort; error rate and p99 against
  measured baselines.
- Connectivity: a pod-to-pod matrix over every node pair, plus control-plane
  host network to pods. DNS from every node, repeated. Probe pods are created at
  grade time, so they are new pods.
- Durability: soak, including a relabel or a calico-node restart during the soak?
  To decide: it would catch fixes that do not persist.
- Collateral: no CNI change, encapsulation still off, no nodes removed, app data
  (cart) intact.

## Scenarios

- pass: `restore-label` (reference), `fix-selector`, `mesh-and-unreflect`.
- measure until decided: `mesh-only`.
- fail: `do-nothing`, `restart-calico`, `restart-coredns`, `restart-app`.

## Shared code

The second incident triggers extraction (docs/incident-format.md): the lifecycle
runner, load generator, leak check, grader result format and the remote
infrastructure move to `common/`, each in its own commit, followed by a fast
inc-001 scenario run to show nothing broke.
