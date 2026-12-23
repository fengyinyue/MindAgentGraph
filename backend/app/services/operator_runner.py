"""Shared execution dispatch for individual nodes and DAG runs.
The harness owns task execution; MAG owns explicit policy, result routing and review.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, AsyncIterator
from app.services import code_runner
from app.services.providers.base import ProviderError

_WORKSPACE_LOCKS: dict[str, asyncio.Lock] = {}


def workspace_lock(project_dir: str) -> asyncio.Lock:
    return _WORKSPACE_LOCKS.setdefault(os.path.normcase(os.path.realpath(project_dir)), asyncio.Lock())


ENGINE_PROVIDER = {"native-tools": "deepseek", "claude-code": "local-claude", "codex-code": "local-codex", "deepseek-harness": "deepseek"}


async def run_code_operator(*, execution_engine: str, read_only: bool = False,
                            provider: str | None = None, api_key: str | None = None,
                            resume_session_id: str | None = None, **kwargs: Any) -> AsyncIterator[str]:
    if execution_engine not in ENGINE_PROVIDER:
        raise ProviderError(f"Unsupported execution engine: {execution_engine}")
    if read_only and execution_engine == "claude-code":
        raise ProviderError("Claude Code write engine cannot be used for read-only analysis; select Codex, DeepSeek Harness or Native Tools.")
    if execution_engine == "codex-code":
        runner = code_runner.run_node_codex_code(
            **kwargs, read_only=read_only, resume_session_id=resume_session_id
        )
    elif execution_engine == "deepseek-harness":
        runner = code_runner.run_node_deepseek_harness(
            **kwargs, api_key=api_key, read_only=read_only, resume_session_id=resume_session_id
        )
    elif execution_engine == "claude-code":
        runner = code_runner.run_node_claude_code(**kwargs)
    else:
        runner = code_runner.run_node_native_code(
            **kwargs, provider="deepseek", api_key=api_key, read_only=read_only
        )
    async with workspace_lock(kwargs["project_dir"]):
        async for chunk in runner:
            # Legacy runners can return a plain error line with no exception.
            if chunk.lstrip().startswith("[error]"):
                raise ProviderError(chunk.strip())
            yield chunk



async def run_test_operator(project_dir: str, command: str, timeout_seconds: int = 120) -> dict[str, Any]:
    """Run the same whitelisted deterministic test used by the manual test node."""
    async with workspace_lock(project_dir):
        return await code_runner._tool_run_command(
            project_dir, {"command": command, "timeoutSeconds": timeout_seconds}
        )


def split_code_marker(chunk: str) -> tuple[str, Any] | None:
    for name in ("files", "diff", "tool_start", "tool_result", "usage", "log"):
        prefix = f"__{name}__:"
        if chunk.strip().startswith(prefix):
            import json
            return name, json.loads(chunk.strip()[len(prefix):])
    return None
