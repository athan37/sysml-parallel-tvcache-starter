"""Local git checkout sandbox for Harbor-style DeepSWE tasks (no Docker)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Optional

from deepswe_tvcache.tool_call import R2EToolCall
from tvclient import Sandbox, TestToolCall, ToolCall

# task_id -> {repo_url, base_commit, mirror_dir}
TASK_SPECS: Dict[str, dict] = {}
ROOT = Path(os.environ.get("LOCAL_SANDBOX_ROOT", "workspaces")).resolve()
_VERIFIER_LOCK = threading.Lock()
_VERIFIER_IMAGES: set[str] = set()


def register_task(task_id: str, repo_url: str, base_commit: str, mirror_dir: Path) -> None:
    actual_id = task_id.removeprefix("deep-swe-")
    TASK_SPECS[task_id] = {
        "repo_url": repo_url,
        "base_commit": base_commit,
        "mirror_dir": Path(mirror_dir),
        "task_dir": Path(os.environ.get("DEEPSWE_TASKS_ROOT", "vendor/deep-swe/tasks")) / actual_id,
        "runtime": os.environ.get("CONTAINER_RUNTIME", "docker"),
    }


async def _run(cmd: list[str], cwd: Optional[Path] = None, timeout: float = 120) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"Failed to execute: timeout after {timeout}s: {' '.join(cmd)}"
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


def _copytree(src: Path, dst: Path) -> None:
    """Copy a git worktree; tolerate dangling symlinks (common in test fixtures)."""
    try:
        shutil.copytree(src, dst, symlinks=True)
    except shutil.Error:
        # Fallback: rsync-like copy ignoring dangling links.
        if dst.exists():
            shutil.rmtree(dst)
        code = subprocess_run_copy(src, dst)
        if code != 0:
            raise


def subprocess_run_copy(src: Path, dst: Path) -> int:
    import subprocess

    dst.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["cp", "-a", str(src), str(dst)],
        capture_output=True,
        text=True,
    )
    # macOS cp -a still fails on dangling symlinks; use rsync if needed.
    if r.returncode != 0:
        r = subprocess.run(
            ["rsync", "-a", "--copy-links", f"{src}/", f"{dst}/"],
            capture_output=True,
            text=True,
        )
    return r.returncode


async def ensure_mirror(task_id: str, repo_url: str, base_commit: str) -> Path:
    ROOT.mkdir(parents=True, exist_ok=True)
    mirror = ROOT / "mirrors" / task_id
    if not (mirror / ".git").exists() and not (mirror / ".git").is_file():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        if mirror.exists():
            shutil.rmtree(mirror)
        code, out = await _run(
            ["git", "clone", "--filter=blob:none", repo_url, str(mirror)], timeout=600
        )
        if code != 0:
            raise RuntimeError(f"clone failed: {out}")
    code, out = await _run(["git", "fetch", "--depth", "1", "origin", base_commit], cwd=mirror, timeout=300)
    # shallow fetch of commit may fail; try unshallow-ish fetch
    if code != 0:
        await _run(["git", "fetch", "--depth", "50", "origin"], cwd=mirror, timeout=300)
        await _run(["git", "fetch", "origin", base_commit], cwd=mirror, timeout=300)
    code, out = await _run(["git", "checkout", "-f", base_commit], cwd=mirror, timeout=120)
    if code != 0:
        raise RuntimeError(f"checkout {base_commit} failed: {out}")
    register_task(task_id, repo_url, base_commit, mirror)
    return mirror


def _verify_harbor_patch(spec: dict, patch: Path) -> str:
    import tomllib

    task_dir = spec["task_dir"]
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    base_image = task_config["environment"]["docker_image"]
    runtime = os.environ.get("CONTAINER_RUNTIME", "docker")
    verifier_image = f"deepswe-verifier-{task_dir.name}"
    with _VERIFIER_LOCK:
        if verifier_image not in _VERIFIER_IMAGES:
            subprocess.run([runtime, "pull", base_image], check=True,
                           capture_output=True, text=True, timeout=2400)
            subprocess.run([runtime, "build", "--network=host", "-t", verifier_image,
                            str(task_dir / "tests")], check=True,
                           capture_output=True, text=True, timeout=2400)
            _VERIFIER_IMAGES.add(verifier_image)
    script = (
        "set -eu; mkdir -p /logs/artifacts /logs/verifier; "
        "cp /logs/input/model.patch /logs/artifacts/model.patch; "
        "bash /tests/test.sh"
    )
    volume = f"{patch}:/logs/input/model.patch:ro"
    timeout_s = float(task_config.get("verifier", {}).get("timeout_sec", 1800))
    container_name = f"deepswe-verify-{uuid.uuid4().hex[:12]}"
    subprocess.run(
        [runtime, "create", "--name", container_name, "--network=none", "--volume", volume,
         "--workdir", "/app", verifier_image, "bash", "-lc", script],
        check=True, capture_output=True, text=True, timeout=60,
    )
    combined = ""
    try:
        run = subprocess.run([runtime, "start", "-a", container_name], check=False,
                             capture_output=True, text=True, timeout=timeout_s)
        combined = run.stdout + run.stderr
        report = patch.with_name("reward.json")
        subprocess.run(
            [runtime, "cp", f"{container_name}:/logs/verifier/reward.json", str(report)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        reward = float(json.loads(report.read_text()).get("reward", 0))
    except Exception as error:
        raise RuntimeError(f"Harbor verifier did not report a reward: {error!r}\n{combined[-4000:]}") from error
    finally:
        subprocess.run([runtime, "rm", "-f", container_name],
                       capture_output=True, timeout=30)
    return ("pass\n" if reward >= 1 else "fail\n") + combined[-8000:]


class LocalRepoSandbox(Sandbox):
    """Fresh worktree per start(); fork() copies the worktree as a cold snapshot."""

    def __init__(self, task_name: str, env_id: Optional[str] = None):
        super().__init__(task_name, env_id)
        self.workdir: Optional[Path] = None
        self.container_name: Optional[str] = None
        self.snapshot_image: Optional[str] = None
        self.snapshot_parent: Optional[str] = None
        self.snapshot_container_name: Optional[str] = None
        if env_id and env_id.startswith("snapshot:"):
            _, self.snapshot_image, self.snapshot_container_name = env_id.split(":", 2)

    async def start(self) -> None:
        spec = TASK_SPECS.get(self.task_name)
        if spec is None:
            raise RuntimeError(f"task {self.task_name} not registered")
        import tomllib

        task_config = tomllib.loads((spec["task_dir"] / "task.toml").read_text())
        image = self.snapshot_image or task_config["environment"]["docker_image"]
        runtime = spec["runtime"]
        self.container_name = f"deepswe-agent-{uuid.uuid4().hex[:12]}"
        command = [runtime, "run", "-d", "--name", self.container_name,
                   "--network=none", "--workdir", "/app", image, "bash", "-lc", "sleep infinity"]
        result = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, text=True, timeout=2400
        )
        if result.returncode:
            raise RuntimeError(result.stderr[-2000:])
        self.workdir = Path("/app")
        self.env_id = f"container:{self.container_name}"

    async def fork(self) -> "LocalRepoSandbox":
        if not self.container_name:
            raise RuntimeError("cannot fork a stopped Harbor task container")
        spec = TASK_SPECS[self.task_name]
        image = f"deepswe-snapshot-{uuid.uuid4().hex[:12]}"
        result = await asyncio.to_thread(
            subprocess.run,
            [spec["runtime"], "commit", self.container_name, image],
            capture_output=True, text=True, timeout=2400,
        )
        if result.returncode:
            raise RuntimeError(result.stderr[-2000:])
        child = LocalRepoSandbox(self.task_name)
        child.snapshot_image = image
        child.snapshot_parent = self.container_name
        await child.start()
        child.env_id = f"snapshot:{image}:{child.container_name}"
        return child

    async def execute(self, tool_call: ToolCall) -> str:
        if not self.container_name:
            return "Failed to execute: agent container is not running"
        spec = TASK_SPECS[self.task_name]
        runtime = spec["runtime"]
        if isinstance(tool_call, TestToolCall):
            with tempfile.TemporaryDirectory() as directory:
                patch = Path(directory) / "model.patch"
                command = 'git add -A && git diff --cached --binary "$1"'
                with patch.open("wb") as output:
                    await asyncio.to_thread(
                        subprocess.run,
                        [runtime, "exec", "--workdir", "/app", self.container_name,
                         "bash", "-lc", command, "deepswe-patch", spec["base_commit"]],
                        stdout=output, stderr=subprocess.PIPE, check=True, timeout=1800,
                    )
                return await asyncio.to_thread(_verify_harbor_patch, spec, patch)
        if not isinstance(tool_call, R2EToolCall):
            return f"Failed to execute: unsupported {type(tool_call)}"
        command = tool_call.to_bash()
        return await self._container_command([command])

    async def _container_command(self, commands: list[str]) -> str:
        runtime = TASK_SPECS[self.task_name]["runtime"]
        output = []
        for command in commands:
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    [runtime, "exec", "--workdir", "/app", self.container_name, "bash", "-lc", command],
                    capture_output=True, text=True, timeout=180,
                )
            except subprocess.TimeoutExpired:
                output.append("Failed to execute: command timed out after 180s")
                continue
            output.append(result.stdout + result.stderr)
            if result.returncode:
                output.append(f"\nexit_code={result.returncode}")
        return "\n".join(output)[-8000:]

    async def stop(self) -> None:
        runtime = TASK_SPECS[self.task_name]["runtime"]
        was_unstarted_snapshot = self.container_name is None and self.snapshot_image is not None
        container_to_remove = self.container_name or self.snapshot_container_name
        if container_to_remove:
            await asyncio.to_thread(
                subprocess.run, [runtime, "rm", "-f", container_to_remove],
                capture_output=True, timeout=120,
            )
        if was_unstarted_snapshot:
            await asyncio.to_thread(
                subprocess.run, [runtime, "rmi", "-f", self.snapshot_image],
                capture_output=True, timeout=120,
            )
        self.snapshot_image = None
        self.snapshot_container_name = None
        self.container_name = None
        self.workdir = None
        self.env_id = None
