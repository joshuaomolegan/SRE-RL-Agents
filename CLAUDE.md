# CLAUDE.md

## Project

We build executable environments for training and evaluating AI agents on SRE incident investigation and mitigation. Each environment runs a small but real system, triggers a fault based on a real incident, gives an agent operator access, and grades the result.

The long-term goal is an agent that converts public postmortems into these environments automatically. Hand-built incidents come first, to learn what that converter must produce. Do not start on the converter, RL training, or a generic framework until asked.

## Principles

1. **Rebuild the causal skeleton, not the company.** Preserve the trigger, latent condition, propagation, misleading symptoms and valid mitigations. Simplify everything else.
2. **Use real mechanisms.** Symptoms must come from the actual fault in real software. Never fake logs, metrics or errors to imitate it.
3. **Grade outcomes, not commands.** Any safe fix that restores service durably should pass.
4. **Validate by running.** An incident works only when its checks have run and passed. Never report an unrun check as passing.
5. **Extract shared code late.** Share code once two incidents need it, not before.

## Layout

```
incidents/<id>/
  incident.yaml     # metadata: sources, resources, time limits, access level
  alert.md          # the only briefing the agent receives
  SPEC.md           # causal chain, fidelity notes, valid and invalid fixes (hidden)
  BUILD_LOG.md      # gaps in the source and how we filled them (hidden)
  environment/      # manifests, app code, telemetry
  fault/            # trigger (hidden)
  solutions/        # reference fix and alternative valid fixes (hidden)
  negative/         # wrong fixes that must fail (hidden)
  grader/           # outcome checks (hidden)
common/             # code used by at least two incidents
docs/incident-format.md  # required keys, scenario expectations, CLI, fix execution rules
```

Incident ids and all names the agent can see must be neutral. They must not reveal the source company or the root cause.

## Incident lifecycle

Every incident supports these steps, each runnable on its own:

`setup -> healthy check -> trigger fault -> symptom check -> agent or scripted fix -> grade -> teardown`

- Setup starts from a fresh environment and confirms health before the fault.
- Wait on observable conditions with a timeout. Do not use fixed sleeps as a substitute for readiness.
- Report infrastructure failure separately from task failure. A broken environment is never a score of 0.
- Teardown removes only resources this project created.

## Agent boundary

- The agent sees the alert, its permitted tools, and the running system. It never sees hidden files, the trigger, or the grader.
- Run the grader and the load generator outside the cluster and outside the agent's reach.
- Check for leaks in resource names, labels, annotations, events, image contents, environment variables and shell history.
- Give the agent enough access to fix the incident, and record that access in `incident.yaml`.
- Local `kind` clusters are not a security boundary: cluster-admin or node access can reach the host. Run untrusted agents only on a disposable VM. Never mount the Docker socket or host credentials into the agent's environment.

## Grading

- Prefer deterministic checks of system state. Do not use an LLM judge for mitigation.
- Check all of: service recovery under fresh load, durability over a soak period, data integrity, and collateral damage.
- Record a result and evidence for each check, not only an overall pass or fail.
- Set thresholds from measured healthy baselines, and note how each was chosen.
- If a valid fix fails, repair the grader. Do not narrow the task to match the grader.

## Definition of done

1. The fault reproduces in 20 of 20 fresh runs. Use 3 runs while iterating.
2. The reference fix and at least one different valid fix pass.
3. Doing nothing and every script in `negative/` fail, for the intended reason.
4. Service stays healthy through the post-fix soak.
5. The leak check passes.
6. `SPEC.md` and `BUILD_LOG.md` are complete.

Save raw validation results, including failed runs. If a target is missed, report the real number. Do not weaken a check or threshold to make it pass without asking.

## Build log

Update `BUILD_LOG.md` as you work, not at the end. For each gap record:

- what the source did not say
- what we chose, and why
- whether it is a **source fact**, an **inference** or an **invention**
- how we verified it
- whether a converter could have made this choice automatically

Also log failed approaches and any point that needed human judgement.

## Sources and confidentiality

- Use only public sources, and link them in `SPEC.md`. Read the original write-up where one exists.
- Never add an employer's or customer's internal incidents, code, tooling or non-public knowledge. If something looks internal, stop and ask.
- Summarise postmortems in our own words.
- Check the licence before copying third-party code, manifests or data.

## Engineering conventions

- Python 3.12+ managed with `uv`, type hints, `ruff` and `pytest`. Use shell only for short glue.
- Pin image, chart, Kubernetes and dependency versions.
- Keep each incident runnable on one development machine, and document its CPU and memory needs.
- Check current official docs for version-dependent behaviour instead of relying on memory.
- Make small commits, each covering one logical change. Do not push unless asked.

## Working style

- Plan before starting a new incident or changing the shared incident format.
- Ask when a choice changes what an incident teaches or how it is graded. Otherwise choose a simple default and log it.
- When something fails, find the cause before adding retries or longer timeouts.
- Say plainly when fidelity is weak or an incident may not be worth keeping.

## Cloud experiments

- Always run `terraform plan` first and summarize resource count + VM size before applying.
- Never modify `vm_size`, `disk_gib`, or add extra VMs without asking.
- Always run `terraform destroy -auto-approve` as the final step of every experiment, even if the experiment fails.

## Commands

Run from the repo root. `uv sync` once first. State and raw results go to `runs/` (git-ignored).

Incident 1 (`inc-001`). Each step runs on its own; exit 0 = pass, 1 = task fail, 2 = infra error, 3 = fault did not reproduce.

```bash
uv run python incidents/inc-001/run.py setup --profile fast   # or standard (default)
uv run python incidents/inc-001/run.py check-healthy
uv run python incidents/inc-001/run.py trigger                # waits for the scheduled time; --now to skip
uv run python incidents/inc-001/run.py check-symptoms
uv run python incidents/inc-001/run.py shell                  # responder's shell (oncall container)
uv run python incidents/inc-001/run.py fix <scenario>         # scripted fix, e.g. reference, delete-job-only
uv run python incidents/inc-001/run.py grade
uv run python incidents/inc-001/run.py teardown [--images]    # --images also removes images we built
uv run pytest && uv run ruff check .
```

Validated on an Azure VM (2026-12-27): all steps above, `leak-check`, `validate-repro --runs 20` and `validate-scenarios` (standard profile). The oncall shell was used through `fix`; the interactive `shell` command itself has not been exercised.
Long validation needs the machine awake on AC power, or the remote VM: see `infra/remote/README.md` (Azure tested; AWS module validated but never applied).
