"""Official dsh headless agent adapter.

Protocol: deepseek-ai/deepseek-harness commit c6539eb (headless/src/json-stream.ts).
Permission presets are dsh's sandbox; MAG globs are a prompt restriction and a
best-effort post-run audit, not a separate OS sandbox. Profiles are not changed.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from typing import Any, AsyncIterator

from app.services import code_runner as core
from app.services.codex_runner import (
    MAX_LINE, MAX_FILES_REPORTED, _project_snapshot, _git_identity,
    _safe_diff_path, _scope_violations, _changed_paths,
)
from app.services.providers.base import ProviderError


def _dsh_prefix() -> list[str]:
    override = os.environ.get("MAG_DSH_CODE_CMD")
    if override:
        if os.path.isfile(override):
            return [override]
        args = shlex.split(override, posix=True)
        if not args or any(a.startswith("-") for a in args):
            raise ProviderError("MAG_DSH_CODE_CMD must be an executable or launcher prefix without flags")
        return args
    for name in ("dsh.exe", "dsh.cmd", "dsh"):
        found = shutil.which(name)
        if found:
            return [found]
    raise ProviderError("DeepSeek Harness CLI not found in PATH; install official dsh first")


def _dsh_args(model: str | None, read_only: bool, resume_session_id: str | None) -> list[str]:
    # The headless CLI has no --model flag. A model id alone cannot safely pick
    # one of the user's potentially custom provider routes (e.g. CC Switch).
    if model and model.strip():
        raise ProviderError("DeepSeek Harness headless uses its configured default model; "
                            "leave node model empty and configure the headless profile instead")
    args = _dsh_prefix() + [
        "--profile", "headless", "--permission-mode",
        "read-only" if read_only else "workspace-write",
        "--approval-policy", "never", "--json",
    ]
    if resume_session_id:
        if (len(resume_session_id) > 512 or not resume_session_id.strip()
                or resume_session_id.startswith("-") or any(ord(c) < 32 for c in resume_session_id)):
            raise ProviderError("Invalid DeepSeek Harness session id")
        args.extend(["--session-id", resume_session_id])
    args.append("-")
    return args


class DshEvents:
    """Project committed headless NDJSON events onto MAG's trace/usage/log markers."""
    def __init__(self, secret: str = "") -> None:
        self.secret = secret
        self.items: dict[str, tuple[int, str, str, dict[str, Any]]] = {}
        self.step = 0
        self.session_id: str | None = None
        self.completed = False
        self.failed = False
        self.failure = ""
        self.final_text = ""
        self.final_seen = False

    def _redact(self, value: str) -> str:
        return value.replace(self.secret, "[REDACTED]") if self.secret else value

    def _sanitize(self, value: Any) -> Any:
        # Redact before JSON serialization, including keys and escaped strings.
        # Never rewrite the protocol's marker prefix or serialized JSON syntax.
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            return {self._redact(str(k)): self._sanitize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize(v) for v in value]
        return value

    def _marker(self, kind: str, value: Any) -> str:
        return core._marker(kind, self._sanitize(value))

    def _log(self, status: str, message: str, **kwargs: Any) -> str:
        return self._marker("log", {"source": "deepseek-harness", "level": "info",
                                    "status": status, "message": message[:4000], **kwargs})

    def _fail(self, reason: str) -> list[str]:
        self.failed = True
        self.failure = self._redact(reason)[:2000]
        return [self._log("FAILED", self.failure, level="error")]

    def consume(self, event: Any) -> list[str]:
        if not isinstance(event, dict):
            return self._fail("DeepSeek Harness emitted a non-object JSON event")
        typ = event.get("type")
        if self.final_seen:
            return self._fail("DeepSeek Harness emitted an event after final")
        if typ == "error":
            return self._fail(str(event.get("message") or "DeepSeek Harness driver failed"))
        if typ == "session":
            sid = event.get("sessionId")
            if self.session_id is not None or not isinstance(sid, str) or len(sid) > 512 or not sid.strip():
                return self._fail("DeepSeek Harness emitted invalid or duplicate session")
            self.session_id = sid
            return [self._log("SESSION", "DeepSeek Harness session started", sessionId=sid)]
        if typ == "final":
            self.final_seen = True
            if not self.session_id or event.get("sessionId") != self.session_id:
                return self._fail("DeepSeek Harness final session does not match opening session")
            reason = event.get("reason")
            if not isinstance(reason, dict) or reason.get("kind") != "completed":
                return self._fail("DeepSeek Harness final reason: " + json.dumps(reason, ensure_ascii=False))
            if not isinstance(event.get("text"), str):
                return self._fail("DeepSeek Harness final event lacks text")
            self.final_text = event["text"]
            self.completed = True
            return []
        if typ == "thinking":
            return []
        if typ == "text":
            # Final text is canonical and must be the only answer data (review
            # nodes expect exact JSON). Keep committed intermediate text in logs.
            value = event.get("text")
            return [self._log("TEXT", value)] if isinstance(value, str) and value else []
        if typ == "status":
            phase = event.get("phase")
            usage = event.get("usage")
            markers = []
            if phase == "step_end" and isinstance(usage, dict):
                valid = lambda key: type(usage.get(key)) is int and usage[key] >= 0
                if valid("inputTokens") and valid("outputTokens"):
                    report = {key: usage[key] for key in ("inputTokens", "outputTokens", "totalTokens",
                                                         "cacheReadTokens", "cacheWriteTokens", "reasoningTokens")
                              if valid(key)}
                    if "cacheReadTokens" in report:
                        report["cachedInputTokens"] = report["cacheReadTokens"]
                    markers.append(self._marker("usage", report))
            return markers
        if typ == "tool_call":
            cid = event.get("callId")
            if not isinstance(cid, str) or not cid or cid in self.items:
                return [self._log("TRUNCATED", "Tool call identity absent or duplicate", level="warn")]
            self.step += 1
            tool = "DSH " + str(event.get("tool") or "(unknown)")
            payload = event.get("input")
            args = payload if isinstance(payload, dict) else {"raw": payload}
            if event.get("truncated"):
                args = {**args, "truncated": True}
            started = core._utc_now()
            self.items[cid] = (self.step, started, tool, args)
            return [self._marker("tool_start", core._claude_tool_trace(
                tool_call_id=cid, step=self.step, tool_name=tool, status="running",
                input_args=args, started_at=started,
            ))]
        if typ == "tool_result":
            cid = event.get("callId")
            if not isinstance(cid, str) or not cid:
                return [self._log("TRUNCATED", "Tool result identity absent", level="warn")]
            markers = []
            if cid not in self.items:
                self.step += 1
                started = core._utc_now()
                # The official stream can omit structured fields when bounded.
                self.items[cid] = (self.step, started, "DSH (unknown)", {})
                markers.append(self._marker("tool_start", core._claude_tool_trace(
                    tool_call_id=cid, step=self.step, tool_name="DSH (unknown)",
                    status="running", input_args={}, started_at=started)))
            step, started, tool, args = self.items.pop(cid)
            result = {key: event[key] for key in ("result", "error", "status", "truncated") if key in event}
            failed = event.get("status") != "completed" or bool(event.get("error"))
            markers.append(self._marker("tool_result", core._claude_tool_trace(
                tool_call_id=cid, step=step, tool_name=tool, status="error" if failed else "done",
                input_args=args, started_at=started, output=result,
                error=str(event.get("error") or "Tool did not complete")[:2000] if failed else None)))
            return markers
        return []

async def run_node_deepseek_harness(
    *, node_title: str, node_type: str, node_purpose: str, project_dir: str,
    file_scope_allow: list[str] | None = None, file_scope_deny: list[str] | None = None,
    parent_outputs: dict[str, str] | None = None, user_prompt: str | None = None,
    context_mode: str = "inherit", memory_text: str | None = None,
    system_prompt: str | None = None, model: str | None = None, run_id: str | None = None,
    read_only: bool = False, resume_session_id: str | None = None,
    timeout_seconds: int = 1800, api_key: str | None = None,
) -> AsyncIterator[str]:
    """Run a real DeepSeek Harness turn and return MAG SSE marker chunks or agent text.

    Fail closed on process failures, missing terminal completion, timeout,
    changed Git HEAD, read-only writes or observed out-of-scope writes.
    """
    run_id = run_id or f"dsh-{uuid.uuid4().hex[:8]}"
    project_dir = os.path.realpath(project_dir)
    if not os.path.isdir(project_dir):
        raise ProviderError(f"Project directory not found: {project_dir}")
    if timeout_seconds <= 0:
        raise ProviderError("DeepSeek Harness timeout_seconds must be positive")
    args = _dsh_args(model, read_only, resume_session_id)
    allow, deny = file_scope_allow or [], file_scope_deny or []
    env = {**os.environ, "NO_COLOR": "1"}
    if api_key:
        env["DEEPSEEK_API_KEY"] = api_key
    secret = env.get("DEEPSEEK_API_KEY", "")
    def redact(value: str) -> str:
        return value.replace(secret, "[REDACTED]") if secret else value
    try:
        baseline = await asyncio.to_thread(_project_snapshot, project_dir)
        git_before = await _git_identity(project_dir)
        before_status = await core._git_status_map(project_dir) if git_before != ("", "") else {}
        before_snapshots = await core._snapshot_dirty_files(
            project_dir, {p:s for p,s in before_status.items() if _safe_diff_path(project_dir, p)
                          and not _scope_violations(["~ " + p], allow, deny, False)}
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise ProviderError(f"Cannot establish DeepSeek Harness file audit baseline: {exc}") from exc

    prompt = "\n".join([
        "You are DeepSeek Harness executing a MindAgentGraph node in its selected project.",
        "Analyze without changing any file." if read_only else "Implement the task directly and verify the result.",
        "Respect file allow/deny rules; do not commit, switch branches, or push. "
        "Do not request escalated permissions. Report concrete evidence and remaining limitations.",
        core._build_native_user_message(
            node_title=node_title, node_type=node_type, node_purpose=node_purpose,
            project_dir=project_dir, file_scope_allow=allow, file_scope_deny=deny,
            parent_outputs=parent_outputs, user_prompt=user_prompt, context_mode=context_mode,
            memory_text=memory_text, system_prompt=system_prompt, read_only=read_only,
        ),
    ])
    yield core._marker("log", {"source": "deepseek-harness", "status": "START", "level": "info",
                               "message": "DeepSeek Harness CLI execution started. File globs are post-run audited, not OS-enforced."})
    if run_id in core._CANCELLED_NATIVE_RUNS:
        core._CANCELLED_NATIVE_RUNS.discard(run_id)
        raise asyncio.CancelledError()

    proc = None
    reader_tasks: list[asyncio.Task] = []
    events = DshEvents(secret)
    failure: str | None = None
    queue: asyncio.Queue[tuple[str, bytes | Exception | None]] = asyncio.Queue(maxsize=256)

    async def pump(name: str, stream: asyncio.StreamReader | None) -> None:
        try:
            if stream:
                async for line in stream:
                    await queue.put((name, line))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await queue.put((name, exc))
        await queue.put((name, None))

    try:
        flags: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                 else {"start_new_session": True})
        async with asyncio.timeout(timeout_seconds):
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=project_dir, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE, **flags,
            )
            # Shared registry lets existing /cancel endpoint terminate DeepSeek Harness too.
            core._ACTIVE_CLAUDE_RUNS[run_id] = proc
            reader_tasks = [asyncio.create_task(pump("stdout", proc.stdout)),
                            asyncio.create_task(pump("stderr", proc.stderr))]
            if proc.stdin:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
            pending = {"stdout", "stderr"}
            while pending:
                if run_id in core._CANCELLED_NATIVE_RUNS:
                    raise asyncio.CancelledError()
                stream, data = await queue.get()
                if data is None:
                    pending.discard(stream)
                    continue
                if isinstance(data, Exception):
                    raise ProviderError(f"DeepSeek Harness {stream} stream failed: {data}")
                line = data.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if stream == "stderr":
                    yield events._log("STDERR", line, level="warn")
                    continue
                try:
                    data_json = json.loads(line)
                except json.JSONDecodeError:
                    # A complete turn is required, so malformed output alone is
                    # never interpreted as successful execution.
                    yield events._log("NON_JSON", "Unexpected non-JSON line from DeepSeek Harness CLI", level="warn")
                    continue
                for chunk in events.consume(data_json):
                    yield chunk
            await proc.wait()
            if run_id in core._CANCELLED_NATIVE_RUNS:
                raise asyncio.CancelledError()
            if proc.returncode:
                failure = f"DeepSeek Harness CLI exited with code {proc.returncode}"
            elif events.failed:
                failure = "DeepSeek Harness turn failed"
            elif not events.completed:
                failure = "DeepSeek Harness CLI did not emit a completed final event"
            elif resume_session_id and events.session_id != resume_session_id:
                failure = "DeepSeek Harness resumed a different session"
            if failure and events.failure:
                failure += ": " + events.failure
    except asyncio.CancelledError:
        if proc:
            await core._kill_process_tree(proc, run_id)
        raise
    except (TimeoutError, OSError, ProviderError) as exc:
        if proc:
            await core._kill_process_tree(proc, run_id)
        failure = f"DeepSeek Harness execution failed: {exc}" if not isinstance(exc, TimeoutError) else f"DeepSeek Harness execution timed out after {timeout_seconds}s"
    finally:
        if proc is not None and proc.returncode is None:
            await core._kill_process_tree(proc, run_id)
        for task in reader_tasks:
            if not task.done():
                task.cancel()
        if reader_tasks:
            await asyncio.gather(*reader_tasks, return_exceptions=True)
        core._ACTIVE_CLAUDE_RUNS.pop(run_id, None)
        core._CANCELLED_NATIVE_RUNS.discard(run_id)

    # Fail the run if the observed files violate the scope. Do not restore or
    # delete changes automatically (the selected workspace may contain user work).
    try:
        after = await asyncio.to_thread(_project_snapshot, project_dir)
        changed = _changed_paths(baseline, after)
        git_after = await _git_identity(project_dir)
        violations = _scope_violations(changed, allow, deny, read_only)
        warnings: list[str] = []
        if git_before != git_after:
            warnings.append("Git HEAD or branch changed unexpectedly")
        if violations:
            warnings.append(f"DeepSeek Harness changed {len(violations)} denied/out-of-scope file(s): " +
                            ", ".join(violations[:30]))
        report_files = changed[:MAX_FILES_REPORTED]
        if len(report_files) < len(changed):
            warnings.append(f"File audit report truncated: {len(changed)} files changed")
        blocked = set(violations)
        # Collect text diffs for safe, authorized paths only. Ignore git-ignored
        # outputs for the diff, but still audit/report their changed paths.
        after_status = await core._git_status_map(project_dir) if git_after != ("", "") else {}
        diff_candidates = [item for item in report_files if item[2:].rstrip("/") not in blocked
                           and item[2:] in (before_status.keys() | after_status.keys())
                           and _safe_diff_path(project_dir, item[2:])]
        diff = await core._capture_code_diff(project_dir, diff_candidates, before_status, before_snapshots)
        diff["changedFiles"] = report_files
        diff["warnings"] = [*list(diff.get("warnings", [])), *warnings]
        yield events._marker("files", report_files)
        yield events._marker("diff", diff)
        if warnings:
            failure = "; ".join(([failure] if failure else []) + warnings)
    except (OSError, asyncio.TimeoutError) as exc:
        failure = f"{failure + '; ' if failure else ''}Post-run file audit failed: {exc}"
    if failure:
        raise ProviderError(redact(failure))
    if events.final_text:
        final = redact(events.final_text)
        if re.match(r"^__[a-z_]+__:", final.lstrip()):
            final = "Agent: " + final
        yield final
