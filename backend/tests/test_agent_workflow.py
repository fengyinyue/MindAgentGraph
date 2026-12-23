"""Workflow-level regression tests: real FastAPI SSE transport, real local
deterministic test where possible, mocked paid model/CLI calls.

These tests do not claim a live model or external Codex invocation.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import Graph
from app.services import code_runner, dag_executor


def node(i, kind="prompt", *, data=None, **extra):
    return {
        "id": i, "type": kind, "title": i, "position": {"x": 0, "y": 0},
        "data": data or {}, **extra,
    }


def edge(a, b, **extra):
    return {"id": f"{a}-{b}", "source": a, "target": b, **extra}


def events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = []
    for block in response.text.split("\n\n"):
        if not block.strip():
            continue
        lines = block.splitlines()
        assert len(lines) == 2, block
        assert lines[0].startswith("event: "), block
        assert lines[1].startswith("data: "), block
        frames.append((lines[0].removeprefix("event: "), json.loads(lines[1][6:])))
    return frames


def run(nodes, links=(), **kwargs):
    return events(TestClient(app).post("/run/dag", json={
        "graph": {"nodes": nodes, "links": list(links)},
        "provider": "deepseek", "model": "default-deepseek",
        **kwargs,
    }))


def only(frames, kind):
    return [p for name, p in frames if name == kind]


def marker(name, value):
    return f"__{name}__:{json.dumps(value)}"


def review_nodes(retries=1):
    return [node("code", "code", data={"executionEngine": "codex-code", "model": "codex-custom"},
                 fileScope={"allow": ["result.txt"], "deny": []}),
            node("test", "test", data={"testCommand": "python -m pytest"}),
            node("review", "task", data={"reviewTargetNodeId": "code", "maxReviewRetries": retries,
                                         "provider": "anthropic", "model": "review-model"}),
            node("consumer", data={"provider": "openai", "model": "consumer-model"})]


def test_real_test_rework_dispatch_and_gate(monkeypatch, tmp_path):
    # A real local whitelisted subprocess must fail before the second code attempt.
    # Keep interpreter and pytest resolution within the project's test venv.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (tmp_path / "test_result.py").write_text(
        "from pathlib import Path\ndef test_result():\n"
        "    assert Path('result.txt').read_text() == 'fix'\n"
    )
    calls = []
    snapshots = []

    async def codex(**kw):
        calls.append(("code", kw))
        attempt = len([1 for t, _ in calls if t == "code"])
        path = Path(kw["project_dir"]) / "result.txt"
        path.write_text("wrong" if attempt == 1 else "fix")
        yield marker("log", {"status": "SESSION", "sessionId": "one-session", "message": "session"})
        yield marker("tool_start", {"id": "write", "tool": "file_change", "status": "running", "step": 1})
        yield marker("tool_result", {"id": "write", "tool": "file_change", "status": "done", "step": 1})
        yield marker("usage", {"inputTokens": 4, "outputTokens": 2})
        yield marker("files", ["~ result.txt"])
        yield marker("diff", {"diff": "real-diff-attempt-" + str(attempt), "warnings": []})
        yield f"code-attempt-{attempt}"

    async def reviewer(**kw):
        calls.append((kw["node_title"], kw))
        assert kw["strict"] is True
        if kw["node_title"] == "review":
            snaps = json.loads(kw["user_prompt"].split("\n\n")[-1])
            snapshots.append(snaps)
            if len(snapshots) == 1:
                assert snaps[1]["test_failed"] is True
                yield '{"passed":false,"feedback":"fix result"}'
            else:
                assert snaps[1]["test_failed"] is False
                yield '{"passed":true,"feedback":"test and diff verified"}'
        else:
            assert (tmp_path / "result.txt").read_text() == "fix"
            yield "consumer output"

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    monkeypatch.setattr(dag_executor, "run_node_stream", reviewer)
    result = run(review_nodes(), [edge("code", "test"), edge("test", "review"),
                                  edge("code", "consumer")], allowCode=True,
                 projectDir=str(tmp_path), providerKeys={"anthropic": "key-review", "openai": "key-consumer"})
    assert not only(result, "error"), result
    assert only(result, "done")[-1]["results"]["consumer"] == "consumer output"
    assert [x for x, _ in calls] == ["code", "review", "code", "review", "consumer"]
    code_args = [x for n, x in calls if n == "code"]
    assert code_args[0]["model"] == "codex-custom"
    assert code_args[0]["file_scope_allow"] == ["result.txt"]
    assert code_args[1]["resume_session_id"] == "one-session"
    assert "fix result" in code_args[1]["user_prompt"]
    rev_args = [x for n, x in calls if n == "review"]
    assert all(x["provider"] == "anthropic" and x["model"] == "review-model" and x["api_key"] == "key-review" for x in rev_args)
    consumer = calls[-1][1]
    assert (consumer["provider"], consumer["model"], consumer["api_key"]) == ("openai", "consumer-model", "key-consumer")
    assert len(only(result, "files")) == 2
    assert len(only(result, "diff")) == 2
    assert len(only(result, "usage")) == 2
    test_reports = [x["output"] for x in only(result, "tool_result") if x["nodeId"] == "test"]
    assert [r["exitCode"] for r in test_reports] == [1, 0]
    assert [x["status"] for x in only(result, "progress") if x["nodeId"] == "test"] == ["running", "error", "running", "done"]
    assert "key-review" not in json.dumps(result)
    assert "key-consumer" not in json.dumps(result)


@pytest.mark.parametrize("answer", ['just prose', '{"passed":"true","feedback":"ok"}', '{"passed":false,"feedback":""}'])
def test_malformed_review_fails_closed(monkeypatch, tmp_path, answer):
    async def codex(**kw):
        yield "done"

    async def text(**kw):
        assert kw["node_title"] == "review"
        yield answer

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    monkeypatch.setattr(dag_executor, "run_node_stream", text)
    nodes = [n for n in review_nodes() if n["id"] != "test"]
    result = run(nodes, [edge("code", "review"), edge("review", "consumer")],
                 allowCode=True, projectDir=str(tmp_path))
    assert only(result, "done")[-1]["failedAt"] == "review"
    assert len(only(result, "error")) == 1
    assert "consumer" not in only(result, "done")[-1]["results"]


def test_test_failure_cannot_be_overridden_and_retry_cap(monkeypatch, tmp_path):
    counts = {"code": 0, "test": 0, "review": 0}

    async def codex(**kw):
        counts["code"] += 1
        yield "reported success"

    async def failed_test(*args, **kwargs):
        counts["test"] += 1
        return {"exitCode": 7, "timedOut": False, "stderr": "assertion failed"}

    async def text(**kw):
        counts[kw["node_title"]] += 1
        yield '{"passed":true,"feedback":"looks good"}'

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    monkeypatch.setattr(dag_executor, "run_test_operator", failed_test)
    monkeypatch.setattr(dag_executor, "run_node_stream", text)
    result = run(review_nodes(2), [edge("code", "test"), edge("test", "review"), edge("code", "consumer")],
                 allowCode=True, projectDir=str(tmp_path))
    assert counts == {"code": 3, "test": 3, "review": 3}
    assert only(result, "done")[-1]["failedAt"] == "review"
    assert "consumer" not in only(result, "done")[-1]["results"]
    assert only(result, "error")


def test_bad_review_gate_preflight(monkeypatch, tmp_path):
    async def codex(**kw):
        pytest.fail("invalid review should fail before any write")
        yield ""

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    result = run(review_nodes(), [edge("code", "consumer")],
                 allowCode=True, projectDir=str(tmp_path))
    assert only(result, "done")[-1]["failedAt"] == "review"
    assert only(result, "error")


def test_parallel_ready_text_and_trace_filter(monkeypatch):
    barrier = asyncio.Event()
    started = set()
    calls = []

    async def text(**kw):
        title = kw["node_title"]
        calls.append(kw)
        if title in {"a", "b"}:
            started.add(title)
            if started == {"a", "b"}:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), timeout=1)
            yield title
        else:
            assert title == "c"
            assert len(kw["parent_outputs"]) == 2
            yield "joined"

    monkeypatch.setattr(dag_executor, "run_node_stream", text)
    result = run([node("a", data={"provider": "openai", "model": "o"}),
                  node("b", data={"provider": "anthropic", "model": "a"}),
                  node("c"),
                  node("trace", "tool", metadata={"traceNode": True}, data={"tool": "run_command"})],
                 [edge("a", "c"), edge("b", "c")], maxConcurrency=2,
                 providerKeys={"openai": "o-key", "anthropic": "a-key"})
    assert not only(result, "error"), result
    assert only(result, "done")[-1]["results"] == {"a": "a", "b": "b", "c": "joined"}
    selected = {kw["node_title"]: (kw["provider"], kw["model"], kw["api_key"]) for kw in calls}
    assert selected["a"] == ("openai", "o", "o-key")
    assert selected["b"] == ("anthropic", "a", "a-key")
    assert selected["c"] == ("deepseek", "default-deepseek", None)


def test_nested_subgraph_and_read_only_analysis_dispatch(monkeypatch, tmp_path):
    seen = []

    async def codex(**kw):
        seen.append(kw)
        assert kw["read_only"] is True
        yield "real analysis"

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    result = run([node("container", "subgraph", data={"children": {
        "nodes": [node("analyze", "analysis", data={"executionEngine": "codex-code"})],
        "links": [],
    }})], projectDir=str(tmp_path), allowCode=False)
    assert not only(result, "error"), result
    assert len(seen) == 1
    assert "real analysis" in only(result, "done")[-1]["results"]["container"]


def test_missing_cli_never_reported_success(monkeypatch, tmp_path):
    from app.services.providers.base import ProviderError

    async def codex(**kw):
        raise ProviderError("CLI unavailable")
        yield ""

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    result = run([node("code", "code", data={"executionEngine": "codex-code"})],
                 allowCode=True, projectDir=str(tmp_path))
    assert only(result, "done")[-1]["failedAt"] == "code"
    assert only(result, "error")
    assert not [p for p in only(result, "progress") if p["status"] == "done"]


@pytest.mark.asyncio
async def test_closing_generator_cancels_running_work(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def text(**kw):
        started.set()
        try:
            await asyncio.Future()
            yield ""
        finally:
            cancelled.set()

    monkeypatch.setattr(dag_executor, "run_node_stream", text)
    graph = Graph.model_validate({"nodes": [node("a")], "links": []})
    stream = dag_executor.run_dag_stream(graph=graph, project_path=None,
        provider="deepseek", model=None, api_key=None)
    await anext(stream)
    await asyncio.wait_for(started.wait(), timeout=1)
    await stream.aclose()
    await asyncio.wait_for(cancelled.wait(), timeout=1)


def test_local_codex_reviewer_is_independent_read_only_session(monkeypatch, tmp_path):
    harness_calls = []
    test_calls = []

    async def codex(**kw):
        harness_calls.append(kw)
        title = kw["node_title"]
        if title == "code":
            assert kw["read_only"] is False
            yield marker("log", {"status": "SESSION", "sessionId": "implementation-session", "message": "started"})
            yield marker("diff", {"diff": "actual-code-diff", "warnings": []})
            yield "completed implementation"
        else:
            assert title == "review"
            assert kw["read_only"] is True
            assert kw["resume_session_id"] is None
            number = sum(x["node_title"] == "review" for x in harness_calls)
            yield marker("log", {"status": "SESSION", "sessionId": f"review-session-{number}", "message": "started"})
            # Intermediate agent messages are not the verdict.
            yield "Reading actual files before independent judgment."
            if number == 1:
                yield '{"passed":false,"feedback":"fix implementation based on actual file"}'
            else:
                yield '{"passed":true,"feedback":"inspected corrected file"}'

    async def test_op(*args, **kw):
        test_calls.append(args)
        return {"exitCode": 0, "timedOut": False, "stdout": "deterministic assertions passed"}

    async def text(**kw):
        assert kw["node_title"] == "consumer", "review must use read-only Codex, not text fallback"
        yield "archived"

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    monkeypatch.setattr(dag_executor, "run_test_operator", test_op)
    monkeypatch.setattr(dag_executor, "run_node_stream", text)
    nodes = review_nodes()
    nodes[2]["data"]["provider"] = "local-codex"
    nodes[2]["data"]["model"] = "review-codex-model"
    result = run(nodes, [edge("code", "test"), edge("test", "review"), edge("review", "consumer")],
                 projectDir=str(tmp_path), allowCode=True)
    assert not only(result, "error"), result
    assert [x["node_title"] for x in harness_calls] == ["code", "review", "code", "review"]
    assert len(test_calls) == 2
    assert harness_calls[0]["resume_session_id"] is None
    assert harness_calls[2]["resume_session_id"] == "implementation-session"
    assert "fix implementation based on actual file" in harness_calls[2]["user_prompt"]
    assert all(harness_calls[i]["model"] == "review-codex-model" for i in (1, 3))
    assert only(result, "done")[-1]["results"]["review"] == '{"passed":true,"feedback":"inspected corrected file"}'
    assert only(result, "done")[-1]["results"]["consumer"] == "archived"


@pytest.mark.parametrize(
    "graph_dir,fixture_dir,source,expected_failed",
    [("agent-repair.mag", "agent-repair-python", "calculator.py", "9 failed"),
     ("agent-pcg-review.mag", "agent-pcg-python", "terrain_route.py", "5 failed")],
)
def test_distributable_examples_have_real_failing_then_passing_tests(
    monkeypatch, tmp_path, graph_dir, fixture_dir, source, expected_failed
):
    """Verify shipped graph and fixture together with actual pytest.
    Model repair/approval is mocked; no paid provider is invoked.
    """
    import shutil
    import subprocess

    examples = Path(__file__).resolve().parents[2] / "examples"
    workspace = tmp_path / "copy"
    shutil.copytree(examples / "fixtures" / fixture_dir, workspace)
    before = subprocess.run([sys.executable, "-m", "pytest", "-q"],
                            cwd=workspace, text=True, capture_output=True)
    assert before.returncode == 1 and expected_failed in before.stdout
    original_tests = {p.name: p.read_text() for p in workspace.glob("test_*.py")}
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])

    repairs = {
        "calculator.py": """def total_price(unit_price_cents, quantity, discount_percent=0):
    if unit_price_cents < 0 or quantity < 0 or not 0 <= discount_percent <= 100:
        raise ValueError('invalid amount')
    return unit_price_cents * quantity * (100 - discount_percent) // 100
""",
        "terrain_route.py": """import heapq
def route(grid, start, goal, max_climb=2):
    def valid(p):
        x, y = p
        return 0 <= y < len(grid) and 0 <= x < len(grid[y]) and grid[y][x] is not None
    if not valid(start) or not valid(goal):
        return []
    queue = [(0, start, [start])]
    seen = set()
    while queue:
        d, p, path = heapq.heappop(queue)
        if p in seen:
            continue
        if p == goal:
            return path
        seen.add(p)
        x, y = p
        for q in sorted(((x+1,y),(x-1,y),(x,y+1),(x,y-1))):
            qx, qy = q
            if q not in seen and valid(q):
                climb = abs(grid[y][x] - grid[qy][qx])
                if climb <= max_climb:
                    heapq.heappush(queue, (d + 1 + climb, q, path + [q]))
    return []
""",
    }

    async def codex(**kw):
        title = kw["node_title"]
        if "只读项目分析" in title:
            assert kw["read_only"] is True
            yield "identified failing source"
        elif "执行" in title:
            assert kw["read_only"] is False
            assert source in kw["file_scope_allow"]
            (Path(kw["project_dir"]) / source).write_text(repairs[source])
            yield marker("diff", {"diff": "modified source fixture", "warnings": []})
            yield marker("files", [f"~ {source}"])
            yield "implementation fixed"
        else:
            assert "独立审核" in title
            assert kw["read_only"] is True
            yield '{"passed":true,"feedback":"fixture assertions passed"}'

    async def summary(**kw):
        assert "通过后" in kw["node_title"]
        yield "verified example"

    monkeypatch.setattr(code_runner, "run_node_codex_code", codex)
    monkeypatch.setattr(dag_executor, "run_node_stream", summary)
    graph = json.loads((examples / graph_dir / "graphs/main.json").read_text())
    response = TestClient(app).post("/run/dag", json={
        "graph": graph, "projectDir": str(workspace), "allowCode": True,
        "provider": "local-codex",
    })
    result = events(response)
    assert not only(result, "error"), result
    assert only(result, "done")[-1]["results"]["summary"] == "verified example"
    after = subprocess.run([sys.executable, "-m", "pytest", "-q"],
                           cwd=workspace, text=True, capture_output=True)
    assert after.returncode == 0, after.stdout + after.stderr
    assert {p.name: p.read_text() for p in workspace.glob("test_*.py")} == original_tests


def test_distributable_repair_via_sse_and_real_codex_adapter_fake_process(monkeypatch, tmp_path):
    """Exercise the actual adapter/subprocess boundary, including resume args,
    file audit/diff, and real pytest on the distributable fixture.
    The CLI is an explicit deterministic substitute, not AI inference.
    """
    import shlex
    import shutil
    import subprocess

    examples = Path(__file__).resolve().parents[2] / "examples"
    workspace = tmp_path / "copy"
    shutil.copytree(examples / "fixtures" / "agent-repair-python", workspace)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "initial"], cwd=workspace, check=True)
    cli = tmp_path / "fake_codex_cli.py"
    cli.write_text(r'''
import json, pathlib, sys
def emit(value):
    print(json.dumps(value), flush=True)
argv = sys.argv
prompt = sys.stdin.read()
assert prompt
assert "--json" in argv
assert argv[argv.index("-a")+1] == "never"
assert "--dangerously-bypass-approvals-and-sandbox" not in argv
readonly = argv[argv.index("--sandbox")+1] == "read-only"
source = pathlib.Path("calculator.py")
if readonly:
    assert "resume" not in argv
    if "独立审核（退回 Codex）" in prompt:
        fixed = "return unit_price_cents * quantity * (100 - discount_percent) // 100" in source.read_text()
        session = "review-fixed" if fixed else "review-first"
        message = json.dumps({"passed": fixed, "feedback": "verified fixture" if fixed else "fix percentage arithmetic"})
    else:
        session = "analysis-session"
        message = "Found percentage and validation defects."
else:
    session = "implementation-session"
    if "resume" in argv:
        assert argv[argv.index("resume")+1] == session
        assert "fix percentage arithmetic" in prompt
        source.write_text("def total_price(unit_price_cents, quantity, discount_percent=0):\n"
                          "    if unit_price_cents < 0 or quantity < 0 or not 0 <= discount_percent <= 100:\n"
                          "        raise ValueError('invalid amount')\n"
                          "    return unit_price_cents * quantity * (100 - discount_percent) // 100\n")
    else:
        # First attempt knowingly incomplete to deterministically exercise rework.
        source.write_text(source.read_text() + "\n# first attempt: still buggy\n")
    emit({"type":"item.completed","item":{"id":"edit1","type":"file_change","status":"completed","changes":[{"path":"calculator.py","kind":"update"}]}})
    message = "Implementation attempt complete."
emit({"type":"thread.started","thread_id":session})
emit({"type":"turn.started"})
emit({"type":"item.completed","item":{"id":"msg","type":"agent_message","text":message}})
emit({"type":"turn.completed","usage":{"input_tokens":12,"output_tokens":4}})
''')
    monkeypatch.setenv("MAG_CODEX_CODE_CMD", shlex.join([sys.executable, str(cli)]))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])

    async def summary(**kw):
        assert "通过后" in kw["node_title"]
        yield "verified via fake CLI and real pytest"

    monkeypatch.setattr(dag_executor, "run_node_stream", summary)
    graph = json.loads((examples / "agent-repair.mag/graphs/main.json").read_text())
    result = events(TestClient(app).post("/run/dag", json={
        "graph": graph, "projectDir": str(workspace), "allowCode": True, "provider": "local-codex",
    }))
    assert not only(result, "error"), result
    assert only(result, "done")[-1]["results"]["summary"] == "verified via fake CLI and real pytest"
    sessions = [(x["nodeId"], x["sessionId"]) for x in only(result, "log") if x.get("sessionId")]
    assert sessions == [("analysis", "analysis-session"), ("implement", "implementation-session"),
                        ("review", "review-first"), ("implement", "implementation-session"),
                        ("review", "review-fixed")]
    test_outputs = [x["output"]["exitCode"] for x in only(result, "tool_result") if x["nodeId"] == "test"]
    assert test_outputs == [1, 0]
    diffs = [x["diff"] for x in only(result, "diff") if x["nodeId"] == "implement"]
    assert len(diffs) == 2 and all("calculator.py" in d for d in diffs)
