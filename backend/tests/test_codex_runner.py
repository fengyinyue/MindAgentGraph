import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.code_runner import cancel_code_run, run_node_codex_code
from app.services.codex_runner import _codex_args
from app.services.providers.base import ProviderError


FAKE = """
import json, os, pathlib, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_CODEX_MODE", "success")
def emit(value):
    print(json.dumps(value), flush=True)
prompt = sys.stdin.read()
assert prompt
assert "-a" in sys.argv and sys.argv[sys.argv.index("-a") + 1] == "never"
assert "--json" in sys.argv and "--sandbox" in sys.argv
assert "--dangerously-bypass-approvals-and-sandbox" not in sys.argv
emit({"type":"thread.started","thread_id":"session-test"})
emit({"type":"turn.started"})
emit({"type":"item.started","item":{"id":"cmd1","type":"command_execution","command":"pytest","status":"in_progress"}})
if mode == "wait":
    time.sleep(60)
if mode == "denied":
    Path("forbidden.txt").write_text("not allowed")
elif mode == "ignored":
    Path(".hidden").write_text("ignored write")
elif mode == "deleted":
    Path("forbidden.txt").unlink()
elif mode in {"success", "read-only-write"}:
    Path("allowed.txt").write_text("changed")
emit({"type":"item.completed","item":{"id":"cmd1","type":"command_execution","command":"pytest","aggregated_output":"tests passed","exit_code":0,"status":"completed"}})
emit({"type":"item.completed","item":{"id":"msg1","type":"agent_message","text":"done"}})
if mode == "failed":
    emit({"type":"turn.failed","error":{"message":"model refused"}})
elif mode == "incomplete":
    pass
else:
    emit({"type":"turn.completed","usage":{"input_tokens":25,"output_tokens":7,"cached_input_tokens":2}})
if mode == "nonzero":
    sys.exit(4)
"""


@pytest.fixture()
def project(tmp_path, monkeypatch):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    for name in ("allowed.txt", "forbidden.txt"):
        (project_dir / name).write_text("before\n")
    (project_dir / ".gitignore").write_text(".hidden\n")
    subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=project_dir, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "initial"], cwd=project_dir, check=True)
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    monkeypatch.setenv("MAG_CODEX_CODE_CMD", shlex.join([sys.executable, str(script)]))
    return project_dir


def args(project, **extra):
    return dict(node_title="task", node_type="code", node_purpose="test",
                project_dir=str(project), file_scope_allow=["allowed.txt"], **extra)


def payload(chunks, name):
    prefix = f"__{name}__:"
    return [json.loads(c[len(prefix):]) for c in chunks if c.startswith(prefix)]


@pytest.mark.asyncio
async def test_real_cli_protocol_fake_process(project):
    chunks = [c async for c in run_node_codex_code(**args(project))]
    assert (project / "allowed.txt").read_text() == "changed"
    assert payload(chunks, "files") == [["~ allowed.txt"]]
    assert "changed" in payload(chunks, "diff")[0]["diff"]
    assert payload(chunks, "tool_start")[0]["tool"] == "Codex command_execution"
    assert payload(chunks, "tool_result")[0]["status"] == "done"
    assert payload(chunks, "usage")[0]["inputTokens"] == 25
    assert any(e.get("sessionId") == "session-test" for e in payload(chunks, "log"))
    assert "done\n" in chunks


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [
    ("failed", "model refused"),
    ("nonzero", "code 4"),
    ("incomplete", "turn.completed"),
    ("denied", "out-of-scope"),
    ("ignored", "out-of-scope"),
    ("deleted", "out-of-scope"),
])
async def test_fail_closed(project, monkeypatch, mode, expected):
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    with pytest.raises(ProviderError, match=expected):
        async for _ in run_node_codex_code(**args(project)):
            pass


@pytest.mark.asyncio
async def test_readonly_detects_write(project, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MODE", "read-only-write")
    with pytest.raises(ProviderError, match="out-of-scope"):
        async for _ in run_node_codex_code(**args(project, read_only=True)):
            pass


@pytest.mark.asyncio
async def test_cancel_existing_endpoint(project, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MODE", "wait")
    observed_tool = asyncio.Event()

    async def consume():
        async for chunk in run_node_codex_code(**args(project, run_id="test-cancel")):
            if chunk.startswith("__tool_start__:"):
                observed_tool.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(observed_tool.wait(), timeout=8)
    assert await cancel_code_run("test-cancel")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=8)


@pytest.mark.asyncio
async def test_timeout(project, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MODE", "wait")
    with pytest.raises(ProviderError, match="timed out"):
        async for _ in run_node_codex_code(**args(project, timeout_seconds=1)):
            pass


def test_safe_args_and_session(project):
    command = _codex_args("model-name", True, "session-id")
    assert command[command.index("--sandbox")+1] == "read-only"
    assert command[-3:] == ["resume", "session-id", "-"]
    with pytest.raises(ProviderError, match="Invalid"):
        _codex_args(None, False, "--last")
