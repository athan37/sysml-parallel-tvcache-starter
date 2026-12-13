"""Fixed bash policy for CPU tests. Every sample returns the same commands."""

from __future__ import annotations

from typing import Optional

from terminal_bench_grpo.tb_tasks import TbTask


class ScriptedPolicy:
    """Fixed bash script. ``update`` bumps the version only when an advantage is nonzero."""

    def __init__(self, commands: Optional[list[str]] = None):
        self.commands = list(commands or ["echo ready", "pwd"])
        self.version = 0
        self.sampler_version = 0
        self.updates: list[list[float]] = []

    async def sample(self, task: TbTask, trial: int) -> Optional[list[str]]:
        """Return the fixed commands. The task and trial do not change the script."""
        del task, trial
        return list(self.commands)

    async def update(self, rows: list[dict], grouped_advantages: list[list[float]]) -> None:
        """Record the step. A zero-advantage group leaves the version unchanged."""
        del rows
        flat = [advantage for group in grouped_advantages for advantage in group]
        self.updates.append(flat)
        if any(advantage != 0.0 for advantage in flat):
            self.version += 1
            self.sampler_version = self.version
