"""Multi-trial DeepSWE inference runner with TVCache."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Type

from openai import AsyncOpenAI

from deepswe_tvcache.agent_loop import rollout_to_jsonable, run_rollout
from deepswe_tvcache.local_repo_sandbox import LocalRepoSandbox, ensure_mirror, register_task
from deepswe_tvcache.sandbox import ContainerSandbox, MockSandbox
from tvclient import Sandbox


def _sandbox_cls(name: str) -> Type[Sandbox]:
    if name == "mock":
        return MockSandbox
    if name == "local":
        return LocalRepoSandbox
    if name == "container":
        base = os.environ.get("CONTAINER_MGR_URL", "http://127.0.0.1:9901")

        class BoundContainer(ContainerSandbox):
            def __init__(self, task_name: str, env_id=None):
                super().__init__(task_name, env_id, base_url=base)

        return BoundContainer
    raise ValueError(f"unknown sandbox: {name}")


def _load_tasks(args: argparse.Namespace) -> List[Dict[str, Any]]:
    if args.task_json:
        data = json.loads(Path(args.task_json).read_text())
        return data if isinstance(data, list) else [data]
    # Default smoke task (no HF download required).
    return [
        {
            "instance_id": "smoke-add-bug",
            "problem_statement": (
                "The function add(a, b) in src/main.py is wrong for some inputs "
                "in a fictional mini-repo. Clone/setup the environment, inspect "
                "src/main.py and tests/test_main.py, and ensure add works. "
                "You may emit multiple independent file reads in one turn."
            ),
            "repo_url": "https://github.com/example/smoke-repo.git",
            "base_commit": "main",
        }
    ]


async def _run(args: argparse.Namespace) -> Path:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    traj_path = out_dir / "trajectories.jsonl"

    client = AsyncOpenAI(
        base_url=os.environ.get("OPENAI_BASE_URL", args.base_url),
        api_key=os.environ.get("OPENAI_API_KEY", args.api_key),
        max_retries=0,
    )
    model = os.environ.get("MODEL_NAME", args.model)
    sb = _sandbox_cls(args.sandbox)
    tasks = _load_tasks(args)

    if args.sandbox == "local":
        for task in tasks:
            actual_id = task["instance_id"].removeprefix("deep-swe-")
            task_dir = Path(os.environ.get("DEEPSWE_TASKS_ROOT", "vendor/deep-swe/tasks")) / actual_id
            task_config = tomllib.loads((task_dir / "task.toml").read_text())
            task["task_dir"] = str(task_dir)
            task["base_commit"] = task_config["metadata"]["base_commit_hash"]
            task["repo_url"] = task_config["metadata"]["repository_url"]
            register_task(
                task["instance_id"], task["repo_url"], task["base_commit"], Path(".")
            )

    async def run_one(task: Dict[str, Any], trial: int) -> dict:
        tid = task["instance_id"]
        print(f"[run] task={tid} trial={trial}", flush=True)
        started_at = time.time()
        try:
            rr = await run_rollout(
                task_id=tid,
                trial=trial,
                problem_statement=task["problem_statement"],
                sandbox_cls=sb,
                client=client,
                model=model,
                repo_url=task.get("repo_url", ""),
                base_commit=task.get("base_commit", ""),
                harbor=bool(task.get("harbor", args.sandbox == "local")),
                max_steps=args.max_steps,
                temperature=args.temperature,
                tvcache_host=args.tvcache_host,
                tvcache_port=args.tvcache_port,
                use_cache=not args.no_cache and args.arm == "design-a",
                tool_format=args.tool_format,
                prompt_char_budget=args.prompt_char_budget,
                grade_at_step_limit=args.grade_at_step_limit,
                agent_budget_s=args.agent_budget_sec,
                model_trace=(
                    out_dir / f"{tid}-{trial}.model.jsonl" if args.log_model_replies else None
                ),
            )
            row = rollout_to_jsonable(rr)
        except Exception as error:
            row = {"task_id": tid, "trial": trial, "reward": 0.0, "error": repr(error)}
        row["started_at_s"] = started_at
        row["finished_at_s"] = time.time()
        print(f"  task={tid} trial={trial} reward={row.get('reward')} error={row.get('error', '')}", flush=True)
        return row

    semaphore = asyncio.Semaphore(args.concurrency)
    write_lock = asyncio.Lock()
    output_file = traj_path.open("w", buffering=1)

    async def limited_run(task: Dict[str, Any], trial: int):
        async with semaphore:
            row = await run_one(task, trial)
            async with write_lock:
                output_file.write(json.dumps(row) + "\n")
                output_file.flush()
            return row

    async def run_task(task: Dict[str, Any]):
        return await asyncio.gather(
            *(limited_run(task, trial) for trial in range(args.trials)),
            return_exceptions=True,
        )

    task_semaphore = asyncio.Semaphore(args.task_concurrency)

    async def limited_task(task: Dict[str, Any]):
        async with task_semaphore:
            return await run_task(task)

    task_results = await asyncio.gather(
        *(limited_task(task) for task in tasks), return_exceptions=True
    )
    results = [result for group in task_results
               for result in (group if isinstance(group, list) else [group])]
    failures = [result for result in results if isinstance(result, Exception)]
    output_file.close()
    if failures:
        raise RuntimeError(f"{len(failures)} rollouts failed; successful results were saved") from failures[0]
    if args.require_verifier and any(
        not row.get("verification", "").startswith(("pass\n", "fail\n"))
        for row in results
    ):
        raise RuntimeError(f"Incomplete verifier results. See {traj_path}")
    return traj_path


def main() -> None:
    p = argparse.ArgumentParser(description="DeepSWE + TVCache multi-trial runner")
    p.add_argument("--sandbox", choices=["mock", "local", "container"], default="mock")
    p.add_argument("--trials", type=int, default=2)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--max-steps", type=int, default=12)
    p.add_argument("--task-concurrency", type=int, default=1)
    p.add_argument("--temperature", type=float, default=0.7)
    p.add_argument("--model", default="Qwen/Qwen3-4B-Instruct-2507")
    p.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    p.add_argument("--api-key", default="EMPTY")
    p.add_argument("--tvcache-host", default="127.0.0.1")
    p.add_argument("--tvcache-port", type=int, default=7878)
    p.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass TVCache (direct sandbox exec) for with/without baseline",
    )
    p.add_argument("--out-dir", default="runs/latest")
    p.add_argument("--task-json", default=None, help="JSON file with task dict(s)")
    p.add_argument("--arm", choices=["baseline", "design-a"], default="design-a")
    p.add_argument("--tool-format", choices=["xml", "json"], default="xml")
    p.add_argument("--prompt-char-budget", type=int, default=48_000)
    p.add_argument("--grade-at-step-limit", action="store_true")
    p.add_argument("--agent-budget-sec", type=float)
    p.add_argument("--log-model-replies", action="store_true")
    p.add_argument("--require-verifier", action="store_true")
    args = p.parse_args()
    path = asyncio.run(_run(args))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
