"""Run verl's own rollout worker against live incidents, without a GPU.

    python train/cpu_rollout.py --policy scripted --incidents inc-001 inc-002
    python train/cpu_rollout.py --policy hf --model Qwen/Qwen3-1.7B --incidents inc-001

Everything is verl's real code (config, AgentLoopWorker, tokenization, tool
parsing, post-processing) except the inference server. Two stand-ins:
  scripted  plays the incident's reference fix, so the expected reward is 1
  hf        samples from a real model with transformers on CPU

This does not test vLLM, weight updates or the training step.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import verl
from hydra import compose, initialize_config_dir
from make_dataset import TASKS, rows
from verl.experimental.agent_loop.agent_loop import AgentLoopWorker
from verl.protocol import DataProto
from verl.workers.rollout.replica import TokenOutput

HERE = Path(__file__).resolve().parent


def load_config(model: str) -> Any:
    shared = [line for line in (HERE / "rollout_overrides.txt").read_text().splitlines()
              if line and not line.startswith("#")]
    with initialize_config_dir(str(Path(verl.__file__).parent / "trainer" / "config"),
                               version_base=None):
        return compose("ppo_trainer", overrides=[
            *shared, f"actor_rollout_ref.model.path={model}",
            "actor_rollout_ref.rollout.name=vllm",
            f"actor_rollout_ref.rollout.agent.agent_loop_config_path={HERE / 'agent_loop.yaml'}"])


def call(name: str, **args: Any) -> str:
    return (f"<tool_call>\n{json.dumps({'name': name, 'arguments': args})}\n</tool_call>"
            "<|im_end|>")


class ScriptedPolicy:
    """Reads the page, applies the reference fix, submits."""

    def __init__(self, tokenizer: Any) -> None:
        self.tok = tokenizer
        self.turn: dict[str, int] = {}

    async def generate(self, request_id: str, *, prompt_ids: list[int], **_: Any) -> TokenOutput:
        turn = self.turn[request_id] = self.turn.get(request_id, -1) + 1
        page = self.tok.decode(prompt_ids)
        incident = "inc-001" if "billing-api" in page.split("<|im_start|>assistant")[0] \
            else "inc-002"
        fix = base64.b64encode((TASKS / incident / "solution" / "solve.sh").read_bytes()).decode()
        text = [call("bash", command="kubectl get pods -A 2>&1 | head -20 || true"),
                call("bash", command=f"echo {fix} | base64 -d > /tmp/f.sh && bash /tmp/f.sh",
                     timeout=120),
                call("submit", summary="done")][turn]
        ids = self.tok.encode(text, add_special_tokens=False)
        return TokenOutput(token_ids=ids, log_probs=[0.0] * len(ids), stop_reason="completed")


class HFPolicy:
    """Samples from a real model. One request at a time."""

    def __init__(self, tokenizer: Any, model: str, max_new: int, transcript: Path) -> None:
        from transformers import AutoModelForCausalLM
        self.tok, self.max_new, self.transcript = tokenizer, max_new, transcript
        self.model = AutoModelForCausalLM.from_pretrained(model, dtype=torch.bfloat16).eval()
        self.lock = asyncio.Lock()
        self.cache: dict[str, tuple[Any, list[int]]] = {}
        self.stop = tokenizer.convert_tokens_to_ids("<|im_end|>")

    async def generate(self, request_id: str, *, prompt_ids: list[int],
                       sampling_params: dict[str, Any], **_: Any) -> TokenOutput:
        async with self.lock:
            return await asyncio.to_thread(self._generate, request_id, prompt_ids)

    def _generate(self, request_id: str, prompt_ids: list[int]) -> TokenOutput:
        t0 = time.time()
        with torch.inference_mode():
            from transformers import DynamicCache
            cache, seen = self.cache.get(request_id, (DynamicCache(), []))
            if prompt_ids[:len(seen)] != seen:
                cache, seen = DynamicCache(), []
            ids, logps = [], []
            step = torch.tensor([prompt_ids[len(seen):]])
            while len(ids) < self.max_new:
                logits = self.model(step, past_key_values=cache, logits_to_keep=1).logits[0, -1]
                logp = torch.log_softmax(logits.float(), -1)
                nxt = int(torch.multinomial(logp.exp(), 1))
                ids.append(nxt)
                logps.append(float(logp[nxt]))
                if nxt == self.stop:
                    break
                step = torch.tensor([[nxt]])
            # The last sampled token has not been through the model yet.
            self.cache[request_id] = (cache, prompt_ids + ids[:-1])
        with self.transcript.open("a") as fh:
            fh.write(json.dumps({"request": request_id, "prompt_tokens": len(prompt_ids),
                                 "seconds": round(time.time() - t0, 1),
                                 "text": self.tok.decode(ids)}) + "\n")
        return TokenOutput(token_ids=ids, log_probs=logps, stop_reason="completed")


async def amain(args: argparse.Namespace) -> None:
    config = load_config(args.model)
    worker = AgentLoopWorker(config, llm_client=None)
    args.out.mkdir(parents=True, exist_ok=True)
    worker.llm_client = (
        ScriptedPolicy(worker.tokenizer) if args.policy == "scripted" else
        HFPolicy(worker.tokenizer, args.model, args.max_new, args.out / "transcript.jsonl"))
    data = rows(args.incidents, args.profile, args.rollouts)
    batch = DataProto.from_single_dict({
        "agent_name": np.array([r["agent_name"] for r in data], dtype=object),
        "raw_prompt": np.array([r["prompt"] for r in data] + [None], dtype=object)[:-1],
        "extra_info": np.array([r["extra_info"] for r in data], dtype=object),
        "index": np.arange(len(data)),
    }, meta_info={"global_steps": 0, "validate": False})
    t0 = time.time()
    out = await worker.generate_sequences(batch)
    b, extra = out.batch, out.non_tensor_batch
    report = []
    for i, row in enumerate(data):
        mask, reward = b["response_mask"][i], float(b["rm_scores"][i].sum())
        report.append({
            "incident": Path(row["extra_info"]["task_dir"]).name, "reward": reward,
            "score": float(extra["score"][i]), "commands": int(extra["commands"][i]),
            "turns": int(extra["__num_turns__"][i]), "trained_tokens": int(mask.sum()),
            "response_tokens": int(b["attention_mask"][i, b["prompts"].size(1):].sum()),
            "env_reset_s": float(extra["env_reset_s"][i]),
            "env_grade_s": float(extra["env_grade_s"][i]),
            "checks_passed": float(extra["checks_passed"][i])})
        assert reward == report[-1]["score"], "the reward did not reach verl's batch"
        text = worker.tokenizer.decode(
            [t for t, m in zip(b["responses"][i].tolist(), mask.tolist(), strict=True) if m])
        assert "[exit code" not in text, "tool output is marked as trainable"
        assert (b["rollout_log_probs"][i][mask == 0] == 0).all()
    (args.out / f"report-{args.policy}.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    print(f"{len(data)} rollouts in {time.time() - t0:.0f} s")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--policy", choices=["scripted", "hf"], required=True)
    ap.add_argument("--model", default="Qwen/Qwen3-0.6B", help="also supplies the tokenizer")
    ap.add_argument("--incidents", nargs="+", default=["inc-001"])
    ap.add_argument("--profile", default="fast")
    ap.add_argument("--rollouts", type=int, default=1)
    ap.add_argument("--max-new", type=int, default=400, help="tokens per turn (hf)")
    ap.add_argument("--out", type=Path, default=HERE.parents[1] / "runs" / "verl")
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
