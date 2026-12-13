"""LLM-free smoke: scripted multi-tool turns + TVCache across trials.

Use MOCK_TOOL_LATENCY_MS to simulate slow tools for with/without cache A/B.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from deepswe_tvcache.agent_loop import CallRecord, RolloutResult, TurnRecord, rollout_to_jsonable
from deepswe_tvcache.parallel_batch import execute_batch_nocache, lookup_or_execute_batch
from deepswe_tvcache.sandbox import MockSandbox
from deepswe_tvcache.tool_call import R2EToolCall
from tvclient import TestToolCall, TvcacheToolExecutor

# Scripted trajectory: setup then parallel reads (mirrors DeepSWE pattern).
SCRIPT = [
    [R2EToolCall("execute_bash", {"cmd": "git clone https://github.com/example/smoke-repo.git"}, "c0")],
    [R2EToolCall("execute_bash", {"cmd": "pip install -e ."}, "c1")],
    [
        R2EToolCall("file_editor", {"command": "view", "path": "src/main.py"}, "c2"),
        R2EToolCall("file_editor", {"command": "view", "path": "tests/test_main.py"}, "c3"),
        R2EToolCall("search", {"search_term": "def add", "path": "."}, "c4"),
    ],
    [
        R2EToolCall(
            "file_editor",
            {
                "command": "str_replace",
                "path": "src/main.py",
                "old_str": "return a + b",
                "new_str": "return a + b",
            },
            "c5",
        )
    ],
    [R2EToolCall("finish", {"command": "submit", "result": "done"}, "c6")],
]


def _record_batch(batch) -> list[CallRecord]:
    return [
        CallRecord(
            call_id=m["call_id"],
            name=c.function_name,
            args=c.parameters,
            latency_ms=m["latency_ms"],
            cache_hit=m["cache_hit"],
            result_preview=(v or "")[:200],
        )
        for c, v, m in batch
    ]


async def one_trial_cached(task_id: str, trial: int, host: str, port: int) -> RolloutResult:
    history: list[R2EToolCall] = []
    result = RolloutResult(task_id=task_id, trial=trial, reward=0.0)
    async with TvcacheToolExecutor(MockSandbox, R2EToolCall, task_id, host=host, port=port) as ex:
        ex.set_rollout_id(f"{task_id}_t{trial}")
        for step, calls in enumerate(SCRIPT):
            batch = await lookup_or_execute_batch(ex, history, calls)
            history.extend(calls)
            result.turns.append(
                TurnRecord(
                    step=step,
                    n_calls=len(calls),
                    is_parallel=len(calls) > 1,
                    calls=_record_batch(batch),
                    assistant_preview="(scripted)",
                )
            )
            result.n_steps = step + 1
        test_out = await ex.test(history)
        result.finished = True
        result.reward = 1.0 if "pass" in test_out.lower() else 0.0
    return result


async def one_trial_nocache(task_id: str, trial: int) -> RolloutResult:
    history: list[R2EToolCall] = []
    result = RolloutResult(task_id=task_id, trial=trial, reward=0.0)
    sb = MockSandbox(task_id)
    await sb.start()
    try:
        for step, calls in enumerate(SCRIPT):
            batch = await execute_batch_nocache(sb, calls)
            history.extend(calls)
            result.turns.append(
                TurnRecord(
                    step=step,
                    n_calls=len(calls),
                    is_parallel=len(calls) > 1,
                    calls=_record_batch(batch),
                    assistant_preview="(scripted)",
                )
            )
            result.n_steps = step + 1
        test_out = await sb.execute(TestToolCall(""))
        result.finished = True
        result.reward = 1.0 if "pass" in test_out.lower() else 0.0
    finally:
        await sb.stop()
    return result


async def main_async(args: argparse.Namespace) -> None:
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    traj = out / "trajectories.jsonl"
    with traj.open("w") as f:
        for trial in range(args.trials):
            if args.no_cache:
                rr = await one_trial_nocache(args.task_id, trial)
            else:
                rr = await one_trial_cached(
                    args.task_id, trial, args.tvcache_host, args.tvcache_port
                )
            f.write(json.dumps(rollout_to_jsonable(rr)) + "\n")
            hits = sum(1 for t in rr.turns for c in t.calls if c.cache_hit)
            total = sum(len(t.calls) for t in rr.turns)
            tool_ms = sum(c.latency_ms for t in rr.turns for c in t.calls)
            print(
                f"trial={trial} reward={rr.reward} cache_hits={hits}/{total} "
                f"sum_tool_ms={tool_ms:.1f}"
            )
    print(f"wrote {traj}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--task-id", default="smoke-slow-tools")
    p.add_argument("--tvcache-host", default="127.0.0.1")
    p.add_argument("--tvcache-port", type=int, default=7878)
    p.add_argument("--out-dir", default="runs/smoke")
    p.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass TVCache (direct sandbox exec)",
    )
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
