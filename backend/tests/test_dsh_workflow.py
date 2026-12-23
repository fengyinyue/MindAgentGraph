"""DAG/API integration: real dsh adapter + deterministic child process, not live inference."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.services import code_runner
from app.services.dag_executor import Workflow
from app.schemas import Node
from test_agent_workflow import node, edge, events, only


def test_dsh_default_model_does_not_inherit_deepseek_api_model():
    wf = Workflow(project_path=None, project_dir=None, provider="deepseek", model="global-api-model",
                  api_key=None, provider_keys={}, allow_code=True, max_concurrency=2, emit=lambda *_: None)
    execution = Node.model_validate(node("run", "code", data={"executionEngine": "deepseek-harness", "model": ""}))
    review = Node.model_validate(node("review", "task", data={"reviewEngine": "deepseek-harness", "reviewTargetNodeId": "run"}))
    assert wf.config(execution) == ("deepseek", None, "deepseek-harness")
    assert wf.config(review) == ("deepseek", None, "deepseek-harness")


def test_dsh_real_subprocess_adapter_workflow(monkeypatch, tmp_path):
    examples = Path(__file__).resolve().parents[2] / "examples"
    workspace = tmp_path / "work"
    shutil.copytree(examples / "fixtures" / "agent-repair-python", workspace)
    original_tests = (workspace / "test_calculator.py").read_bytes()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "initial"], cwd=workspace, check=True)
    cli = tmp_path / "dsh_fixture.py"
    cli.write_text(r'''
import json, pathlib, sys, os
def emit(v): print(json.dumps(v), flush=True)
args = sys.argv[1:]
prompt = sys.stdin.read()
assert args[args.index("--profile")+1] == "headless"
assert args[args.index("--approval-policy")+1] == "never"
assert "--json" in args and "--tools" not in args and "--add-dir" not in args
assert os.environ.get("DEEPSEEK_API_KEY") == "fixture-secret-dsh-key"
assert "fixture-secret-dsh-key" not in str(args) and "fixture-secret-dsh-key" not in prompt
read_only = args[args.index("--permission-mode")+1] == "read-only"
source = pathlib.Path("calculator.py")
fixed = "return unit_price_cents * quantity * (100 - discount_percent) // 100" in source.read_text()
if read_only:
    assert "--session-id" not in args
    if "独立只读审核" in prompt:
        sid = "session-review-fixed" if fixed else "session-review-first"
        answer = json.dumps({"passed": fixed, "feedback": "verified tests" if fixed else "fix percentage"})
    else:
        sid = "session-analysis"
        answer = "diagnosed price arithmetic"
else:
    sid = "session-implementation"
    resumed = "--session-id" in args
    if resumed:
        assert args[args.index("--session-id")+1] == sid
        assert "fix percentage" in prompt
    answer = "attempt done"
emit({"type":"session","sessionId":sid,"cwd":str(pathlib.Path.cwd())})
if not read_only:
    emit({"type":"tool_call","callId":"mutation","tool":"write_file","input":{"path":"calculator.py"}})
    if resumed:
        source.write_text("def total_price(unit_price_cents, quantity, discount_percent=0):\n"
                          "    if unit_price_cents < 0 or quantity < 0 or not 0 <= discount_percent <= 100:\n"
                          "        raise ValueError('invalid amount')\n"
                          "    return unit_price_cents * quantity * (100 - discount_percent) // 100\n")
    else:
        source.write_text(source.read_text() + "\n# first attempt still wrong\n")
    emit({"type":"tool_result","callId":"mutation","tool":"write_file","status":"completed","result":{"ok":True}})
emit({"type":"status","phase":"step_end","usage":{"inputTokens":12,"outputTokens":4}})
emit({"type":"final","sessionId":sid,"reason":{"kind":"completed"},"text":answer})
''')
    monkeypatch.setenv("MAG_DSH_CODE_CMD", shlex.join([sys.executable, str(cli)]))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    graph = json.loads((examples / "agent-dsh-repair.mag/graphs/main.json").read_text())
    result = events(TestClient(app).post("/run/dag", json={
        "graph": graph, "projectDir": str(workspace), "allowCode": True,
        "provider": "deepseek", "model": "do-not-use-global-model",
        "providerKeys": {"deepseek": "fixture-secret-dsh-key"},
    }))
    assert not only(result, "error"), result
    assert json.loads(only(result, "done")[-1]["results"]["review"])["passed"] is True
    sessions = [(x["nodeId"], x["sessionId"]) for x in only(result, "log") if x.get("sessionId")]
    assert sessions == [("analysis", "session-analysis"), ("implement", "session-implementation"),
                        ("review", "session-review-first"), ("implement", "session-implementation"),
                        ("review", "session-review-fixed")]
    assert [x["output"]["exitCode"] for x in only(result, "tool_result") if x["nodeId"] == "test"] == [1, 0]
    assert len([x for x in only(result, "diff") if x["nodeId"] == "implement"]) == 2
    assert (workspace / "test_calculator.py").read_bytes() == original_tests
    assert "fixture-secret-dsh-key" not in json.dumps(result)


def test_single_node_dsh_dispatch(monkeypatch, tmp_path):
    called = []
    async def fake_dsh(**kwargs):
        called.append(kwargs)
        yield "response"
    monkeypatch.setattr(code_runner, "run_node_deepseek_harness", fake_dsh)
    client = TestClient(app)
    for name in ["code", "analysis"]:
        path = "/run/node/code" if name == "code" else "/run/node/code-analysis"
        result = events(client.post(path, headers={"X-Provider-Key":"fixture-key"}, json={
            "node": {"id": "fixture", "title": "fixture", "type": name},
            "projectDir": str(tmp_path), "executionEngine": "deepseek-harness",
        }))
        assert not only(result, "error"), result
    assert [x["read_only"] for x in called] == [False, True]
    assert all(x["api_key"] == "fixture-key" for x in called)
