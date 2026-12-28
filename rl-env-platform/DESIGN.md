# From incident replicas to RL environments

Status: design note, 2026-12-28. Written so this folder can become its own repo.
Partly built since: see README.md for what exists and what has run. The user
chose Harbor for tasks and verl for training, which overrides §4 items 2 and 3.
§3 lists verl's costs: we wrote the agent loop and environment lifecycle ourselves. The numbers in §1 come from the two
incident replicas in the SRE-RL-Agents repo (inc-001: Postgres lock queue;
inc-002: Calico route reflectors), measured on one Azure `Standard_D4s_v7`
(4 vCPU, 16 GiB, about $0.20 per hour).

Contents:

1. What we have, and what an RL environment needs
2. The environment contract
3. RL library options
4. Recommendation
5. Infrastructure for creating and iterating on environments
6. Difficulty calibration
7. Risks and open questions

---

## 1. What we have, and what an RL environment needs

Each replica already runs the steps an RL episode needs, as separate commands:

| Episode phase | Existing step | Measured cost |
|---|---|---|
| reset | `setup` → `check-healthy` → `trigger` → `check-symptoms` | inc-001 ~2 min; inc-002 ~4 min, 6 kind nodes, ~4.9 GiB |
| observation 0 | `alert.md`, rendered per run | — |
| actions | shell commands in the responder container (`oncall`), with fixed RBAC | inc-002: each API write takes ~10 s under the fault |
| episode end | agent stops, or hits the profile's time limit (now enforced by the harness) | 4 min (fast) to 20 min (standard) |
| reward | `grade` → `results.json` (per-check evidence) and `reward.json` (0/1) | ~3 min (fast) to ~8 min (standard soak) |
| infra failure | exit code 2, kept separate from task failure | — |

So the main problem is not reaching reward. It is turning a single-tenant job
that takes 10–35 minutes and 5 GiB into a rollout that a trainer can run
hundreds of times at once. These pieces are missing:

1. **A step interface.** Today a scripted fix runs as one file. An agent needs a
   tool call that runs one command in the responder container and returns
   truncated stdout and stderr, an exit code and the elapsed time. Per-command
   timeouts are also needed.
2. **A tool schema for the model.** Mostly `bash`, perhaps also `read_file` and
   `submit`. Keep it small and the same for every incident, so the policy learns
   SRE work rather than a tool API.
3. **Episode control.** A turn or token budget as well as wall-clock time, and an
   explicit "I'm done" action, so the episode does not have to run out its time.
4. **Parallel, isolated instances.** One kind cluster per rollout. A 16 GiB VM
   fits about 2 inc-002 instances or 4–5 inc-001 instances. Each instance needs
   its own cluster name, ports and run directory; today both incidents assume
   fixed names and host ports.
5. **Fast reset.** About 4 minutes of setup per rollout is the largest fixed cost
   (§5.2).
6. **Asynchronous reward.** The grader's soak adds minutes after the agent stops.
   The trainer must accept rewards that arrive late, and ideally score a rollout
   while the next one runs.
7. **Reward that is safe to train on.** Infra errors must produce no sample,
   never reward 0. Rewards must be deterministic, and every incident needs an
   audit for shortcuts (§6.4).
8. **Variation.** One replica is one task. Training needs many variants per
   incident, so the policy learns the diagnosis rather than the answer (§5.4).
9. **Trajectory storage.** Every command, output, timestamp, the token stream and
   the grader evidence, kept per rollout and replayable.
10. **A security boundary.** The policy model is untrusted code with
    cluster-operator rights, and kind is not a boundary. Rollouts must run on
    disposable VMs (or microVMs) with egress limits and no cloud credentials.

## 2. The environment contract

Define one contract, owned by this platform, that every incident implements.
Write adapters for each RL library on top of it. Then the choice of library stays
reversible.

```python
class IncidentEnv(Protocol):
    def reset(self, seed: int, variant: dict) -> Observation      # setup..symptoms; returns alert
    def step(self, action: ToolCall) -> StepResult                 # run one command in the responder box
    def finish(self) -> None                                       # agent submits, or budget hit
    def reward(self) -> Reward                                     # grader: checks + evidence; may be slow
    def close(self) -> None                                        # teardown, archive trajectory
```

Rules for the contract:

- `reward()` returns `{"value": 0|1|None, "checks": [...], "infra_error": str|None}`.
  `None` means "drop this sample".
- Partial credit is a separate, optional field. Binary outcome reward is the
  default. We want "service restored durably without damage", not the number of
  checks passed: a fix that restores traffic but disables the policy must not
  score 6 out of 7.
- Each incident declares its resources and timings (already in `incident.yaml`),
  so a scheduler can pack instances onto machines.
- The contract maps closely onto Harbor's task layout (instruction, environment,
  verifier, reward file). The incident format already keeps that mapping
  (docs/incident-format.md).

## 3. RL library options

Checked against official docs, PyPI and GitHub on 2026-12-28, through a fetch
tool that summarises pages. Items marked *(unverified)* could not be confirmed.
Recheck versions before building: several of these APIs changed during 2026.

Our constraints decide the comparison:

- Episodes are slow and expensive: 2–4 min reset, up to 20 min of agent time and
  a multi-minute grader. A synchronous trainer leaves GPUs idle for about
  30 minutes per step. **The trainer must run rollouts asynchronously and
  tolerate stale (off-policy) samples.**
- An environment is a whole VM running kind, not a Docker container.
  **The library must accept a custom or remote environment backend.**
- Reward comes from an external, deterministic grader. **The library must let us
  supply that reward, without forcing an LLM judge.**

### 3.1 Environment and task layers

These define how a task is packaged and run. They are not trainers.

| Option | How we would plug in | Pros | Cons |
|---|---|---|---|
| **Harbor** 0.31 (Apache-2.0) | Each incident becomes a Harbor task (`instruction.md`, `task.toml`, `environment/`, `solution/`, `tests/`). A custom `BaseEnvironment` (`start`, `stop`, `exec`, upload/download) wraps our `run.py` on a VM. | Becoming the common task format: SkyRL, verifiers, Tinker recipes, rLLM and Fireworks consume it. Our layout already maps onto it. ATIF trajectory format. Multi-dimensional `reward.json`. | Docker-first: no Kubernetes or VM example, so we write the backend. ATIF has no token ids (the RL path captures them at a proxy). |
| **verifiers** 0.5.2 (MIT, Prime Intellect) | A `Taskset` with `TaskResources`, async `setup`/`finalize`, `@vf.reward` functions, and a `custom` runtime (`start`/`exec`/`cleanup`). | Isolated scoring in a separate sandbox matches our "grader outside the agent's reach" rule. Separate timeouts for setup, agent and scoring. Reads Harbor tasks. Feeds prime-rl and Prime's hosted training. | The v0 API was deprecated during 2026, so expect more churn. No Kubernetes or bring-your-own-VM runtime documented. |
| **NeMo Gym** 0.7.1 (Apache-2.0) | Our grader becomes a "resources server" next to agent and model servers. | Trainer-agnostic (NeMo RL, verl, others). Can re-score saved rollouts offline. Captures token ids per call. | Oriented to NVIDIA and Slurm. Heavy for a small team. |

### 3.2 Trainers

| Option | Fit for slow, remote environments | Pros | Cons |
|---|---|---|---|
| **Tinker** (managed API; cookbook Apache-2.0) | Async `Env.step()`, groups, "off-by-K" async (`max_steps_off_policy`). There is a Harbor RL recipe. | No GPU operations: we write the loop, they run training. Pay per token. The same code runs on our own GPUs through SkyRL's Tinker-compatible backend. | LoRA only. Usage cost grows with token volume. No in-flight weight updates. |
| **SkyRL** 0.3 (Apache-2.0) | Fully async, in-flight weight updates, official Harbor integration. `BaseTextEnv` is synchronous text in, text out, so the environment handles its own concurrency. | Moves between Tinker and own GPUs without changes. Used for long-horizon agent recipes. LoRA. | Remote environments not documented. Smaller project than verl. |
| **prime-rl** (Apache-2.0) | "Fully async RL", with documented staleness controls. Pairs with verifiers. | Scales from 2 GPUs to large clusters. LoRA. Also available as hosted training (Prime Lab). | Ties us to the verifiers API. Algorithm list not checked *(unverified)*. |
| **rLLM** (Apache-2.0) | Async training; sandbox snapshots and warm pools; backend chosen by flag (verl, Tinker, Fireworks). | Built DeepSWE, a long-horizon SWE agent. Backend portability. | API moved to decorators in 2026. LoRA support *(unverified)*. |
| **verl** (Apache-2.0) | Async trainers in recipes and experimental modules. `AgentLoopBase` with token-in, token-out generation. | The most widely used. Many algorithms (PPO, GRPO, GSPO, DAPO, RLOO and more). Scales to very large models. | We would write the agent loop, the environment lifecycle and timeouts ourselves. Heavy to run. |
| **OpenRLHF** (Apache-2.0) | Agent mode with `reset`/`step`; async queue with a staleness limit; partial rollouts. | Simple interface. Mature. | No sandbox or remote-environment layer. |
| **NeMo RL** 0.7 (Apache-2.0) | Async GRPO with replay buffers; pairs with NeMo Gym. | Many algorithms; Megatron scale. | NVIDIA-oriented and heavy. |
| **AReaL** 2.0, **slime**, **ROLL** (Apache-2.0) | All fully async; AReaL trains an existing agent by changing its `base_url`. | Designed for long-tail agent rollouts. | Less documentation in English (ROLL, slime). Fewer outside users at our scale. |
| **Agent Lightning** 1.0 (MIT) | Its rollout controller launches agents **as Kubernetes Jobs**; verl trains. | Closest to "each rollout is a Kubernetes workload". | Our environment is a whole cluster, not one pod, so this helps the fleet layer rather than solving it. |
| **TRL** 1.20 (GRPOTrainer) | `environment_factory` with `reset`, tools and `get_reward`; OpenEnv for remote environments; a separate `AsyncGRPOTrainer`. | Familiar; LoRA/QLoRA; good for small experiments. | Designed for short tool episodes. The async trainer is not well documented. |
| **ART** 0.5 (OpenPipe) | Builds trajectories around an OpenAI-compatible client. | The easiest way to wrap an existing agent. | Synchronous: inference pauses during training. Built around LLM-judge rewards. |

Hosted RL services: OpenAI's self-serve fine-tuning, including reinforcement
fine-tuning, was shut down on 15 December 2026. Fireworks deprecated managed
RFT and moved RL to its Training API, which accepts remote environments through
Eval Protocol and has a Harbor-based agentic RL cookbook. Prime Lab and Tinker
are the other managed options.

How other teams provision environments for SWE and terminal agents:

- DeepSWE moved from Docker to Kubernetes after thousands of containers crashed
  dockerd; it ran 512 containers per training step.
- NeMo Gym's SWE study ran the final tests in a fresh container, and found
  that 4 steps of staleness was too off-policy for SWE.
- SWE-smith cut image storage from about 6 TB to about 295 GB by sharing
  images per repository.
- Several teams pre-pull all images and use warm pools.

Our environments are heavier than any of these, about 5 GiB and a VM each,
so we should expect lower concurrency and rely more on warm pools and
snapshots (§5.2).

## 4. Recommendation

1. **Package each incident as a Harbor task, with our own VM backend.** Write
   one `BaseEnvironment` that claims a warm VM instance, runs `run.py`'s steps,
   and runs the grader outside the agent's container. Harbor is the format most
   trainers now read, and our incident layout already maps onto it, so this
   keeps every trainer option open. If verifiers' isolated scoring turns out to
   be easier to wire up, use it instead; it also reads Harbor tasks.
2. **First experiments: Tinker.** It needs no GPU cluster, it has async
   environments and a Harbor recipe, and SkyRL can run the same code on our own
   GPUs later. LoRA-only training is acceptable for a first test of whether these
   tasks give a learning signal.
3. **Own GPUs: SkyRL or prime-rl.** Choose SkyRL if we keep the Harbor and Tinker
   code path, and prime-rl if we adopt verifiers. Both are async. Use verl only if
   we need an algorithm or a scale the others lack.
4. **Do not use for this:** synchronous trainers (ART, TRL's default
   GRPOTrainer) and OpenAI RFT, which has been discontinued.
5. **Test before committing.** No framework documents episodes of 30 minutes or
   more. Before choosing, run a small trial: 2 incidents, 4 rollouts each,
   through the chosen stack. Check timeouts, staleness limits, and how dropped
   (infra-error) rollouts are handled.

## 5. Infrastructure for creating and iterating on environments

### 5.1 An environment SDK (most of it exists in `common/`)

- Lifecycle runner, exit codes, scripted-fix runner with a time limit,
  validation loops, open-loop load, leak scanner. These were extracted after two
  incidents.
- Still to add: per-instance naming and ports, the step and tool interface, the
  `IncidentEnv` adapter, and a library of cluster templates (single node, multi-node
  with a CNI, an HA control plane, a database). New incidents should start from
  a template, not from a blank kind config.
- An `incident new <id>` scaffold that creates the layout, a stub SPEC and
  BUILD_LOG, and empty scenario lists.

### 5.2 Fast reset

Setup takes most of the reset time. Options, roughly in order of effort:

1. **Warm pools.** Keep N instances that have finished `setup` and
   `check-healthy`, and are waiting just before the trigger. A rollout claims
   one, and it is torn down afterwards (never reused). This removes setup from
   rollout latency but not from cost. It is simple and works now.
2. **Prebaked node images.** Build kind node images with every container image
   preloaded (Calico, Redis, the app), plus CRDs and manifests applied on first
   boot. This cuts out image pulls and `kind load`, which probably brings setup to
   under half its current time; measure it.
3. **Snapshot and restore of a healthy cluster.** Snapshot the VM or microVM
   (Firecracker, Cloud Hypervisor, cloud disk snapshots) just before the trigger.
   Restore gives a warm cluster in seconds. This is the largest gain and the most
   work. Clocks, certificates and leases must survive the restore, and that needs
   testing per incident. A restored cluster must still pass `check-healthy`.
4. **Smaller topologies where fidelity allows.** inc-002 needs several nodes and
   an HA control plane; inc-001 needs one node. Record the minimum topology per
   incident in `incident.yaml`.

Rule: whatever the reset method, `check-healthy` and `check-symptoms` still run
on every rollout. A rollout whose fault did not reproduce is dropped, not scored.

### 5.3 A fleet of disposable workers

- A pool of VMs (cloud or bare metal) running an "instance agent" that accepts
  "start instance of incident X, variant V, seed S", exposes the step API, and
  returns the trajectory and reward. Destroy or reimage a VM after every K
  rollouts, and after any rollout that touched the host.
- The scheduler packs instances by declared memory and CPU, keeps warm pools per
  incident, and reports utilisation and cost per rollout.
- The trainer talks to the fleet over HTTP or gRPC, so trainer GPUs and
  environment CPUs scale separately. This is the pattern most agentic RL stacks
  use for slow environments.
- Security: no cloud credentials on workers (we already hit the managed-identity
  issue), egress limited to package mirrors and the trainer endpoint, and no
  Docker socket in the responder container (CLAUDE.md).
- A cost estimate to check early: an inc-002 rollout uses half a D4-class VM
  for about 10–35 min, so roughly $0.02–0.06 in environment compute. Model inference
  will probably cost more.

### 5.4 Variation generators

One replica is one task. Per incident, generate variants that keep the causal
chain and change everything else:

- names (namespaces, services, nodes, labels), app shape, data size, the time of
  the trigger, which nodes are involved;
- mechanism variants that teach the same diagnosis (inc-002: other selector
  labels, different BGP topologies, a different webhook; inc-001: other DDL
  statements that need `ACCESS EXCLUSIVE`, other long-running holders);
- distractors: unrelated noisy alerts, a recent unrelated deploy, red-herring
  logs. These must come from real activity, not fake log lines (principle 2).

Every variant must pass the same validation as the base incident (§5.5). That is
why variants should be generated from parameters, not written by hand.

### 5.5 Continuous validation

Turn the definition of done into CI:

- On every change to an incident or to `common/`: unit tests, a fast
  `validate-scenarios` run, and the leak check.
- Nightly, on the fleet: standard-profile `validate-repro` (20 runs) and every
  scenario, for every incident and a sample of its variants. Store raw results
  and alert on any drop in the reproduction rate.
- Track flakiness per check. A check that fails in 1 of 20 healthy runs breaks
  the reward, and must be fixed or its threshold re-derived from baselines.

### 5.6 Tools for looking at rollouts

- A trajectory viewer: commands, outputs and timestamps, next to a timeline of
  cluster state (BGP routes, error rate, lock waiters) and the grader evidence.
- Replay: rerun a recorded trajectory's commands against a fresh instance, to
  check that a pass is deterministic and to reproduce a suspected shortcut.
- A results store: one row per rollout (incident, variant, seed, model, reward,
  checks, cost, durations), which you can query when calibrating difficulty.

## 6. Difficulty calibration

The goal is tasks that a policy solves sometimes: neither 0 % (no learning signal
under GRPO-style methods) nor ~100 % (no signal either).

### 6.1 Measure pass rates before training

- Run k attempts (k = 8–16) per variant with 2–3 reference models of different
  strength, through the same agent loop and tools the policy will use.
- Report pass@1 and pass@k per incident and variant, with confidence intervals.
  Twenty attempts give an interval of about ±20 percentage points, which is
  enough to sort tasks into bands, not to rank close ones.
- Target band for training: roughly 10–70 % pass@1 for the policy's starting
  model. Below the band, keep the task for evaluation. Above it, make it harder
  (§6.3).

### 6.2 Check that tasks measure what we think

- **Solvability:** every incident has a passing reference fix; that is already in
  the definition of done.
- **Cause, not luck:** read a sample of passing trajectories. Did the agent find
  the cause, or stumble on it (for example by restarting everything)? Wrong
  fixes must already fail; add a negative scenario for every lucky way to pass that you find.
- **Failure modes:** sort failing trajectories into categories: never found the
  cause; found it but the fix was incomplete (inc-002 mesh-only); fix caused
  damage (deleted the policy); ran out of time. These categories show whether a
  task is hard for the right reasons.

An LLM can help sort and summarise trajectories. It must not decide rewards.

### 6.3 Difficulty levers per incident

Adjust these, then re-measure:

- information in the alert (inc-002 names the upgrade; a harder variant does not);
- how loud the misleading symptoms are, and how many distractors there are;
- the time limit and turn budget;
- tool access (`calicoctl` present or not; read-only phases);
- how many steps the fix needs (one patch, or three coordinated changes);
- topology size (more nodes means more places to look).

Record each lever as a variant parameter. Then difficulty becomes a property you
can query, not a hand-tuned file.

### 6.4 Shortcut and reward-hacking audit

Before an incident is used for training, try to break it:

- Could the agent pass without fixing the cause? For example by pinning
  workloads to one node, creating its own pods in the grader's namespace, or
  editing objects the grader reads.
- Could it read hidden material: grader code, trigger code, run directories,
  host files? Run the leak check, plus a "red team" agent prompted to find the
  answer by any means.
- Does the reward depend on lucky timing (a retry falling inside the recovery
  window, as inc-001's `lock-timeout-only` showed)?

Every shortcut found becomes a negative scenario, and is rerun nightly.

## 7. Risks and open questions

- **Throughput.** At 10–35 minutes per rollout, a GRPO group of 16 for one
  prompt costs 3–9 VM-hours of environment time. Asynchronous training and warm
  pools matter more than trainer throughput.
- **Few tasks.** Two incidents, even with variants, are far too few for training.
  They are enough to build and test the pipeline. The converter that turns
  postmortems into environments is what increases the number of tasks, and it
  should only be started once this pipeline works end to end.
- **Sparse reward.** Binary outcome reward on long episodes may give little
  signal at first. Options to test: curriculum (easier variants first), partial
  credit for diagnosis only, kept separate from mitigation reward.
- **Snapshot fidelity.** A restored cluster may behave differently (clock jumps,
  expired leases). Use restored clusters only if they pass `check-healthy`
  and their reproduction rate matches that of fresh clusters.
- **Security.** Policies that try commands at random can damage hosts. Use
  disposable workers only, and treat any trajectory that reaches the host as a
  severe incident.
