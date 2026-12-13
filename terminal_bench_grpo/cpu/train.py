"""Run the CPU protocol: scripted bash, group advantages, one cache across epochs.

This does not sample a model. The GPU entry point is
``python -m terminal_bench_grpo.gpu.train``.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from terminal_bench_grpo.cpu.scripted import ScriptedPolicy
from terminal_bench_grpo.grpo.loop import run_training
from terminal_bench_grpo.grpo.tcg import InProcessTcg
from terminal_bench_grpo.sandbox import MockSandbox
from terminal_bench_grpo.tb_tasks import load_tasks


async def run_protocol(args: argparse.Namespace) -> None:
    """Score scripted rollouts and keep one in-process cache for every epoch."""
    tasks = load_tasks(Path(args.tasks_root), args.max_tasks)
    tcg = InProcessTcg()
    identity = tcg.identity
    policy = ScriptedPolicy()
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = await run_training(
        tasks=tasks,
        policy=policy,
        tcg=tcg,
        sandbox_cls=MockSandbox,
        epochs=args.epochs,
        batch_size=args.batch_size,
        group_size=args.group_size,
        use_cache=not args.no_cache,
        out_path=out_dir / "trajectories.jsonl",
        cache_backend=args.cache_backend,
        tvcache_host=args.tvcache_host,
        tvcache_port=args.tvcache_port,
    )
    if tcg.identity != identity:
        raise RuntimeError("TCG identity changed; the cache process must stay up")
    print(
        f"epochs={args.epochs} rollouts={len(rows)} "
        f"policy_version={policy.version} tcg={tcg.identity} cache={not args.no_cache}"
    )


def main() -> None:
    """Parse the CPU-protocol flags and run the scripted loop."""
    parser = argparse.ArgumentParser(description="CPU protocol for terminal-bench GRPO. No model weights.")
    parser.add_argument("--cache-backend", choices=["memory", "tvcache"], default="memory")
    parser.add_argument("--out-dir", type=Path, default=Path("runs/tb-grpo-cpu"))
    parser.add_argument("--tasks-root", default="vendor/container-manager/tasks_medium_network_skip")
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--group-size", type=int, default=2)
    parser.add_argument("--max-tasks", type=int, default=1)
    parser.add_argument("--tvcache-host", default="127.0.0.1")
    parser.add_argument("--tvcache-port", type=int, default=7878)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_protocol(args))


if __name__ == "__main__":
    main()
