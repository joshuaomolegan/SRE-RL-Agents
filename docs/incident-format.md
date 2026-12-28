# Incident format

What every incident directory must provide. Derived from inc-001; change it
only with a plan (see CLAUDE.md). The directory layout is in CLAUDE.md.

## incident.yaml

| Key | Content |
|---|---|
| `id`, `title` | Neutral names only. |
| `sources` | Public URLs. The same links appear in SPEC.md. |
| `versions` | Every pinned image, chart, tool and Kubernetes version. |
| `resources` | CPU, memory and disk needed on one machine. |
| `access` | What the agent can do (RBAC, exec, node access) and why that is enough. |
| `profiles` | At least `standard` (its runs count toward the definition of done) and `fast` (for iterating). Timings live here, not in code. |
| `load` | Load generator settings. The load generator runs outside the cluster. |
| `grader` | Thresholds. **Every threshold has a comment giving its basis**: a measured baseline (cite it), or `choice:` and why. |
| `scenarios` | See below. |
| `validation` | The last run that counts: date, host, profile, repro `{runs, reproduced, wall_h}`, scenarios `{count, as_expected, wall_h}`, `cost_usd`. |

### Scenarios

```yaml
scenarios:
  reference:   {path: solutions/reference/solve.sh, expect: pass}
  do-nothing:  {path: negative/do-nothing.sh, expect: fail, fails_on: [recovery]}
  candidate-x: {path: solutions/candidate-x/solve.sh, expect: measure}
```

- `pass`: every check passes.
- `fail`: every check in `fails_on` fails. That list is the *intended reason*.
  Other checks may also fail; record them in SPEC.md.
- `measure`: the outcome is recorded but not asserted. Use it for a fix whose
  validity is undecided. It is a temporary state: once measured, the user decides
  `pass` or `fail`, and the decision is logged.

At least one `pass` scenario must differ in approach from the reference.

## Lifecycle CLI (`run.py`)

`setup [--profile]`, `check-healthy`, `trigger [--now]`, `check-symptoms`,
`fix <scenario>`, `grade`, `teardown [--images]`, `leak-check`, `shell`,
`validate-repro --runs N`, `validate-scenarios [names]`.

Exit codes: 0 pass, 1 task fail, 2 infra error, 3 fault did not reproduce.
An infra error is never a task score.

### Scripted fixes

- Run inside the responder environment as the responder user, with the
  same access an agent gets.
- Copy the script in and run it **as a file with stdin closed**. Never pipe it to
  `bash -s`: a `kubectl exec -i` inside the script then reads the rest of the
  script from stdin (inc-001 BUILD_LOG, 2026-12-27).
- The script must print a completion marker after its last line. A missing
  marker is an infra error, not a task result.
- The script is stopped at the profile's time limit, as an agent would be, and
  the run is still graded (exit 124; `time_limit` records it). Scripts that wait
  on rollouts should bound the wait by `$AGENT_DEADLINE` (inc-002 BUILD_LOG).

## Grader output

`grader/` writes `results.json` (each check: name, passed, summary, evidence)
and `reward.json` (`{"reward": 0|1}`, for Harbor compatibility). Every check
records evidence, pass or fail.

## Harbor compatibility (not adopted)

We keep this mapping so that incidents can be exported to Harbor later: `alert.md` →
`instruction.md`, `incident.yaml` → `task.toml`, `solutions/<name>/solve.sh`
→ the solution, and `reward.json` → the verifier reward. Harbor v0.30 does not run
kind or privileged multi-container environments, and its verifier cannot see
live cluster state.

## Shared code

Code moves to `common/` when a second incident needs it, not before
(CLAUDE.md principle 5). Each move is its own commit, and the first incident
is re-run afterwards to show that nothing broke. At minimum, run its scenarios
once on the fast profile.
