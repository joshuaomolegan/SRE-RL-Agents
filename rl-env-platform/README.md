# rl-env-platform

Runs the incidents in `incidents/` as RL rollouts: many at once on one machine,
packaged as [Harbor](https://pypi.org/project/harbor/) tasks, and trained on with
[verl](https://github.com/verl-project/verl). [DESIGN.md](DESIGN.md) has the reasoning.

```
verl trainer (GPU machine)                      environment VM
  IncidentAgentLoop  --- SSH tunnel, HTTP --->  sre_rl.service (127.0.0.1:8700)
  uses the Harbor task, environment, verifier     slot 1: cluster + oncall box
                                                  slot 2: ...
harbor run --------------------------------->     grader and trigger stay on the host
```

| Path | What it is |
|---|---|
| `sre_rl/service.py` | Runs each rollout through the incident's `run.py`; one slot per rollout |
| `sre_rl/harbor_env.py` | Harbor environment, and a verifier that asks the service to grade |
| `sre_rl/export_tasks.py` → `tasks/` | Incidents as Harbor tasks (generated, committed) |
| `sre_rl/verl_loop.py` | verl agent loop with two tools, `bash` and `submit` |
| `train/run_grpo.sh` | GRPO with LoRA on Qwen3-8B (needs a GPU) |
| `train/cpu_rollout.py` | verl's real rollout worker without a GPU |

## Rules it keeps

- An infrastructure error is never a score. The service reports `infra_error`, the
  verifier raises, and verl's async trainer replaces the prompt. Use
  `colocate_async` or `separate_async`; verl's `sync` mode does not replace it by default.
- The time limit counts from the fault, and the service enforces it. When the turn
  ends, the responder's container is paused, so nothing it left running can act.
- The service has no authentication and listens on loopback only. Use an SSH tunnel.
- Rollouts on one VM share a kernel. inc-002's responder can still get root on
  the machine through `calico-node`, so recycle the VM if a rollout does that.

## Status, 2026-12-28

| Piece | State |
|---|---|
| Harbor oracle on inc-001 (fast) | Passed: reward 1.0, 5 of 5 checks, 8m38s |
| Two inc-001 instances at once through verl's rollout worker (fast) | Passed: both 1.0, 581 s for the pair. A script supplied the actions, not a model |
| Cancel, and cleanup after the service is killed | Passed on real clusters |
| inc-002 through the service or Harbor | **Not run.** A Mac with 4 GB of free disk could not hold it |
| A rollout driven by a model | **Not run.** It must happen on a disposable VM |
| `firewall.sh` | **Not run** |
| More than two rollouts on one machine | **Not measured.** The resource group's `allow-only-small-vms` policy refused the D32as_v7 |
| A GRPO training step (`run_grpo.sh`) | **Not run.** The Azure subscription has no VM GPU quota |

inc-001 took about 135 s from request to ready in the paired run, and 351 s to
grade on the fast profile. Grading is now the longest step.

## Use

```bash
# environment VM
uv run python incidents/inc-001/run.py prepare        # once per incident
sudo infra/remote/firewall.sh                         # Linux only
cd rl-env-platform && uv run python -m sre_rl.service --slots 4

# Harbor: the oracle agent plays the reference fix
export HARBOR_TELEMETRY=off
uv run harbor run -p tasks/inc-001 -a oracle -n 4 -y -o ../runs/harbor \
  --env sre_rl.harbor_env:IncidentEnvironment \
  --verifier sre_rl.harbor_env:HostGraderVerifier --ek profile=fast

# trainer machine: a verl 0.10.0 checkout, with harbor==0.32.0 in its environment
ssh -N -L 8700:127.0.0.1:8700 <user>@<environment-vm> &
VERL_DIR=~/verl train/run_grpo.sh
```

Every rollout leaves its commands, outputs, step timings and grade in
`runs/rollouts/<id>/`.
