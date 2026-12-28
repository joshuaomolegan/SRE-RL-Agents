# rl-env-platform

Design notes for turning SRE incident replicas into RL environments, and for the
infrastructure that creates and validates them. Kept apart from the incidents so
it can become its own repository.

- [DESIGN.md](DESIGN.md): what an RL environment needs beyond our replicas,
  RL library options with pros and cons, a recommendation, the infrastructure for
  creating environments quickly, and difficulty calibration.

Nothing here is built yet. The incident replicas live in the SRE-RL-Agents repo
(`incidents/`, `common/`).
