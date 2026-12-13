#!/usr/bin/env bash
# Terminal-bench GRPO, cache on and cache off, into sibling run directories.
# The memory backend is the CPU protocol (shared in-process TCG, no weight server).
# TB_GRPO_BACKEND=verl launches veRL's GRPO trainer instead. tvcache-rust is not
# restarted between epochs; start it yourself before a tvcache/verl run.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck disable=SC1091
if [[ -f "$ROOT/.venv/bin/activate" ]]; then
  source "$ROOT/.venv/bin/activate"
fi
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

OUT_ROOT="${OUT_DIR:-$ROOT/runs/tb_grpo_$(date +%Y%m%d_%H%M%S)}"
BACKEND="${TB_GRPO_BACKEND:-memory}"
CACHE_BACKEND="${TB_CACHE_BACKEND:-memory}"
EPOCHS="${EPOCHS:-2}"
BATCH_SIZE="${BATCH_SIZE:-1}"
GROUP_SIZE="${GROUP_SIZE:-2}"
MAX_TASKS="${MAX_TASKS:-1}"
TASKS_ROOT="${TASKS_ROOT:-$ROOT/vendor/container-manager/tasks_medium_network_skip}"
GPUS="${GPUS:-2}"

mkdir -p "$OUT_ROOT"
echo "[tb-grpo] backend=$BACKEND cache_backend=$CACHE_BACKEND out=$OUT_ROOT"

run_arm() {
  local arm="$1"
  local cache_flag=()
  if [[ "$arm" == "without" ]]; then
    cache_flag=(--no-cache)
  fi
  python -m terminal_bench_grpo.grpo.train \
    --backend "$BACKEND" \
    --cache-backend "$CACHE_BACKEND" \
    --epochs "$EPOCHS" \
    --batch-size "$BATCH_SIZE" \
    --group-size "$GROUP_SIZE" \
    --max-tasks "$MAX_TASKS" \
    --tasks-root "$TASKS_ROOT" \
    --gpus "$GPUS" \
    --out-dir "$OUT_ROOT/$arm" \
    ${cache_flag[@]+"${cache_flag[@]}"}
  if [[ -f "$OUT_ROOT/$arm/trajectories.jsonl" ]]; then
    python -m terminal_bench_grpo.analyze "$OUT_ROOT/$arm/trajectories.jsonl" --out-dir "$OUT_ROOT/$arm"
  fi
}

run_arm without
run_arm with

python - <<PY
import json
from pathlib import Path
root = Path("$OUT_ROOT")

def load(arm):
    path = root / arm / "summary.json"
    return json.loads(path.read_text()) if path.exists() else {}

without, with_cache = load("without"), load("with")
print("=== terminal-bench GRPO A/B ===")
print(f"out: {root}")
for name, summary in [("without", without), ("with", with_cache)]:
    epochs = summary.get("epochs") or {}
    print(f"{name}: median_tool_s={summary.get('cache', {}).get('median_tool_s')} epochs={epochs}")
PY

echo "[tb-grpo] done → $OUT_ROOT"
