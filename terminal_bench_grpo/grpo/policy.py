"""Policies for the terminal-bench GRPO step.

``ScriptedPolicy`` is the CPU stand-in. ``VerlActorPolicy.update`` is the real
weight step: veRL's ``update_actor``, which applies GRPO and the hybrid engine
reloads the rollout sampler from the new weights.
"""

from __future__ import annotations

from typing import Optional, Protocol

from terminal_bench_grpo.tb_tasks import TbTask


class Policy(Protocol):
    """Sample bash commands, then take one GRPO step and refresh the sampler."""

    version: int

    async def sample(self, task: TbTask, trial: int) -> Optional[list[str]]:
        """Return bash commands, or None when the tool format is invalid."""

    async def update(self, rows: list[dict], grouped_advantages: list[list[float]]) -> None:
        """Apply the group advantages and reload the sampler."""


class ScriptedPolicy:
    """Fixed bash script. ``update`` reloads ``sampler_version`` from ``version``."""

    def __init__(self, commands: Optional[list[str]] = None):
        self.commands = list(commands or ["echo ready", "pwd"])
        self.version = 0
        self.sampler_version = 0
        self.updates: list[list[float]] = []

    async def sample(self, task: TbTask, trial: int) -> Optional[list[str]]:
        del task, trial
        return list(self.commands)

    async def update(self, rows: list[dict], grouped_advantages: list[list[float]]) -> None:
        del rows
        flat = [advantage for group in grouped_advantages for advantage in group]
        self.updates.append(flat)
        if any(advantage != 0.0 for advantage in flat):
            self.version += 1
            self.sampler_version = self.version


class VerlActorPolicy:
    """One veRL actor update. Sampling stays inside veRL's agent loop.

    ``update_actor`` is the trainer call that steps the GRPO loss and syncs
    weights into the rollout engine. This object is what a driver uses when a
    worker group is already alive. The full Ray loop is ``train --backend verl``.
    """

    def __init__(self, actor_rollout_wg=None):
        self.actor_rollout_wg = actor_rollout_wg
        self.version = 0
        self.sampler_version = 0

    async def sample(self, task: TbTask, trial: int) -> Optional[list[str]]:
        del task, trial
        raise RuntimeError("veRL samples inside the agent loop, not ScriptedPolicy.sample")

    async def update(self, rows: list[dict], grouped_advantages: list[list[float]]) -> None:
        del rows, grouped_advantages
        if self.actor_rollout_wg is None:
            raise RuntimeError(
                "No veRL actor worker group is attached. "
                "Launch scripts/run_tb_grpo.sh with TB_GRPO_BACKEND=verl on a GPU node."
            )
        from terminal_bench_grpo.grpo.verl_update import update_policy

        update_policy(self.actor_rollout_wg, None)
        self.version += 1
        self.sampler_version = self.version
