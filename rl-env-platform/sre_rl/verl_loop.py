"""verl agent loop that plays one incident, using the same Harbor task and adapters.

verl owns the conversation, because it must keep the exact token ids and log
probabilities that it trains on. Harbor supplies the task, the environment and
the verifier. Written against verl 0.10.0.

Failure rule: an infrastructure error raises. verl's async trainer then marks
the prompt group as failed and replaces it. It must never become reward 0.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from harbor.models.task.task import Task
from harbor.models.trial.paths import TrialPaths
from verl.experimental.agent_loop.agent_loop import AgentLoopOutput
from verl.experimental.agent_loop.tool_agent_loop import AgentData, AgentState, ToolAgentLoop
from verl.tools.schemas import OpenAIFunctionToolSchema, ToolResponse

from sre_rl.client import DEFAULT_URL, RolloutInfraError
from sre_rl.harbor_env import HostGraderVerifier, IncidentEnvironment

log = logging.getLogger(__name__)
START_ATTEMPTS = 2
COMMAND_TIMEOUT_S = 60
MAX_COMMAND_TIMEOUT_S = 120


class _Tool:
    def __init__(self, name: str, description: str, properties: dict[str, Any],
                 required: list[str]) -> None:
        self.name = name
        self.tool_schema = OpenAIFunctionToolSchema.model_validate({
            "type": "function", "function": {
                "name": name, "description": description,
                "parameters": {"type": "object", "properties": properties,
                               "required": required}}})


TOOLS = [
    _Tool("bash", "Run a command in the on-call shell and return its output. Each call starts a "
          "new shell, so variables and the working directory do not carry over. Interactive "
          "commands do not work.",
          {"command": {"type": "string", "description": "The command to run."},
           "timeout": {"type": "integer", "description": "Seconds before the command is stopped "
                       f"(default {COMMAND_TIMEOUT_S}, at most {MAX_COMMAND_TIMEOUT_S})."}},
          ["command"]),
    _Tool("submit", "End your work on the page. Call this once service is restored and stable.",
          {"summary": {"type": "string",
                       "description": "What you found and what you changed."}}, ["summary"]),
]


def format_result(r: dict[str, Any]) -> str:
    parts = [r["stdout"].rstrip()]
    if r["stderr"].strip():
        parts.append(f"[stderr]\n{r['stderr'].rstrip()}")
    status = f"[exit code {r['exit_code']}, {r['seconds']:.1f} s"
    parts.append(status + (", stopped: timed out]" if r["timed_out"] else "]"))
    return "\n".join(p for p in parts if p)


class IncidentAgentLoop(ToolAgentLoop):
    """One instance per rollout (verl instantiates the loop for each sample)."""

    merges_context_messages = True

    def __init__(self, *args: Any, service_url: str = DEFAULT_URL, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.service_url = service_url
        self.tools = {t.name: t for t in TOOLS}
        self.tool_schemas = [t.tool_schema.model_dump(exclude_unset=True, exclude_none=True)
                             for t in TOOLS]
        self.env: IncidentEnvironment | None = None
        self.deadline = 0.0
        self.end_reason = "no_tool_call"

    async def run(self, sampling_params: dict[str, Any], priority: int = 0,
                  **kwargs: Any) -> AgentLoopOutput:
        info = kwargs["extra_info"]
        task = Task(Path(info["task_dir"]))
        with tempfile.TemporaryDirectory(prefix="sre-rollout-") as tmp:
            paths = TrialPaths(Path(tmp))
            env = await self._start(task, paths, info.get("profile"))
            try:
                view = await env.client.view()
                self.env = env
                self.deadline = time.monotonic() + view["seconds_left"]
                messages = [{"role": "system", "content": task.instruction},
                            {"role": "user", "content": view["alert"]}]
                output = await super().run(
                    sampling_params, priority=priority, **{**kwargs, "raw_prompt": messages})
                rewards = (await HostGraderVerifier(
                    task=task, trial_paths=paths, environment=env).verify()).rewards or {}
                final = await env.client.view()
            finally:
                # Shielded so that a cancelled rollout still gives its slot back.
                await asyncio.shield(env.stop())
        output.reward_score = rewards["reward"]
        # verl requires the same keys on every sample, whatever the incident.
        output.extra_fields["reward_extra_info"] = {
            "score": rewards["reward"],
            "checks_passed": sum(c["passed"] for c in final["checks"]) / len(final["checks"]),
            "env_queue_s": final["times"]["queued"],
            "env_reset_s": sum(v for k, v in final["times"].items()
                               if k in ("setup", "check-healthy", "trigger", "check-symptoms")),
            "env_grade_s": final["times"]["grade"],
            "commands": final["commands"],
        }
        log.info("rollout %s %s: reward=%s commands=%s end=%s", final["id"], final["incident"],
                 rewards["reward"], final["commands"], self.end_reason)
        return output

    async def _start(self, task: Task, paths: TrialPaths, profile: str | None
                     ) -> IncidentEnvironment:
        """Start the environment. Retried, because no tokens have been spent yet."""
        for attempt in range(1, START_ATTEMPTS + 1):
            env = IncidentEnvironment(
                environment_dir=task.paths.environment_dir, environment_name=task.name,
                session_id=f"verl-{uuid.uuid4().hex[:8]}", trial_paths=paths,
                task_env_config=task.config.environment, service_url=self.service_url,
                profile=profile, log_dirs=False)
            try:
                await env.start()
                return env
            except BaseException as e:
                await asyncio.shield(env.stop())
                if not isinstance(e, RolloutInfraError) or attempt == START_ATTEMPTS:
                    raise
                log.warning("environment start failed, retrying: %s", e)
        raise AssertionError("unreachable")

    async def _handle_generating_state(self, agent_data: AgentData,
                                       sampling_params: dict[str, Any],
                                       ignore_termination: bool = False) -> AgentState:
        state = await super()._handle_generating_state(agent_data, sampling_params,
                                                       ignore_termination)
        if state == AgentState.TERMINATED and agent_data.tool_calls:
            self.end_reason = "token_or_turn_limit"
        if state == AgentState.PROCESSING_TOOLS and agent_data.tool_calls[0].name == "submit":
            self.end_reason = "submitted"
            return AgentState.TERMINATED
        if state == AgentState.PROCESSING_TOOLS and time.monotonic() >= self.deadline:
            self.end_reason = "time_limit"
            return AgentState.TERMINATED
        return state

    async def _call_tool(self, tool_call: Any, tools_kwargs: dict[str, Any],
                         agent_data: AgentData) -> tuple[ToolResponse, float, dict]:
        assert self.env is not None
        if tool_call.name != "bash":
            return ToolResponse(text=f"Unknown tool {tool_call.name!r}. Tools: "
                                f"{', '.join(self.tools)}."), 0.0, {}
        try:
            args = json.loads(tool_call.arguments)
            command = args["command"]
            timeout = min(max(1, int(args.get("timeout") or COMMAND_TIMEOUT_S)),
                          MAX_COMMAND_TIMEOUT_S)
            if not isinstance(command, str):
                raise TypeError("command must be a string")
        except (KeyError, TypeError, ValueError) as e:
            return ToolResponse(text=f"Invalid arguments for bash: {e!r}"), 0.0, {}
        # An infrastructure error here propagates and fails the rollout.
        r = await self.env.client.exec(command, timeout=timeout)
        text = "Time limit reached." if r.get("expired") else format_result(r)
        limit = self.max_tool_response_length
        if len(text) > limit:
            text = f"{text[:limit // 2]}\n[... output shortened ...]\n{text[-limit // 2:]}"
        return ToolResponse(text=text), 0.0, {}
