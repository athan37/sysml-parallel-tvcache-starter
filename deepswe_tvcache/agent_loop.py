"""One DeepSWE-style rollout: LLM ↔ multi-tool turns ↔ TVCache executor."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Type

from openai import AsyncOpenAI, BadRequestError

from deepswe_tvcache.parallel_batch import execute_batch_nocache, lookup_or_execute_batch
from deepswe_tvcache.prompts import SYSTEM_PROMPT, build_instance_prompt
from deepswe_tvcache.tool_call import R2EToolCall, parse_tool_calls
from tvclient import Sandbox, TvcacheToolExecutor

JSON_TOOL_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "deepswe_tool_turn",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "reasoning": {"type": "string"},
                "calls": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "enum": [
                                    "execute_bash",
                                    "file_view",
                                    "file_replace",
                                    "file_create",
                                    "search",
                                    "finish",
                                ],
                            },
                            "target": {"type": "string"},
                            "old_str": {"type": "string"},
                            "new_str": {"type": "string"},
                        },
                        "required": ["name", "target", "old_str", "new_str"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["reasoning", "calls"],
            "additionalProperties": False,
        },
    },
}

JSON_TOOL_PROMPT = """Solve the programming task in the checked-out repository at /app.
Every response must be a JSON object with:
- "reasoning": concise step-by-step analysis and plan for this turn (what you learned, what to edit next, and how to test).
- "calls": array of 1 to 5 tool calls. Each call has {"name", "target", "old_str", "new_str"}:
  * "file_view": view a file/dir. target=path, old_str="start,end" line range (or ""), new_str="".
  * "search": grep in repo. target=search_term, old_str=path (or "."), new_str="".
  * "file_replace": edit a file. target=path, old_str=exact text to replace, new_str=replacement text.
  * "file_create": create/overwrite file. target=path, old_str="", new_str=full file text.
  * "execute_bash": run a shell command. target=cmd, old_str="", new_str="".
  * "finish": submit when tests pass (must be the only call). target=brief summary, old_str="", new_str="".

Rules:
- Emit multiple independent "file_view" or "search" calls in ONE turn when exploring.
- Do not reread the same file lines repeatedly. Once you understand the issue, make edits with "file_replace"/"file_create", run focused tests via "execute_bash", verify they pass, and call "finish"."""


def _parse_json_calls(text: str) -> list[R2EToolCall]:
    rows = json.loads(text)["calls"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
        raise ValueError("Expected one to five tool calls")
    calls = []
    for index, row in enumerate(rows):
        name = row["name"]
        target = row["target"]
        old_str = row["old_str"]
        new_str = row["new_str"]
        if not all(isinstance(x, str) for x in (target, old_str, new_str)):
            raise ValueError("Tool fields must be strings")
        if name == "finish" and len(rows) == 1:
            calls.append(R2EToolCall("finish", {"command": "submit", "result": target}, call_id=f"call_{index}"))
        elif name == "execute_bash" and target.strip():
            calls.append(R2EToolCall("execute_bash", {"cmd": target}, call_id=f"call_{index}"))
        elif name == "file_view" and target.strip():
            calls.append(R2EToolCall("file_editor", {"command": "view", "path": target, "view_range": old_str}, call_id=f"call_{index}"))
        elif name == "file_replace" and target.strip() and old_str:
            calls.append(R2EToolCall("file_editor", {"command": "str_replace", "path": target, "old_str": old_str, "new_str": new_str}, call_id=f"call_{index}"))
        elif name == "file_create" and target.strip():
            calls.append(R2EToolCall("file_editor", {"command": "create", "path": target, "file_text": new_str}, call_id=f"call_{index}"))
        elif name == "search" and target.strip():
            calls.append(R2EToolCall("search", {"search_term": target, "path": old_str or "."}, call_id=f"call_{index}"))
        else:
            raise ValueError(f"Invalid tool call: {name}")
    return calls


def _recent_messages(messages: List[Dict[str, str]], budget: int = 48_000) -> List[Dict[str, str]]:
    """Keep the system prompt, task and most recent complete tool exchanges."""
    tail = messages[2:]
    size = sum(len(message["content"]) for message in messages)
    start = 0
    while size > budget and start + 2 < len(tail):
        size -= len(tail[start]["content"]) + len(tail[start + 1]["content"])
        start += 2
    return messages[:2] + tail[start:]


@dataclass
class CallRecord:
    call_id: str
    name: str
    args: dict
    latency_ms: float
    cache_hit: bool
    result_preview: str


@dataclass
class TurnRecord:
    step: int
    n_calls: int
    is_parallel: bool
    calls: List[CallRecord]
    assistant_preview: str
    model_latency_ms: float = 0.0


@dataclass
class RolloutResult:
    task_id: str
    trial: int
    reward: float
    turns: List[TurnRecord] = field(default_factory=list)
    n_steps: int = 0
    finished: bool = False
    verification: str = ""
    stop_reason: str = ""
    sandbox_start_ms: float = 0.0


async def run_rollout(
    *,
    task_id: str,
    trial: int,
    problem_statement: str,
    sandbox_cls: Type[Sandbox],
    client: AsyncOpenAI,
    model: str,
    repo_url: str = "",
    base_commit: str = "",
    harbor: bool = False,
    max_steps: int = 40,
    temperature: float = 0.7,
    tvcache_host: str = "127.0.0.1",
    tvcache_port: int = 7878,
    max_tokens: int = 12288,
    use_cache: bool = True,
    tool_format: str = "xml",
    model_trace: Path | None = None,
    prompt_char_budget: int = 48_000,
    grade_at_step_limit: bool = False,
    agent_budget_s: float | None = None,
) -> RolloutResult:
    structured = tool_format == "json"
    request_options = {"response_format": JSON_TOOL_FORMAT} if structured else {}
    instance_prompt = build_instance_prompt(
        problem_statement, task_id, repo_url, base_commit, harbor=harbor
    )
    if structured:
        instance_prompt = (
            "The repository is already checked out in the sandbox. Work from /app.\n\n"
            + problem_statement
        )
    messages: List[Dict[str, str]] = [
        {"role": "system", "content": JSON_TOOL_PROMPT if structured else SYSTEM_PROMPT},
        {"role": "user", "content": instance_prompt},
    ]
    history: List[R2EToolCall] = []
    result = RolloutResult(task_id=task_id, trial=trial, reward=0.0)

    async def _one_step(batch_fn, test_fn):
        nonlocal history
        invalid_turns = 0
        deadline = time.monotonic() + agent_budget_s if agent_budget_s is not None else None
        for step in range(max_steps):
            model_started = time.perf_counter()
            try:
                prompt_messages = _recent_messages(messages, prompt_char_budget)
                while True:
                    timeout = 600
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("agent time budget reached")
                        timeout = min(timeout, remaining)
                    try:
                        resp = await client.chat.completions.create(
                            model=model,
                            messages=prompt_messages,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            timeout=timeout,
                            **request_options,
                        )
                        break
                    except BadRequestError as error:
                        if (len(prompt_messages) <= 4
                                or "context length" not in str(error).lower()):
                            raise
                        prompt_messages = prompt_messages[:2] + prompt_messages[4:]
            except Exception as error:
                messages.append({"role": "user", "content": f"Model request failed: {error}"})
                result.verification = f"model request failed: {error}"
                break
            model_elapsed_ms = (time.perf_counter() - model_started) * 1000
            choice = resp.choices[0]
            text = choice.message.content or ""
            messages.append({"role": "assistant", "content": text})
            try:
                calls = _parse_json_calls(text) if structured else parse_tool_calls(text)
                parse_error = None if calls else "No XML tool call found"
            except (ValueError, TypeError, KeyError) as error:
                calls = []
                parse_error = str(error)
            if model_trace is not None:
                with model_trace.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({
                        "step": step, "finish_reason": choice.finish_reason,
                        "message": choice.message.model_dump(), "parse_error": parse_error,
                    }) + "\n")
            if not calls:
                invalid_turns += 1
                if invalid_turns >= 3:
                    result.verification = f"tool parser failed: {parse_error}"
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": "No valid tool call found. Use the tool format in the system prompt.",
                    }
                )
                continue
            invalid_turns = 0
            if deadline is not None and time.monotonic() >= deadline:
                result.verification = "agent time budget reached"
                break

            step_started = time.perf_counter()
            batch = await batch_fn(history, calls)
            step_elapsed = (time.perf_counter() - step_started) * 1000
            history.extend(calls)

            call_recs = []
            obs_parts = []
            finished = False
            for call, value, meta in batch:
                call_recs.append(
                    CallRecord(
                        call_id=meta.get("call_id", call.call_id),
                        name=call.function_name,
                        args=call.parameters,
                        latency_ms=meta.get("latency_ms", 0.0),
                        cache_hit=bool(meta.get("cache_hit")),
                        result_preview=(value or "")[:500],
                    )
                )
                obs_parts.append(
                    f"<function_results call_id={call.call_id} name={call.function_name}>\n"
                    f"{value}\n</function_results>"
                )
                if call.function_name in ("finish", "submit"):
                    finished = True

            turn = TurnRecord(
                step=step,
                n_calls=len(calls),
                is_parallel=len(calls) > 1,
                calls=call_recs,
                assistant_preview=text[:300],
                model_latency_ms=model_elapsed_ms,
            )
            result.turns.append(turn)
            result.n_steps = step + 1
            messages.append({"role": "user", "content": "\n\n".join(obs_parts)})

            if finished:
                result.finished = finished
                break

        if not result.finished:
            result.stop_reason = result.verification or "step limit reached"
        if result.finished or (grade_at_step_limit and result.turns):
            try:
                test_out = await test_fn(history)
                result.verification = test_out
                result.reward = 1.0 if test_out.startswith("pass\n") else 0.0
            except Exception as error:  # noqa: BLE001
                result.verification = f"verifier error: {error}"

    if use_cache:
        async with TvcacheToolExecutor(
            sandbox_cls, R2EToolCall, task_id, host=tvcache_host, port=tvcache_port
        ) as ex:
            ex.set_rollout_id(f"{task_id}_t{trial}_{int(time.time())}")

            async def batch_fn(hist, calls):
                return await lookup_or_execute_batch(ex, hist, calls)

            async def test_fn(hist):
                return await ex.test(hist)

            await _one_step(batch_fn, test_fn)
    else:
        sb = sandbox_cls(task_id)
        sandbox_started = time.perf_counter()
        await sb.start()
        result.sandbox_start_ms = (time.perf_counter() - sandbox_started) * 1000
        try:

            async def batch_fn(hist, calls):
                return await execute_batch_nocache(sb, calls)

            async def test_fn(hist):
                from tvclient import TestToolCall

                return await sb.execute(TestToolCall(""))

            await _one_step(batch_fn, test_fn)
        finally:
            await sb.stop()

    return result


def rollout_to_jsonable(r: RolloutResult) -> dict:
    return {
        "task_id": r.task_id,
        "trial": r.trial,
        "reward": r.reward,
        "n_steps": r.n_steps,
        "finished": r.finished,
        "verification": r.verification,
        "stop_reason": r.stop_reason,
        "sandbox_start_ms": r.sandbox_start_ms,
        "turns": [
            {
                "step": t.step,
                "n_calls": t.n_calls,
                "is_parallel": t.is_parallel,
                "assistant_preview": t.assistant_preview,
                "model_latency_ms": t.model_latency_ms,
                "calls": [asdict(c) for c in t.calls],
            }
            for t in r.turns
        ],
    }
