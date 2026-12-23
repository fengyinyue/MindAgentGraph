import asyncio
import json
import shlex
import subprocess
import sys

import pytest

from app.services.code_runner import cancel_code_run
from app.services.deepseek_harness_runner import run_node_deepseek_harness, _dsh_args
from app.services.providers.base import ProviderError


FAKE = """
import json, os, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_DSH_MODE", "success")
args = sys.argv[1:]
def emit(value):
    print(json.dumps(value), flush=True)
prompt = sys.stdin.read()
assert prompt and args[:2] == ["--profile","headless"]
assert args[args.index("--approval-policy") + 1] == "never"
assert args[args.index("--permission-mode") + 1] in {"read-only","workspace-write"}
assert "--json" in args and args[-1] == "-"
assert "--model" not in args and "--add-dir" not in args and "--tools" not in args
key = os.environ.get("DEEPSEEK_API_KEY", "")
assert key not in args
sid = args[args.index("--session-id") + 1] if "--session-id" in args else "session-fake"
if mode == "other-session":
    sid = "session-other"
emit({"type":"session","sessionId":sid,"cwd":str(Path.cwd())})
emit({"type":"thinking","text":"hidden reasoning"})
emit({"type":"text","text":"committed intermediate"})
emit({"type":"tool_call","tool":"bash","callId":"call1","input":{"command":"pytest"}})
if mode == "wait":
    time.sleep(60)
if mode == "denied":
    Path("forbidden.txt").write_text("not allowed")
elif mode == "ignored":
    Path(".hidden").write_text("unallowed ignored write")
elif mode == "deleted":
    Path("forbidden.txt").unlink()
elif mode in {"success","read-only-write"}:
    Path("allowed.txt").write_text("changed")
emit({"type":"tool_result","status":"completed","callId":"call1","result":"test output"})
if mode != "no-usage":
    emit({"type":"status","phase":"step_end","turn":0,"step":0,
          "usage":{"inputTokens":25,"outputTokens":7,"cacheReadTokens":2}})
if mode == "error":
    emit({"type":"error","message":"model refused"})
elif mode == "incomplete":
    pass
else:
    text = ("done: "+key) if mode == "redact" else '{"approved":true}'
    kind = "aborted" if mode == "failed" else "completed"
    final_sid = "session-wrong" if mode == "bad-final-session" else sid
    emit({"type":"final","sessionId":final_sid,"reason":{"kind":kind},"text":text})
if mode == "nonzero":
    sys.exit(4)
"""


@pytest.fixture()
def project(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    for name in ("allowed.txt", "forbidden.txt"):
        (workspace / name).write_text("before\n")
    (workspace / ".gitignore").write_text(".hidden\n")
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "initial"], cwd=workspace, check=True)
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    monkeypatch.setenv("MAG_DSH_CODE_CMD", shlex.join([sys.executable, str(script)]))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-inherited-test-key")
    return workspace


def args(project, **extra):
    return dict(node_title="task", node_type="code", node_purpose="test",
                project_dir=str(project), file_scope_allow=["allowed.txt"], **extra)


def payload(chunks, name):
    p = f"__{name}__:"
    return [json.loads(c[len(p):]) for c in chunks if c.startswith(p)]


@pytest.mark.asyncio
async def test_real_process_contract(project):
    chunks = [c async for c in run_node_deepseek_harness(**args(project))]
    assert (project / "allowed.txt").read_text() == "changed"
    assert payload(chunks, "files") == [["~ allowed.txt"]]
    assert "changed" in payload(chunks, "diff")[0]["diff"]
    assert payload(chunks, "tool_start")[0]["tool"] == "DSH bash"
    assert payload(chunks, "tool_result")[0]["status"] == "done"
    assert payload(chunks, "usage")[0]["inputTokens"] == 25
    assert any(e.get("sessionId") == "session-fake" for e in payload(chunks, "log"))
    assert [c for c in chunks if not c.startswith("__")] == ['{"approved":true}']
    assert not any("hidden reasoning" in c for c in chunks)


@pytest.mark.asyncio
async def test_resume_readonly_and_absent_usage(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "no-usage")
    chunks = [c async for c in run_node_deepseek_harness(
        **args(project, read_only=True, resume_session_id="session-resume"))]
    assert payload(chunks, "usage") == []
    assert payload(chunks, "files") == [[]]
    assert any(e.get("sessionId") == "session-resume" for e in payload(chunks, "log"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [
    ("error", "model refused"), ("failed", "aborted"),
    ("nonzero", "code 4"), ("incomplete", "completed final"),
    ("bad-final-session", "does not match"), ("denied", "out-of-scope"),
    ("ignored", "out-of-scope"), ("deleted", "out-of-scope"),
])
async def test_fail_closed(project, monkeypatch, mode, expected):
    monkeypatch.setenv("FAKE_DSH_MODE", mode)
    with pytest.raises(ProviderError, match=expected):
        async for _ in run_node_deepseek_harness(**args(project)):
            pass


@pytest.mark.asyncio
async def test_resume_wrong_session(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "other-session")
    with pytest.raises(ProviderError, match="different session"):
        async for _ in run_node_deepseek_harness(**args(project, resume_session_id="session-resume")):
            pass


@pytest.mark.asyncio
async def test_readonly_detects_write(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "read-only-write")
    with pytest.raises(ProviderError, match="out-of-scope"):
        async for _ in run_node_deepseek_harness(**args(project, read_only=True)):
            pass


@pytest.mark.asyncio
async def test_credential_not_in_args_or_output(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "redact")
    chunks = [c async for c in run_node_deepseek_harness(**args(project, api_key="private-explicit-test-key"))]
    assert "done: [REDACTED]" in chunks
    assert all("private-explicit-test-key" not in c for c in chunks)


@pytest.mark.asyncio
async def test_cancel_existing_endpoint(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "wait")
    observed_tool = asyncio.Event()
    async def consume():
        async for chunk in run_node_deepseek_harness(**args(project, run_id="dsh-cancel")):
            if chunk.startswith("__tool_start__:"):
                observed_tool.set()
    task = asyncio.create_task(consume())
    await asyncio.wait_for(observed_tool.wait(), timeout=8)
    assert await cancel_code_run("dsh-cancel")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=8)


@pytest.mark.asyncio
async def test_timeout(project, monkeypatch):
    monkeypatch.setenv("FAKE_DSH_MODE", "wait")
    with pytest.raises(ProviderError, match="timed out"):
        async for _ in run_node_deepseek_harness(**args(project, timeout_seconds=1)):
            pass


def test_safe_args_and_model(project):
    command = _dsh_args(None, True, "session-id")
    assert command[command.index("--permission-mode")+1] == "read-only"
    assert command[-3:] == ["--session-id", "session-id", "-"]
    with pytest.raises(ProviderError, match="configure the headless profile"):
        _dsh_args("explicit-model", False, None)
    with pytest.raises(ProviderError, match="Invalid"):
        _dsh_args(None, False, "--last")
