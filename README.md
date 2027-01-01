# SRE-RL-Agents

Executable environments for training and evaluating AI agents on SRE incident
investigation and mitigation.

Each environment is built from a public postmortem. It runs a small but real system
in a local [kind](https://kind.sigs.k8s.io/) cluster and triggers the same kind of
fault that caused the incident. It then gives an agent operator access through an
on-call shell and grades the result by checking the state of the system. The logs,
metrics and errors the agent sees come from the real fault. None of them are faked.

The long-term goal is an agent that turns public postmortems into environments like
these automatically. This repository is the first step: a few incidents built by
hand, to learn what such a converter would have to produce.

## Incidents

| Id | Based on | What happens | Status |
|---|---|---|---|
| [`inc-001`](incidents/inc-001) | GoCardless, [Zero-downtime Postgres migrations: the hard parts](https://gocardless.com/blog/zero-downtime-postgres-migrations-the-hard-parts/) | A schema migration waits for a lock held by a long-running transaction. Every query that touches the same table queues behind it, the API's connection pool fills up, and requests time out. | Validated |
| [`inc-002`](incidents/inc-002) | Reddit, [You Broke Reddit: The Pi-Day Outage](https://www.reddit.com/r/RedditEng/comments/11xx5o0/you_broke_reddit_the_piday_outage/) | A Kubernetes upgrade removes a node label that Calico's route reflector configuration depends on. Pods on different nodes lose their routes to each other, and most of a storefront's requests fail. | Built; validation pending |

Each incident directory holds a neutral `alert.md`, which is the only briefing the
agent gets. It also holds a `SPEC.md` that explains the causal chain and the
simplifications we made, and a `BUILD_LOG.md` that lists where the source was silent
and what we chose to do about it.

**inc-001** passed its definition of done on 2026-12-27, on an Azure VM. The fault
reproduced in 20 of 20 fresh runs, and all 9 scripted fix scenarios (valid fixes and
wrong ones) produced the expected grade.

**inc-002** was validated on 2026-12-28, on an Azure VM. The fault reproduced in
20 of 20 runs, and all 9 scenarios gave the expected result. It has not been rerun
since support for several copies on one machine was added.

## How an incident runs

```
setup -> healthy check -> trigger fault -> symptom check -> fix -> grade -> teardown
```

Each step can be run on its own. Exit codes are `0` for pass, `1` for a task
failure, `2` for an infrastructure error, and `3` when the fault did not
reproduce. A broken environment is never counted as a score of 0.

The grader checks the system, not the commands the agent typed. Any safe fix that
restores service should pass. Both graders check recovery under fresh load,
durability over a soak period, data integrity and collateral damage. Each also has
checks of its own: inc-001 checks that the statements run survived, and inc-002
checks cross-node connectivity, control-plane write latency and the time limit. Every
check records its evidence. Every threshold comes from a measured healthy baseline, or
is marked as a choice with its reason.

## Try it

You need Docker, `kind`, `kubectl` and [`uv`](https://docs.astral.sh/uv/). inc-001
needs about 2 CPUs, 3 GiB of memory and 4 GiB of disk. inc-002 has six kind nodes, and we
estimate it needs 4 CPUs and 6 GiB of memory; that figure has not been measured.

```bash
uv sync
uv run python incidents/inc-001/run.py setup --profile fast   # fast is for iterating
uv run python incidents/inc-001/run.py check-healthy
uv run python incidents/inc-001/run.py trigger --now
uv run python incidents/inc-001/run.py check-symptoms
uv run python incidents/inc-001/run.py fix reference          # scripted fix; `shell` opens the responder's shell
uv run python incidents/inc-001/run.py grade
uv run python incidents/inc-001/run.py teardown
```

The `shell` command itself has not been exercised; the scripted fixes run in the same
container. Run `uv run pytest && uv run ruff check .` for the tests and lint. State and raw
results go to `runs/`, which git ignores.

Local kind clusters are not a security boundary, because cluster-admin or node
access can reach the host. Run an untrusted agent only on a disposable VM.
[`infra/remote`](infra/remote/README.md) has Terraform and scripts for one on Azure
(tested) or AWS (validated but never applied).

## Layout

| Path | What it holds |
|---|---|
| `incidents/<id>/` | One incident: `incident.yaml`, `alert.md`, `SPEC.md`, `BUILD_LOG.md`, the system under test, the fault, reference and alternative fixes, wrong fixes that must fail, and the grader |
| `common/` | Code that at least two incidents use: the cluster harness, the leak scanner, numbered instances for running copies side by side |
| `docs/incident-format.md` | What every incident must provide |
| `infra/remote/` | A disposable cloud VM to run incidents and agents on |
| `rl-env-platform/` | Runs incidents as RL rollouts, several at once on one machine, as [Harbor](https://pypi.org/project/harbor/) tasks, with a [verl](https://github.com/verl-project/verl) agent loop. See its [README](rl-env-platform/README.md) and [DESIGN.md](rl-env-platform/DESIGN.md) |
| `CLAUDE.md` | The project's working rules |

## Rollout platform: what has run

The pieces in `rl-env-platform/` are real, but only part of them has been exercised.

- **Has run:** the Harbor oracle agent on inc-001 (reward 1.0), two inc-001 instances
  at once through verl's rollout worker with a script supplying the actions, and
  cancellation and cleanup on real clusters.
- **Has not run:** inc-002 through the platform, a rollout driven by a model, the
  firewall script, more than two rollouts on one machine, and a GRPO training step.

The details and reasons are in the [platform README](rl-env-platform/README.md).

## Read this before using the incidents for evaluation

This repository is public, and it contains the hidden parts of each incident: the
specs, the reference fixes, the wrong fixes and the graders. Anyone, including a
future model's training data, can read them. Treat these incidents as examples and
training material. If you need a held-out evaluation, build incidents that you keep
private.

## Sources and licence

Every incident uses public sources only, linked in its `SPEC.md`. The postmortems
are summarised in our own words. The repository has no licence yet, so by default
all rights are reserved.
