"""Read-only plan and generated multi-module DAG: real CLI protocol fixture + real pytest."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import AgentPlanRequest, AgentEvidence, AgentRate
from app.services import agent_planner, code_runner
from app.services.agent_registry import evidence_order
from test_agent_workflow import events, only

PLAN = {"summary":"Two independently testable fixes", "modules":[
    {"id":"alpha","title":"Alpha","objective":"Fix a.py","acceptance":"test_a passes","dependsOn":[],"fileIds":[0],"testId":0},
    {"id":"beta","title":"Beta","objective":"Fix b.py","acceptance":"test_b passes","dependsOn":["alpha"],"fileIds":[1],"testId":1}
]}
FAKE = '''
import json, pathlib, sys, os
def send(**v): print(json.dumps(v),flush=True)
args=sys.argv[1:];prompt=sys.stdin.read()
assert os.environ["DEEPSEEK_API_KEY"]=="fixture-plan-key"
assert "fixture-plan-key" not in prompt
ro=args[args.index("--permission-mode")+1]=="read-only"
sid="session-"+str(os.getpid())
if "Workflow planner" in prompt:
    assert ro
    assert "approvedFileScopes" in prompt and "approvedTests" in prompt
    answer=PLAN_CONTENT
elif "独立验收" in prompt:
    assert ro
    answer='{"passed":true,"feedback":"verified"}'
elif ro: answer="Read-only analysis"
else:
    if "Alpha · 实施" in prompt:
        pathlib.Path("a.py").write_text("VALUE = 1\\n")
    elif "Beta · 实施" in prompt:
        assert pathlib.Path("a.py").read_text()=="VALUE = 1\\n"
        pathlib.Path("b.py").write_text("VALUE = 2\\n")
    else: raise AssertionError("unexpected node")
    answer="implemented"
send(type="session",sessionId=sid)
send(type="status",phase="step_end",usage={"inputTokens":15,"outputTokens":5})
send(type="final",sessionId=sid,reason={"kind":"completed"},text=answer)
'''


@pytest.fixture
def work(tmp_path, monkeypatch):
    root=tmp_path/"fixture";root.mkdir()
    for n, val in [("a",1),("b",2)]:
        (root/f"{n}.py").write_text("VALUE = 0\n")
        (root/f"test_{n}.py").write_text(f"from {n} import VALUE\ndef test_value():\n    assert VALUE == {val}\n")
    (root/".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    subprocess.run(["git","init","-q"],cwd=root,check=True)
    subprocess.run(["git","add","."],cwd=root,check=True)
    subprocess.run(["git","-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","before"],cwd=root,check=True)
    cli=tmp_path/"plan_cli.py";cli.write_text("PLAN_CONTENT = "+repr(json.dumps(PLAN))+"\n"+FAKE)
    monkeypatch.setenv("MAG_DSH_CODE_CMD", shlex.join([sys.executable,str(cli)]))
    monkeypatch.setenv("PATH",str(Path(sys.executable).parent)+os.pathsep+os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE","1")
    monkeypatch.setenv("PYTEST_ADDOPTS","-p no:cacheprovider")
    return root


def body(work, **extra):
    return {"projectDir":str(work),"goal":"Fix two modules with independent tests",
            "plannerEngine":"deepseek-harness","allowedFiles":["a.py","b.py"],
            "testCommands":["python -m pytest test_a.py","python -m pytest test_b.py","python -m pytest"],
            "finalTestId":2,"maxModules":3,"maxReviewRetries":1,**extra}


def test_plan_then_actual_module_workflow(work):
    client=TestClient(app)
    h={"X-Provider-Key":"fixture-plan-key"}
    baseline={p.name:p.read_bytes() for p in work.iterdir() if p.is_file()}
    resp=client.post("/agents/plan",json=body(work),headers=h)
    assert resp.status_code==200,resp.text
    result=resp.json()
    assert result["plan"]==PLAN and len(result["graph"]["nodes"])==10
    assert {p.name:p.read_bytes() for p in work.iterdir() if p.is_file()}==baseline
    assert "fixture-plan-key" not in resp.text
    assert result["usage"]["events"]==1
    graph=result["graph"]
    code=[n for n in graph["nodes"] if n["type"]=="code"]
    assert [n["fileScope"]["allow"] for n in code]==[["a.py"],["b.py"]]
    run=events(client.post("/run/dag",json={"graph":graph,"projectDir":str(work),
               "allowCode":True,"provider":"deepseek","providerKeys":{"deepseek":"fixture-plan-key"},
               "dispatchPolicy":{"engines":["deepseek-harness"],"maxAgentAttempts":6}}))
    assert not only(run,"error"),run
    assert only(run,"done")[-1]["agentAttempts"]==6
    assert [x["output"]["exitCode"] for x in only(run,"tool_result") if x.get("tool")=="run_command"]==[0,0,0]
    assert [x["outcome"] for x in only(run,"validation")]==["passed","passed"]
    for name in ["test_a.py","test_b.py"]:assert (work/name).read_bytes()==baseline[name]
    assert (work/"a.py").read_text()=="VALUE = 1\n" and (work/"b.py").read_text()=="VALUE = 2\n"


@pytest.mark.parametrize("mutate",[
    lambda m: m[0].update(fileIds=[99]),
    lambda m: m[0].update(fileIds=[True]),
    lambda m: m[0].update(testId=9),
    lambda m: m[0].update(command="rm -rf"),
    lambda m: m[0].update(dependsOn=["beta"]),
    lambda m: m[1].update(id="alpha"),
    lambda m: m[0].update(dependsOn=["unknown"]),
])
def test_plan_rejects_unapproved_scope_or_cycle(work,mutate):
    raw=json.loads(json.dumps(PLAN));mutate(raw["modules"])
    with pytest.raises(ValueError):
        agent_planner.parse_plan(json.dumps(raw),AgentPlanRequest.model_validate(body(work)))


@pytest.mark.parametrize("extra",[
    {"allowedFiles":["../private"]},
    {"testCommands":["python -m pytest; echo nope"],"finalTestId":0},
    {"testCommands":["python -m pytest ../test_x.py"],"finalTestId":0},
    {"testCommands":["python -m pytest test_missing.py"],"finalTestId":0},
    {"testCommands":["python -m pytest -k whatever"],"finalTestId":0},
])
def test_bad_request_rejected_before_planner(work,monkeypatch,extra):
    async def should_not_call(**kw):
        pytest.fail("invalid request reached CLI")
        yield ""
    monkeypatch.setattr(agent_planner,"run_code_operator",should_not_call)
    r=TestClient(app).post("/agents/plan",json=body(work,**extra))
    assert r.status_code==400


def test_adaptive_order_cold_start_quality_cost_and_no_unapproved():
    a,b="deepseek-harness","codex-code"
    ready={a,b,"claude-code"}
    def ev(engine,outcome,n,inp=1000):
        return [AgentEvidence(engine=engine,outcome=outcome,durationMs=1000,inputTokens=inp,outputTokens=100) for _ in range(n)]
    rates={a:AgentRate(inputPerMillion=1,outputPerMillion=1),b:AgentRate(inputPerMillion=2,outputPerMillion=2)}
    ordered=[a,b]
    assert evidence_order(ordered,ready,ev(b,"passed",3),rates)[0]==ordered
    assert evidence_order(ordered,ready,ev(a,"rejected",3)+ev(b,"passed",3),rates)[0]==[b,a]
    # Equal quality: user rate estimate breaks tie. No unapproved Claude even with perfect results.
    assert evidence_order([b,a],ready,ev(a,"passed",3)+ev(b,"passed",3)+ev("claude-code","passed",10),rates)[0]==[a,b]
    assert evidence_order([b,a],ready,ev(a,"passed",3)+ev(b,"passed",3),{})[0]==[b,a]


def test_targeted_pytest_parser():
    assert code_runner._parse_allowed_command("python -m pytest tests/test_road.py")[1][-1]=="tests/test_road.py"
    for cmd in ["pytest /tmp/test_x.py", "pytest ../test_x.py", "pytest -x", "pytest tests/test_a.py::test_x", "pytest tests/test_x.py && pwd"]:
        with pytest.raises(ValueError):code_runner._parse_allowed_command(cmd)


def test_adaptive_strategy_reaches_actual_dispatch(work,monkeypatch):
    from app.services import dag_executor
    from test_agent_workflow import node,edge,run
    calls=[]
    async def fake(**kw):
        calls.append((kw["node_title"],kw["execution_engine"],kw["read_only"]))
        if kw["node_type"]=="code":
            (Path(kw["project_dir"])/"a.py").write_text("VALUE = 1\n")
            yield "fixed"
        else:yield '{"passed":true,"feedback":"verified"}'
    monkeypatch.setattr(dag_executor,"run_code_operator",fake)
    monkeypatch.setattr(dag_executor,"available",lambda cap,**kwargs:True)
    nodes=[node("code","code",fileScope={"allow":["a.py"],"deny":[]}),
           node("test","test",data={"testCommand":"python -m pytest test_a.py"}),
           node("review","task",data={"reviewTargetNodeId":"code","maxReviewRetries":0})]
    history=([{"engine":"deepseek-harness","outcome":"rejected"}]*3+
             [{"engine":"codex-code","outcome":"passed"}]*3)
    result=run(nodes,[edge("code","test"),edge("test","review")],projectDir=str(work),allowCode=True,
               dispatchPolicy={"engines":["deepseek-harness","codex-code"],"maxAgentAttempts":2,"strategy":"validated","history":history})
    assert not only(result,"error"),result
    assert calls==[("code","codex-code",False),("review","deepseek-harness",True)]
    assert only(result,"validation")[0]["outcome"]=="passed"
    assert any("Validated routing" in x.get("routingReason","") for x in only(result,"progress") if x.get("routingReason"))


def test_obvious_insufficient_budget_preflight(work):
    from test_agent_workflow import node,edge,run
    nodes=[node("analysis","analysis"),node("code","code")]
    result=run(nodes,[edge("analysis","code")],projectDir=str(work),allowCode=True,
               dispatchPolicy={"engines":["deepseek-harness"],"maxAgentAttempts":1})
    assert "budget too small" in only(result,"error")[0]["message"]
    assert only(result,"done")[-1]["agentAttempts"]==0
    assert (work/"a.py").read_text()=="VALUE = 0\n"
