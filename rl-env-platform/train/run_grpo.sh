#!/usr/bin/env bash
# GRPO with LoRA on Qwen3-8B against live incidents. One GPU with 80 GB.
#
# NOT RUN YET: it needs a GPU (see README.md). It is adapted from verl 0.10.0's
# examples/tuning/lora/run_qwen3_8b_fsdp.sh. cpu_rollout.py has exercised the
# rollout half of it.
#
#   VERL_DIR=~/verl  SRE_RL_URL=http://127.0.0.1:8700  train/run_grpo.sh [overrides]
#
# colocate_async matters here. In that mode a prompt whose rollout failed for
# infrastructure reasons is replaced. In sync mode it stays in the batch.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
: "${VERL_DIR:?path to a verl 0.10.0 checkout}"
export SRE_RL_URL="${SRE_RL_URL:-http://127.0.0.1:8700}"
export PYTHONPATH="$HERE/..${PYTHONPATH:+:$PYTHONPATH}"   # sre_rl, for the driver and Ray workers

MODEL="${MODEL:-Qwen/Qwen3-8B}"
INCIDENTS="${INCIDENTS:-inc-001}"
PROFILE="${PROFILE:-fast}"
ROLLOUTS="${ROLLOUTS:-4}"      # rollouts per prompt; keep <= slots in the rollout service
STEPS="${STEPS:-2}"
DATA="${DATA:-$HERE/../../runs/verl/train.parquet}"

cd "$VERL_DIR"
PY="${PY:-$VERL_DIR/.venv/bin/python}"
curl -fsS "$SRE_RL_URL/healthz" >/dev/null || { echo "no rollout service at $SRE_RL_URL" >&2; exit 2; }
# shellcheck disable=SC2086
"$PY" "$HERE/make_dataset.py" --out "$DATA" --incidents $INCIDENTS --profile "$PROFILE" --rows 64
mapfile -t SHARED < <(grep -v '^#' "$HERE/rollout_overrides.txt")

exec "$PY" -m verl.trainer.main_ppo \
  algorithm.adv_estimator=grpo \
  data.train_files="$DATA" data.val_files="$DATA" \
  data.train_batch_size=1 \
  "${SHARED[@]}" \
  actor_rollout_ref.model.path="$MODEL" \
  actor_rollout_ref.model.lora_rank=32 \
  actor_rollout_ref.model.lora_alpha=32 \
  actor_rollout_ref.model.enable_gradient_checkpointing=True \
  actor_rollout_ref.actor.optim.lr=1e-5 \
  actor_rollout_ref.actor.ppo_mini_batch_size=1 \
  actor_rollout_ref.actor.use_dynamic_bsz=True \
  actor_rollout_ref.actor.ppo_max_token_len_per_gpu=24576 \
  actor_rollout_ref.actor.use_kl_loss=False \
  actor_rollout_ref.actor.fsdp_config.param_offload=True \
  actor_rollout_ref.actor.fsdp_config.optimizer_offload=True \
  actor_rollout_ref.rollout.name=vllm \
  actor_rollout_ref.rollout.n="$ROLLOUTS" \
  actor_rollout_ref.rollout.tensor_model_parallel_size=1 \
  actor_rollout_ref.rollout.gpu_memory_utilization=0.5 \
  actor_rollout_ref.rollout.load_format=safetensors \
  actor_rollout_ref.rollout.layered_summon=True \
  actor_rollout_ref.rollout.agent.num_workers=1 \
  actor_rollout_ref.rollout.agent.agent_loop_config_path="$HERE/agent_loop.yaml" \
  trainer.v1.trainer_mode=colocate_async \
  trainer.v1.colocate_async.num_warmup_batches=1 \
  trainer.logger='["console"]' \
  trainer.project_name=sre-rl trainer.experiment_name=grpo-smoke \
  trainer.n_gpus_per_node=1 trainer.nnodes=1 \
  trainer.val_before_train=False trainer.test_freq=-1 trainer.save_freq=-1 \
  trainer.total_training_steps="$STEPS" \
  "$@"
