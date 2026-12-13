"""Cacheless terminal-bench baseline timed after the container is warm.

Matches the TVCache paper's measurement split (arXiv 2602.10986):

- Section 3, proactive forking: root sandboxes are created and kept warm
  *before* a rollout, so tool timing does not include sandbox start-up.
- Appendix F: most of the reported speedup comes from removing container
  start/stop, not from cached command results.

This runner is the cacheless side of that comparison. ``/start`` (image
build, container create, tmux session) is recorded as ``warmup_s`` and is
not added to tool time. The clock for tool calls starts only after ``/start``
returns a live terminal id.

The paper's terminal-bench (med) split is the 95-task
``tasks_medium_network_skip`` set. There is no dataset named "tmax".
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx

# Cheap probes that every warm terminal can run. They measure post-warmup
# tool latency without solving the task.
DEFAULT_COMMANDS = (
    "pwd",
    "ls -la /app",
    "echo baseline-ready",
)


def list_tasks(tasks_root: Path, limit: int) -> list[str]:
    """Return task directory names that have a docker-compose file."""
    names = sorted(
        p.name
        for p in tasks_root.iterdir()
        if p.is_dir() and (p / "docker-compose.yaml").is_file()
    )
    return names[:limit] if limit > 0 else names


def post(client: httpx.Client, path: str, payload: dict) -> httpx.Response:
    response = client.post(path, json=payload)
    response.raise_for_status()
    return response


def run_trial(
    client: httpx.Client,
    task_name: str,
    trial: int,
    commands: list[str],
    timeout_s: int,
) -> dict:
    """Warm one container, then time ``commands`` inside it."""
    t0 = time.perf_counter()
    started = post(client, "/start", {"task_name": task_name, "rollout_id": f"base-{task_name}-{trial}"})
    warmup_s = time.perf_counter() - t0
    terminal_id = started.json()["id"]

    calls = []
    try:
        for command in commands:
            c0 = time.perf_counter()
            post(
                client,
                "/execute",
                {
                    "id": terminal_id,
                    "command": command,
                    "blocking": True,
                    "timeout": timeout_s,
                },
            )
            calls.append(
                {
                    "command": command,
                    "latency_s": time.perf_counter() - c0,
                }
            )
    finally:
        try:
            client.post("/stop", json={"id": terminal_id})
        except httpx.HTTPError:
            pass

    tool_s = sum(c["latency_s"] for c in calls)
    return {
        "task": task_name,
        "trial": trial,
        "warmup_s": warmup_s,
        "tool_s": tool_s,
        "n_calls": len(calls),
        "calls": calls,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tasks-root",
        type=Path,
        default=Path("vendor/container-manager/tasks_medium_network_skip"),
        help="Paper terminal-bench (med) split (95 tasks). Not named tmax.",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:9901")
    parser.add_argument("--task", action="append", default=[], help="Task name to run. Repeatable.")
    parser.add_argument("--limit", type=int, default=1, help="How many tasks to run. 0 = all.")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--out", type=Path, default=Path("runs/tb_warm_baseline/trajectories.jsonl"))
    parser.add_argument("commands", nargs="*", default=list(DEFAULT_COMMANDS))
    args = parser.parse_args()

    tasks = args.task or list_tasks(args.tasks_root, args.limit)
    if not tasks:
        raise SystemExit(f"no tasks with docker-compose.yaml under {args.tasks_root}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(args.timeout + 30, connect=10.0)
    rows = []
    with httpx.Client(base_url=args.base_url, timeout=timeout) as client, args.out.open("w") as handle:
        for task_name in tasks:
            for trial in range(args.trials):
                print(f"[warm-baseline] task={task_name} trial={trial} warming...", flush=True)
                row = run_trial(client, task_name, trial, args.commands, args.timeout)
                rows.append(row)
                handle.write(json.dumps(row) + "\n")
                handle.flush()
                print(
                    f"  warmup_s={row['warmup_s']:.2f} tool_s={row['tool_s']:.2f} "
                    f"(tool clock starts after /start)",
                    flush=True,
                )

    warmup = sum(r["warmup_s"] for r in rows)
    tool = sum(r["tool_s"] for r in rows)
    print(
        f"[warm-baseline] n={len(rows)} warmup_s={warmup:.2f} tool_s={tool:.2f} "
        f"wrote {args.out}"
    )


if __name__ == "__main__":
    main()
