"""Harbor adapters: an incident instance as a Harbor environment, and its grader as a verifier.

    harbor run -p rl-env-platform/tasks/inc-001 -a oracle \\
      --env sre_rl.harbor_env:IncidentEnvironment \\
      --verifier sre_rl.harbor_env:HostGraderVerifier

Harbor's own verifier copies tests/ into the agent's container and runs it
there. Our grader must stay out of the agent's reach, so the verifier here asks
the rollout service to grade and only copies the result back.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any

from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.models.verifier.result import VerifierResult
from harbor.verifier.base import BaseVerifier

from sre_rl.client import DEFAULT_URL, RolloutClient

TASK_FILE = "incident.json"  # in the task's environment/ directory


class IncidentEnvironment(BaseEnvironment):
    """The responder's container of one incident instance."""

    def __init__(self, *args: Any, service_url: str = DEFAULT_URL, profile: str | None = None,
                 log_dirs: bool = True, **kwargs: Any) -> None:
        self._profile = profile
        # Harbor's own agents write under /logs. Callers that bring their own
        # agent turn this off, so the responder sees nothing of the harness.
        self._log_dirs = log_dirs
        self.client = RolloutClient(service_url)
        super().__init__(*args, **kwargs)

    @staticmethod
    def type() -> str:
        return "sre-incident"

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities()

    def _validate_definition(self) -> None:
        self._spec = json.loads((self.environment_dir / TASK_FILE).read_text())

    async def start(self, force_build: bool = False) -> None:
        await self.client.create(self._spec["incident"], self._profile or self._spec["profile"],
                                 label=self.session_id)
        await self.client.wait("ready")
        if self._log_dirs:
            await self.exec("mkdir -p /logs/agent /logs/artifacts && chmod 777 /logs/*",
                            user="root")

    async def stop(self, delete: bool = True) -> None:
        await self.client.close()

    async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None,
                   timeout_sec: int | None = None, user: str | int | None = None) -> ExecResult:
        user = self._resolve_user(user)
        r = await self.client.exec(command, timeout=timeout_sec or 600, cwd=cwd,
                                   env=self._merge_env(env),
                                   user=str(user) if user is not None else None)
        if r.get("expired"):
            return ExecResult(stdout="", stderr="time limit reached", return_code=124)
        return ExecResult(stdout=r["stdout"], stderr=r["stderr"], return_code=r["exit_code"])

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        target = PurePosixPath(target_path)
        await self.client.put_tar(str(target.parent), _tar(Path(source_path), target.name))

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        await self.client.put_tar(target_dir, _tar(Path(source_dir), "."))

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        with tarfile.open(fileobj=io.BytesIO(await self.client.get_tar(source_path))) as tf:
            member = next(m for m in tf if m.isfile())
            data = tf.extractfile(member)
            assert data is not None
            Path(target_path).parent.mkdir(parents=True, exist_ok=True)
            Path(target_path).write_bytes(data.read())

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        # docker cp prefixes members with the directory's own name; drop it.
        with tarfile.open(fileobj=io.BytesIO(await self.client.get_tar(source_dir))) as tf:
            for m in tf.getmembers():
                rest = PurePosixPath(m.name).parts[1:]
                if rest and (m.isfile() or m.isdir()):
                    m.name = str(PurePosixPath(*rest))
                    tf.extract(m, target_dir, filter="data")


def _tar(source: Path, arcname: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        tf.add(source, arcname=arcname)
    return buf.getvalue()


class HostGraderVerifier(BaseVerifier):
    """Ends the responder's turn and returns the service's grade.

    An infrastructure failure raises, so the trial records an exception and no
    reward. It must never become reward 0.
    """

    async def verify(self) -> VerifierResult:
        assert isinstance(self.environment, IncidentEnvironment)
        client = self.environment.client
        await client.finish()
        view = await client.wait("done")
        out = self.trial_paths.verifier_dir
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps(view, indent=2))
        rewards = {k: float(v) for k, v in view["reward"].items()}
        (out / "reward.json").write_text(json.dumps(rewards))
        return VerifierResult(rewards=rewards)
