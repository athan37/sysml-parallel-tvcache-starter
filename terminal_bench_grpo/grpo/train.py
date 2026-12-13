"""Drive terminal-bench GRPO.

``--backend memory`` is the CPU protocol: k rollouts, group advantages, a
sampler reload, and one TCG across epochs. ``--backend verl`` hands the same
yaml to veRL's ``main_ppo`` so ``update_actor`` steps the weights. Neither
backend starts or stops tvcache-rust; the job script owns that process.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import yaml

from terminal_bench_grpo.grpo.loop import run_training
from terminal_bench_grpo.grpo.policy import ScriptedPolicy
from terminal_bench_grpo.grpo.tcg import InProcessTcg
from terminal_bench_grpo.sandbox import MockSandbox
from terminal_bench_grpo.tb_tasks import MEDIUM_TASKS, load_tasks

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = Path(__file__).with_name("tb_grpo_4b.yaml")


def _paper_knobs(document: dict, args: argparse.Namespace) -> dict:
    data = document.get("data") or {}
    trainer = document.get("trainer") or {}
    rollout = document["actor_rollout_ref"]["rollout"]
    model = document["actor_rollout_ref"]["model"]["path"]
    return {
        "epochs": args.epochs if args.epochs is not None else int(trainer.get("total_epochs", 10)),
        "batch_size": args.batch_size if args.batch_size is not None else int(data.get("train_batch_size", 4)),
        "group_size": args.group_size if args.group_size is not None else int(rollout.get("n", 8)),
        "model": model,
        "max_tasks": args.max_tasks,
        "tasks_root": Path(args.tasks_root),
        "use_cache": not args.no_cache,
        "cache_backend": args.cache_backend,
        "tvcache_host": args.tvcache_host,
        "tvcache_port": args.tvcache_port,
    }


def launch_verl(document: dict, args: argparse.Namespace, knobs: dict) -> None:
    """Exec veRL GRPO. The trainer reloads the sampler after each update_actor."""
    from terminal_bench_grpo.grpo.dataset import write_tb_parquet

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(knobs["tasks_root"], knobs["max_tasks"])
    parquet = write_tb_parquet(tasks, out_dir / "train.parquet")
    config_dir = DEFAULT_CONFIG.parent.resolve()
    reward_path = config_dir / "reward.py"
    dataset_path = config_dir / "verl_dataset.py"
    tool_path = config_dir / "bash_tool_config.yaml"
    agent_path = config_dir / "agent_loop_config.yaml"
    command = [
        sys.executable,
        "-m",
        "verl.trainer.main_ppo",
        f"--config-path={config_dir}",
        "--config-name=tb_grpo_4b",
        f"data.train_files={parquet}",
        f"data.val_files={parquet}",
        f"data.train_batch_size={knobs['batch_size']}",
        f"data.max_response_length={document['data']['max_response_length']}",
        f"trainer.total_epochs={knobs['epochs']}",
        f"trainer.n_gpus_per_node={args.gpus}",
        f"actor_rollout_ref.model.path={knobs['model']}",
        f"actor_rollout_ref.rollout.n={knobs['group_size']}",
        "algorithm.adv_estimator=grpo",
        "algorithm.norm_adv_by_std_in_grpo=false",
        f"actor_rollout_ref.rollout.multi_turn.tool_config_path={tool_path}",
        f"actor_rollout_ref.rollout.agent.agent_loop_config_path={agent_path}",
        f"custom_reward_function.path={reward_path}",
        "custom_reward_function.name=compute_score",
        f"data.custom_cls.path={dataset_path}",
        "data.custom_cls.name=TerminalBenchDataset",
    ]
    env = os.environ.copy()
    pythonpath = os.pathsep.join(
        [str(ROOT), str(ROOT / "vendor" / "verl"), env.get("PYTHONPATH", "")]
    )
    env["PYTHONPATH"] = pythonpath
    env["TB_USE_CACHE"] = "0" if args.no_cache else "1"
    env["TB_GROUP_SIZE"] = str(knobs["group_size"])
    env["TVCACHE_HOST"] = knobs["tvcache_host"]
    env["TVCACHE_PORT"] = str(knobs["tvcache_port"])
    env["TB_TRAJ_PATH"] = str(out_dir / "trajectories.jsonl")
    env.setdefault("CONTAINER_MGR_URL", "http://127.0.0.1:9901")
    subprocess.run(command, check=True, cwd=ROOT, env=env)


async def _memory(knobs: dict, out_dir: Path) -> None:
    tasks = load_tasks(knobs["tasks_root"], knobs["max_tasks"])
    tcg = InProcessTcg()
    identity = tcg.identity
    policy = ScriptedPolicy()
    rows = await run_training(
        tasks=tasks,
        policy=policy,
        tcg=tcg,
        sandbox_cls=MockSandbox,
        epochs=knobs["epochs"],
        batch_size=knobs["batch_size"],
        group_size=knobs["group_size"],
        use_cache=knobs["use_cache"],
        out_path=out_dir / "trajectories.jsonl",
        cache_backend=knobs["cache_backend"],
        tvcache_host=knobs["tvcache_host"],
        tvcache_port=knobs["tvcache_port"],
    )
    if tcg.identity != identity:
        raise RuntimeError("TCG identity changed; the cache process must stay up")
    print(
        f"epochs={knobs['epochs']} rollouts={len(rows)} "
        f"policy_version={policy.version} tcg={tcg.identity} cache={knobs['use_cache']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Terminal-bench GRPO with a persistent TCG")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--backend", choices=["memory", "verl"], default="memory")
    parser.add_argument("--cache-backend", choices=["memory", "tvcache"], default="memory")
    parser.add_argument("--out-dir", type=Path, default=Path("runs/tb-grpo"))
    parser.add_argument("--tasks-root", default=str(MEDIUM_TASKS))
    parser.add_argument("--epochs", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--group-size", type=int, default=None)
    parser.add_argument("--max-tasks", type=int, default=0)
    parser.add_argument("--gpus", type=int, default=2)
    parser.add_argument("--tvcache-host", default="127.0.0.1")
    parser.add_argument("--tvcache-port", type=int, default=7878)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()
    document = yaml.safe_load(args.config.read_text())
    knobs = _paper_knobs(document, args)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.backend == "verl":
        launch_verl(document, args, knobs)
        return
    asyncio.run(_memory(knobs, args.out_dir))


if __name__ == "__main__":
    main()
