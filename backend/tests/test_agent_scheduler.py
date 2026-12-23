"""Actual DAG/SSE + pytest with two deterministic official-protocol CLI stand-ins.
No paid calls. Verify role selection, cross-engine escalation, limits and audit.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import dag_executor
from app.services.agent_registry import choose_agent, NoEligibleAgent
from test_agent_workflow import node, edge, run, only

ENGINES = ["deepseek-harness", "codex-code"]
FAKE_DSH = '''
import json, pathlib, sys, os
def send(**v): print(json.dumps(v), flush=True)
args = sys.argv[1:]
prompt = sys.stdin.read()
assert os.environ["DEEPSEEK_API_KEY"] == "fixture-secret"
assert "fixture-secret" not in prompt and "fixture-secret" not in str(args)
read_only = args[args.index("--permission-mode")+1] == "read-only"
assert args[args.index("--approval-policy")+1] == "never"
assert "--session-id" not in args
p = pathlib.Path("result.txt")
if read_only:
    sid = "dsh-review" if "独立验收" in prompt else "dsh-analysis"
    answer = '{"passed":true,"feedback":"actual result inspected"}' if "独立验收" in prompt else "Analyze and fix result"
    if "独立验收" in prompt: assert p.read_text() == "fixed"
else:
    sid = "dsh-writer"
    p.write_text("wrong")
    answer = "first attempt"
send(type="session", sessionId=sid)
send(type="status", phase="step_end", usage={"inputTokens":12,"outputTokens":4,"cacheReadTokens":2})
send(type="status", phase="step_end", usage={"inputTokens":6,"outputTokens":3})
send(type="final", sessionId=sid, reason={"kind":"completed"}, text=answer)
'''
FAKE_CODEX = '''
import json, pathlib, sys
def send(**v): print(json.dumps(v),flush=True)
args = sys.argv[1:]
prompt = sys.stdin.read()
assert "resume" not in args and "dsh-writer" not in args
assert args[args.index("-a")+1] == "never"
p=pathlib.Path("result.txt")
ro=args[args.index("--sandbox")+1]=="read-only"
if ro:
    assert p.read_text()=="wrong"
    answer='{"passed":false,"feedback":"actual deterministic test failed: fix result"}'
    sid="codex-review"
else:
    assert "actual deterministic test failed" in prompt
    p.write_text("fixed")
    answer="second attempt"
    sid="codex-writer"
send(type="thread.started",thread_id=sid)
send(type="item.completed",item={"id":"msg","type":"agent_message","text":answer})
send(type="turn.completed",usage={"input_tokens":20,"output_tokens":5,"cached_input_tokens":4})
'''

@pytest.fixture
def fixture(tmp_path, monkeypatch):
    work = tmp_path / "project"
    work.mkdir()
    (work / "result.txt").write_text("before")
    (work / "test_result.py").write_text("from pathlib import Path\ndef test_result():\n    assert Path('result.txt').read_text() == 'fixed'\n")
    (work / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "add", "."], cwd=work, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "before"], cwd=work, check=True)
    for name, script, env in [("dsh", FAKE_DSH, "MAG_DSH_CODE_CMD"), ("codex", FAKE_CODEX, "MAG_CODEX_CODE_CMD")]:
        f=tmp_path/(name+".py")
        f.write_text(script)
        monkeypatch.setenv(env, shlex.join([sys.executable,str(f)]))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE","1")
    monkeypatch.setenv("PYTEST_ADDOPTS","-p no:cacheprovider")
    return work


def graph():
    return [
        node("analysis", "analysis", data={"executionEngine":"native-tools"}),
        node("code","code", data={"executionEngine":"claude-code"}, fileScope={"allow":["result.txt"],"deny":["test_result.py"]}),
        node("test","test",data={"testCommand":"python -m pytest"}),
        node("review","task",data={"reviewTargetNodeId":"code","maxReviewRetries":1,"provider":"anthropic"}),
    ], [edge("analysis","code"),edge("code","test"),edge("test","review")]


def execute(work, engines=ENGINES, budget=12, **kwargs):
    nodes, links = graph()
    return run(nodes, links, projectDir=str(work), allowCode=True, providerKeys={"deepseek":"fixture-secret"},
               dispatchPolicy={"engines":engines,"maxAgentAttempts":budget}, **kwargs)


def test_registry_no_credentials_or_paths(fixture):
    response = TestClient(app).get("/agents/capabilities")
    assert response.status_code == 200
    caps = {c["id"]:c for c in response.json()["agents"]}
    assert set(caps) == {"deepseek-harness","codex-code","native-tools","claude-code"}
    assert caps["deepseek-harness"]["available"] and caps["codex-code"]["available"]
    assert not caps["deepseek-harness"]["authVerified"]
    assert caps["claude-code"]["roles"] == ["code"]
    assert str(fixture.parent) not in response.text
    assert "fixture-secret" not in response.text


def test_actual_dual_process_escalation_with_real_test(fixture):
    original_test=(fixture/"test_result.py").read_bytes()
    result=execute(fixture)
    assert not only(result,"error"),result
    terminal=only(result,"done")[-1]
    assert terminal["agentAttempts"]==5
    assert json.loads(terminal["results"]["review"])["passed"] is True
    routed=[(x["nodeId"],x["executionEngine"]) for x in only(result,"progress") if x["status"]=="running" and x.get("executionEngine")]
    assert routed==[("analysis","deepseek-harness"),("code","deepseek-harness"),("review","codex-code"),("code","codex-code"),("review","deepseek-harness")],result
    test_exits=[x["output"]["exitCode"] for x in only(result,"tool_result") if x["nodeId"]=="test"]
    assert test_exits==[1,0]
    metrics=[x for x in only(result,"metrics") if x["nodeId"]=="code"]
    assert len(metrics)==2
    assert metrics[0]["inputTokens"]==18 and metrics[0]["outputTokens"]==7 and metrics[0]["usageEvents"]==2
    assert metrics[1]["inputTokens"]==20 and metrics[1]["outputTokens"]==5
    assert all(x["durationMs"]>=0 for x in metrics)
    assert (fixture/"result.txt").read_text()=="fixed"
    assert (fixture/"test_result.py").read_bytes()==original_test
    assert "fixture-secret" not in json.dumps(result)
    assert "escalate from" in metrics[1]["routingReason"]


def test_budget_stops_before_next_write(fixture):
    result=execute(fixture,budget=3)
    assert only(result,"done")[-1]["agentAttempts"]==3
    assert only(result,"done")[-1]["failedAt"]=="code"
    assert "budget exhausted" in only(result,"error")[0]["message"]
    assert (fixture/"result.txt").read_text()=="wrong"
    assert not any(x.get("attempt")==2 and x["nodeId"]=="code" for x in only(result,"metrics"))


def test_no_unapproved_fallback_preflight(fixture, monkeypatch):
    monkeypatch.setattr(dag_executor,"available",lambda cap,**kwargs:cap.id=="codex-code")
    result=execute(fixture,engines=["deepseek-harness"])
    assert "No authorized available agent" in only(result,"error")[0]["message"]
    assert (fixture/"result.txt").read_text()=="before"
    assert only(result,"done")[-1]["agentAttempts"]==0


def test_review_capability_missing_preflight(fixture, monkeypatch):
    monkeypatch.setattr(dag_executor,"available",lambda cap,**kwargs:True)
    result=execute(fixture,engines=["native-tools","claude-code"])
    assert only(result,"done")[-1]["failedAt"]=="review"
    assert (fixture/"result.txt").read_text()=="before"


def test_one_agent_same_session_review_and_retry_selection():
    c, reason=choose_agent(["deepseek-harness"],"review",{"deepseek-harness"},reviewer_of="deepseek-harness")
    assert c.id=="deepseek-harness" and "fresh" in reason
    c, reason=choose_agent(["deepseek-harness"],"code",{"deepseek-harness"},prior="deepseek-harness")
    assert c.id=="deepseek-harness" and "retry" in reason
    with pytest.raises(NoEligibleAgent): choose_agent(["claude-code"],"analysis",{"claude-code"})


def test_invalid_policy_rejected():
    r=TestClient(app).post("/run/dag",json={"graph":{"nodes":[],"links":[]},"dispatchPolicy":{"engines":["not-a-real-engine"],"maxAgentAttempts":1}})
    assert r.status_code==422
