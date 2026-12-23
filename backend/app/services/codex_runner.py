"""Bridge to the installed Codex CLI, preserving the MAG event protocol.

Codex enforces its own workspace sandbox. MAG's file globs are a prompt
constraint plus a best-effort post-run audit, NOT a second OS sandbox. A caller
needing strict per-file isolation should run in a disposable, scoped workspace.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from app.services import code_runner as core
from app.services.providers.base import ProviderError

MAX_LINE = 8 * 1024 * 1024
MAX_FILES_REPORTED = 2000
_SESSION_ID = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


def _codex_prefix() -> list[str]:
    # The override is a *launcher prefix*, not a set of Codex exec flags.
    # This allows a full executable path or Python entrypoint while keeping
    # sandbox/approval arguments under MAG control.
    override = os.environ.get("MAG_CODEX_CODE_CMD")
    if override:
        if os.path.isfile(override):
            return [override]
        args = shlex.split(override, posix=True)
        if not args or any(arg.startswith("-") for arg in args):
            raise ProviderError("MAG_CODEX_CODE_CMD must be an executable or launcher prefix without flags")
        return args
    for name in ("codex.exe", "codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            return [found]
    raise ProviderError("Codex CLI not found in PATH; install and authenticate Codex first")


def _codex_args(model: str | None, read_only: bool, resume_session_id: str | None) -> list[str]:
    args = _codex_prefix() + [
        "-a", "never", "exec", "--json", "--color", "never",
        "--sandbox", "read-only" if read_only else "workspace-write",
        "--skip-git-repo-check",
    ]
    if model:
        args.extend(["--model", model])
    if resume_session_id:
        if not _SESSION_ID.fullmatch(resume_session_id) or resume_session_id.startswith("-"):
            raise ProviderError("Invalid Codex session identifier")
        args.extend(["resume", resume_session_id])
    args.append("-")
    return args


def _project_snapshot(project_dir: str) -> dict[str, tuple[int, ...]]:
    """Metadata audit including ignored files, deletions and symlinks.

    Does not open project data, follow symlinks, or inspect .git contents. A
    process modifying and restoring files between snapshots may evade the
    audit; it is not a filesystem sandbox.
    """
    snap: dict[str, tuple[int, ...]] = {}

    def raise_walk_error(err: OSError) -> None:
        raise err

    for root, dirs, names in os.walk(project_dir, followlinks=False, onerror=raise_walk_error):
        for name in list(dirs):
            p = os.path.join(root, name)
            if name == ".git":
                dirs.remove(name)
                continue
            # Record directories too, so deleted/added empty directories and
            # symlinks are observed; directory timestamp churn is not a file
            # modification.
            st = os.lstat(p)
            rel = os.path.relpath(p, project_dir).replace(os.sep, "/")
            if stat.S_ISLNK(st.st_mode):
                dirs.remove(name)
                snap[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            else:
                snap[rel + "/"] = (st.st_mode,)
        for name in names:
            if name == ".git":
                continue
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue
            rel = os.path.relpath(p, project_dir).replace(os.sep, "/")
            snap[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
    return snap


def _changed_paths(before: dict[str, tuple[int, ...]], after: dict[str, tuple[int, ...]]) -> list[str]:
    raw = [("+ " if rel not in before else "- " if rel not in after else "~ ") + rel
           for rel in sorted(before.keys() | after.keys()) if before.get(rel) != after.get(rel)]
    # Directory creation/deletion needn't be rejected when allowed files in
    # that directory already express the scope; empty directory changes remain.
    paths = [item[2:] for item in raw]
    return [item for item in raw if not (item.endswith("/") and any(
        other != item[2:] and other.startswith(item[2:]) for other in paths
    ))]


def _scope_violations(changed: list[str], allow: list[str], deny: list[str], read_only: bool) -> list[str]:
    violations = []
    for item in changed:
        rel = item[2:].rstrip("/")
        if read_only or (deny and core._matches_scope(rel, deny)) or (allow and not core._matches_scope(rel, allow)):
            violations.append(rel)
    return violations


def _safe_diff_path(project_dir: str, rel: str) -> bool:
    # Never read symlinks (including ancestor dirs), or a path escaping root.
    if core._normalize_rel_path(rel) is None or rel.endswith("/"):
        return False
    p = Path(project_dir, rel)
    return not any(part.is_symlink() for part in [p, *p.parents] if part != Path(project_dir).parent)


async def _git_identity(project_dir: str) -> tuple[str, str]:
    if not await core._is_git_repo(project_dir):
        return ("", "")
    _, oid, _ = await core._run_git(project_dir, ["rev-parse", "HEAD"])
    _, branch, _ = await core._run_git(project_dir, ["symbolic-ref", "-q", "HEAD"])
    return (oid.strip(), branch.strip())


class CodexEvents:
    """Map JSONL events to MAG's trace, usage, text and log markers."""
    def __init__(self) -> None:
        self.items: dict[str, tuple[int, str]] = {}
        self.step = 0
        self.completed = False
        self.failed = False
        self.failure = ""
        self.session_id: str | None = None

    @staticmethod
    def _log(status: str, message: str, **kwargs: Any) -> str:
        return core._marker("log", {"source": "codex", "level": "info", "status": status,
                                    "message": message[:4000], **kwargs})

    @staticmethod
    def _item_input(item: dict[str, Any]) -> dict[str, Any]:
        # Reasoning events are deliberately omitted. Only relevant tool inputs.
        args = {key: val for key, val in item.items() if key in
                {"command", "cwd", "changes", "server", "tool", "arguments", "query", "url", "name"}}
        raw = json.dumps(args, ensure_ascii=False, default=str)
        return args if len(raw) <= 12000 else {"truncated": True, "text": raw[:12000]}

    def consume(self, event: Any) -> list[str]:
        if not isinstance(event, dict):
            return []
        typ = event.get("type")
        if typ == "thread.started":
            sid = event.get("thread_id")
            if isinstance(sid, str) and _SESSION_ID.fullmatch(sid):
                self.session_id = sid
                return [self._log("SESSION", "Codex session started", sessionId=sid)]
            return []
        if typ == "turn.started":
            self.completed = False
            return [self._log("RUNNING", "Codex turn started")]
        if typ == "turn.completed":
            self.completed = True
            usage = event.get("usage")
            if isinstance(usage, dict):
                return [core._marker("usage", {"inputTokens": usage.get("input_tokens"),
                                                "outputTokens": usage.get("output_tokens"),
                                                "cachedInputTokens": usage.get("cached_input_tokens")})]
            return []
        if typ == "turn.failed":
            self.failed = True
            error = event.get("error", {})
            self.failure = str(error.get("message") if isinstance(error, dict) else error)[:2000]
            return [self._log("FAILED", self.failure or "Codex turn failed", level="error")]
        if typ == "error":
            # Codex may reconnect/retry before a successful turn.completed.
            self.failure = str(event.get("message") or "Codex reported an error")[:2000]
            return [self._log("ERROR", self.failure, level="warn")]
        if not isinstance(typ, str) or not typ.startswith("item."):
            return []
        item = event.get("item")
        if not isinstance(item, dict):
            return []
        kind = item.get("type")
        if kind == "agent_message":
            value = item.get("text")
            if typ != "item.completed" or not isinstance(value, str) or not value:
                return []
            # An agent message is text, not frame metadata. Prevent a model
            # response from accidentally becoming a reserved MAG marker.
            if re.match(r"^__[a-z_]+__:", value.lstrip()):
                value = "Agent: " + value
            return [value + "\n"]
        if kind in {"reasoning", "todo_list"}:
            return []
        if kind not in {"command_execution", "file_change", "mcp_tool_call", "web_search", "collab_tool_call", "dynamic_tool_call"}:
            return []
        item_id = str(item.get("id") or f"codex-item-{self.step + 1}")
        messages: list[str] = []
        tool = f"Codex {kind}"
        input_args = self._item_input(item)
        if item_id not in self.items:
            self.step += 1
            self.items[item_id] = (self.step, core._utc_now())
            messages.append(core._marker("tool_start", core._claude_tool_trace(
                tool_call_id=item_id, step=self.step, tool_name=tool, status="running",
                input_args=input_args, started_at=self.items[item_id][1],
            )))
        if typ == "item.completed":
            step, started_at = self.items.pop(item_id)
            exit_code = item.get("exit_code")
            status = str(item.get("status") or "completed")
            failed = status in {"failed", "error", "declined"} or (isinstance(exit_code, int) and exit_code != 0)
            result = {"status": status}
            for key in ("aggregated_output", "exit_code", "changes", "result", "error", "query"):
                if key in item:
                    result[key] = item[key]
            # Bound tool output retained in the graph / UI.
            raw = json.dumps(result, ensure_ascii=False, default=str)
            output = result if len(raw) <= 12000 else {"truncated": True, "text": raw[:12000]}
            messages.append(core._marker("tool_result", core._claude_tool_trace(
                tool_call_id=item_id, step=step, tool_name=tool, status="error" if failed else "done",
                input_args=input_args, started_at=started_at, output=output,
                error=(str(item.get("error") or (f"Tool exited with code {exit_code}" if exit_code else f"Tool status: {status}"))[:2000] if failed else None),
            )))
        return messages


async def run_node_codex_code(
    *, node_title: str, node_type: str, node_purpose: str, project_dir: str,
    file_scope_allow: list[str] | None = None, file_scope_deny: list[str] | None = None,
    parent_outputs: dict[str, str] | None = None, user_prompt: str | None = None,
    context_mode: str = "inherit", memory_text: str | None = None,
    system_prompt: str | None = None, model: str | None = None, run_id: str | None = None,
    read_only: bool = False, resume_session_id: str | None = None,
    timeout_seconds: int = 1800,
) -> AsyncIterator[str]:
    """Run a real Codex turn and return MAG SSE marker chunks or agent text.

    Fail closed on process failures, missing terminal completion, timeout,
    changed Git HEAD, read-only writes or observed out-of-scope writes.
    """
    run_id = run_id or f"codex-{uuid.uuid4().hex[:8]}"
    project_dir = os.path.realpath(project_dir)
    if not os.path.isdir(project_dir):
        raise ProviderError(f"Project directory not found: {project_dir}")
    if timeout_seconds <= 0:
        raise ProviderError("Codex timeout_seconds must be positive")
    args = _codex_args(model, read_only, resume_session_id)
    allow, deny = file_scope_allow or [], file_scope_deny or []
    try:
        baseline = await asyncio.to_thread(_project_snapshot, project_dir)
        git_before = await _git_identity(project_dir)
        before_status = await core._git_status_map(project_dir) if git_before != ("", "") else {}
        before_snapshots = await core._snapshot_dirty_files(
            project_dir, {p:s for p,s in before_status.items() if _safe_diff_path(project_dir, p)
                          and not _scope_violations(["~ " + p], allow, deny, False)}
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise ProviderError(f"Cannot establish Codex file audit baseline: {exc}") from exc

    prompt = "\n".join([
        "You are Codex CLI executing a MindAgentGraph node in its selected project.",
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
    yield core._marker("log", {"source": "codex", "status": "START", "level": "info",
                               "message": "Codex CLI execution started. File globs are post-run audited, not OS-enforced."})
    if run_id in core._CANCELLED_NATIVE_RUNS:
        core._CANCELLED_NATIVE_RUNS.discard(run_id)
        raise asyncio.CancelledError()

    proc = None
    reader_tasks: list[asyncio.Task] = []
    events = CodexEvents()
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
                *args, cwd=project_dir, env={**os.environ, "NO_COLOR": "1"},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE, **flags,
            )
            # Shared registry lets existing /cancel endpoint terminate Codex too.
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
                    raise ProviderError(f"Codex {stream} stream failed: {data}")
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
                    yield events._log("NON_JSON", "Unexpected non-JSON line from Codex CLI", level="warn")
                    continue
                for chunk in events.consume(data_json):
                    yield chunk
            await proc.wait()
            if run_id in core._CANCELLED_NATIVE_RUNS:
                raise asyncio.CancelledError()
            if proc.returncode:
                failure = f"Codex CLI exited with code {proc.returncode}"
            elif events.failed:
                failure = "Codex turn failed"
            elif not events.completed:
                failure = "Codex CLI did not emit turn.completed"
            if failure and events.failure:
                failure += ": " + events.failure
    except asyncio.CancelledError:
        if proc:
            await core._kill_process_tree(proc, run_id)
        raise
    except (TimeoutError, OSError, ProviderError) as exc:
        if proc:
            await core._kill_process_tree(proc, run_id)
        failure = f"Codex execution failed: {exc}" if not isinstance(exc, TimeoutError) else f"Codex execution timed out after {timeout_seconds}s"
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
            warnings.append(f"Codex changed {len(violations)} denied/out-of-scope file(s): " +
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
        yield core._marker("files", report_files)
        yield core._marker("diff", diff)
        if warnings:
            failure = "; ".join(([failure] if failure else []) + warnings)
    except (OSError, asyncio.TimeoutError) as exc:
        failure = f"{failure + '; ' if failure else ''}Post-run file audit failed: {exc}"
    if failure:
        raise ProviderError(failure)
