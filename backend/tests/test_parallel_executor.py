"""Real Git worktrees, actual CLI subprocess protocol stand-ins and real pytest."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.schemas import AgentPlanRequest
from app.services.agent_planner import parse_plan,compile_graph
from test_agent_workflow import events,only

FAKE = '''
import json, pathlib, sys, os, time
def send(**v):print(json.dumps(v),flush=True)
args=sys.argv[1:];prompt=sys.stdin.read()
assert os.environ["DEEPSEEK_API_KEY"]=="fixture-parallel-key"
assert "fixture-parallel-key" not in prompt
ro=args[args.index("--permission-mode")+1]=="read-only"
sid=args[args.index("--session-id")+1] if "--session-id" in args else "session-"+str(os.getpid())
mode=os.environ.get("FAKE_PARALLEL_MODE","normal")
if "独立验收" in prompt:
    assert ro
    answer='{"passed":true,"feedback":"verified"}'
elif ro:
    answer="analysis ready"
else:
    # Delay distinct real subprocesses to prove overlapping execution.
    time.sleep(0.5)
    if "Alpha · 实施" in prompt:
        pathlib.Path("shared.py" if mode=="conflict" else "a.py").write_text("VALUE = 1\\n")
    elif "Beta · 实施" in prompt:
        pathlib.Path("shared.py" if mode=="conflict" else "b.py").write_text("VALUE = "+("0" if mode=="failure" else "2")+"\\n")
        if mode=="scope":pathlib.Path("outside.txt").write_text("not allowed")
    elif "Gamma · 实施" in prompt:
        assert pathlib.Path("a.py").read_text()=="VALUE = 1\\n"
        assert pathlib.Path("b.py").read_text()=="VALUE = 2\\n"
        pathlib.Path("c.py").write_text("VALUE = 3\\n")
    else:raise AssertionError("unexpected writer")
    answer="implemented"
send(type="session",sessionId=sid)
send(type="status",phase="step_end",usage={"inputTokens":10,"outputTokens":2})
send(type="final",sessionId=sid,reason={"kind":"completed"},text=answer)
'''


def git(path,*args):
    return subprocess.check_output(["git",*args],cwd=path,text=True).strip()


@pytest.fixture
def work(tmp_path,monkeypatch):
    root=tmp_path/"source";root.mkdir()
    for n,val in [("a",1),("b",2),("c",3)]:
        (root/f"{n}.py").write_text("VALUE = 0\n")
        (root/f"test_{n}.py").write_text(f"from {n} import VALUE\ndef test_value():\n    assert VALUE == {val}\n")
    (root/".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    cli=tmp_path/"fake_dsh.py";cli.write_text(FAKE)
    monkeypatch.setenv("MAG_DSH_CODE_CMD",shlex.join([sys.executable,str(cli)]))
    monkeypatch.setenv("PATH",str(Path(sys.executable).parent)+os.pathsep+os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE","1")
    monkeypatch.setenv("PYTEST_ADDOPTS","-p no:cacheprovider")
    commit(root)
    return root


def commit(root):
    if not (root/".git").exists():subprocess.run(["git","init","-q"],cwd=root,check=True)
    subprocess.run(["git","add","."],cwd=root,check=True)
    subprocess.run(["git","-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","fixture"],cwd=root,check=True)


def graph(work,count=3,conflict=False):
    names=["Alpha","Beta","Gamma"][:count]
    scopes=["shared.py"] if conflict else ["a.py","b.py","c.py"][:count]
    tests=[f"python -m pytest test_{x}.py" for x in ["a","b","c"][:count]]+["python -m pytest"]
    req=AgentPlanRequest(projectDir=str(work),goal="Fix independently tested modules",
        plannerEngine="deepseek-harness",allowedFiles=scopes,testCommands=tests,
        finalTestId=len(tests)-1,maxModules=count,maxReviewRetries=0)
    plan={"summary":"Parallel modules","modules":[{"id":name.lower(),"title":name,
        "objective":"Implement required value","acceptance":"targeted pytest passes",
        "dependsOn":["alpha","beta"] if name=="Gamma" else [],
        "fileIds":[0 if conflict else i],"testId":i} for i,name in enumerate(names)]}
    spec,levels=parse_plan(json.dumps(plan),req)
    return compile_graph(spec,levels,req,scopes,tests).model_dump(by_alias=True)


def execute(work,g,*,budget=12,workers=2,**other):
    response=TestClient(app).post("/run/dag",json={"graph":g,"projectDir":str(work),"allowCode":True,
        "provider":"deepseek","providerKeys":{"deepseek":"fixture-parallel-key"},
        "dispatchPolicy":{"engines":["deepseek-harness"],"maxAgentAttempts":budget,"parallelWorkers":workers},**other})
    return events(response)


def report(frames):
    return only(frames,"workspace")[-1]


def test_real_parallel_worktrees_dependency_and_delivery(work):
    base=git(work,"rev-parse","HEAD")
    original={p.name:p.read_bytes() for p in work.iterdir() if p.is_file()}
    result=execute(work,graph(work),budget=9)
    assert not only(result,"error"),result
    state=report(result)
    assert state["status"]=="ready" and state["sourceUnchanged"] and state["finalTestPassed"]
    assert state["agentAttempts"]==9
    assert {p.name:p.read_bytes() for p in work.iterdir() if p.is_file()}==original
    assert git(work,"rev-parse","HEAD")==base and git(work,"status","--porcelain")==""
    assert len(git(work,"worktree","list","--porcelain").split("worktree "))==2
    a,b,c=state["modules"]
    assert a["baseCommit"]==b["baseCommit"]==base
    assert c["baseCommit"]==b["integratedCommit"]
    assert len({m["workDir"] for m in state["modules"]})==3
    assert all(m["status"]=="integrated" for m in state["modules"])
    assert git(Path(state["integrationDir"]),"remote")==""
    assert Path(state["patch"]).is_file()
    patch=Path(state["patch"]).read_text()
    assert all("b/"+f+".py" in patch for f in "abc")
    assert "test_a.py" not in patch
    verify=work.parent/"verify-patch"
    subprocess.run(["git","clone","-q","--no-local",str(work),str(verify)],check=True)
    subprocess.run(["git","apply",state["patch"]],cwd=verify,check=True)
    assert all((verify/f"{x}.py").read_bytes()==Path(state["integrationDir"],f"{x}.py").read_bytes() for x in "abc")
    # Overlap: both writer running events occur before either writer completes.
    progress=only(result,"progress")
    start={x["nodeId"]:i for i,x in enumerate(progress) if x["status"]=="running"}
    finish={x["nodeId"]:i for i,x in enumerate(progress) if x["status"]=="done"}
    assert max(start[a["id"]],start[b["id"]])<min(finish[a["id"]],finish[b["id"]])
    assert [x["output"]["exitCode"] for x in only(result,"tool_result") if x.get("tool")=="run_command"]==[0,0,0,0]
    assert json.loads(Path(state["manifest"]).read_text())["status"]=="ready"
    assert "fixture-parallel-key" not in json.dumps(result)


def test_actual_git_conflict_retains_both_commits(work,monkeypatch):
    monkeypatch.setenv("FAKE_PARALLEL_MODE","conflict")
    (work/"shared.py").write_text("VALUE = 0\n")
    for n,val in [("a",1),("b",2)]:
        (work/f"test_{n}.py").write_text(f"from shared import VALUE\ndef test_value():\n    assert VALUE == {val}\n")
    commit(work);base=git(work,"rev-parse","HEAD")
    result=execute(work,graph(work,count=2,conflict=True),budget=6)
    state=report(result)
    assert state["status"]=="conflict",result
    assert state["conflicts"]==["shared.py"]
    assert "patch" not in state
    assert all(m.get("commit") for m in state["modules"])
    assert git(Path(state["integrationDir"]),"status","--porcelain")==""
    assert git(work,"rev-parse","HEAD")==base and (work/"shared.py").read_text()=="VALUE = 0\n"
    assert Path(state["modules"][1]["workDir"],"shared.py").read_text()=="VALUE = 2\n"


def test_rejected_wave_retains_artifacts_not_integrated(work,monkeypatch):
    monkeypatch.setenv("FAKE_PARALLEL_MODE","failure")
    base=git(work,"rev-parse","HEAD")
    result=execute(work,graph(work,count=2),budget=6)
    state=report(result)
    assert state["status"]=="failed" and state["integrationCommit"]==base
    assert state["modules"][0]["status"]=="approved" and state["modules"][1]["status"]=="failed"
    assert state["modules"][0]["commit"]!=base
    assert "patch" not in state


def test_out_of_scope_stops_module(work,monkeypatch):
    monkeypatch.setenv("FAKE_PARALLEL_MODE","scope")
    result=execute(work,graph(work,count=2),budget=6)
    state=report(result)
    assert state["status"]=="failed" and state["modules"][1]["status"]=="failed"
    assert "patch" not in state and not (work/"outside.txt").exists()


def test_dirty_source_and_budget_preflight(work):
    g=graph(work)
    r=execute(work,g,budget=8)
    assert report(r)["status"]=="failed" and report(r)["agentAttempts"]==0
    assert not (work.parent/".mag-runs").exists()
    (work/"a.py").write_text("VALUE = 999\n")
    r=execute(work,g,budget=9)
    assert "uncommitted" in report(r)["error"] and report(r)["agentAttempts"]==0
    assert (work/"a.py").read_text()=="VALUE = 999\n"


def test_malformed_graph_rejected_without_clone(work):
    g=graph(work)
    g["links"].pop()
    r=execute(work,g,budget=12)
    assert report(r)["status"]=="failed"
    assert not (work.parent/".mag-runs").exists()


def test_final_integration_failure_no_delivery(work):
    # All modules pass their individually targeted tests, but the independent
    # integration assertion deliberately fails.
    (work/"test_integration.py").write_text("def test_cross_module():\n    assert False\n")
    commit(work)
    r=execute(work,graph(work,count=3),budget=9)
    s=report(r)
    assert s["status"]=="failed" and "Final integration test failed" in s["error"]
    assert all(m["status"]=="integrated" for m in s["modules"])
    assert "patch" not in s


@pytest.mark.asyncio
async def test_stream_close_cancels_workers_preserves_manifest(work):
    import asyncio
    from app.schemas import Graph, DispatchPolicy
    from app.services.parallel_executor import run_parallel_dag_stream
    base=git(work,"rev-parse","HEAD")
    stream=run_parallel_dag_stream(graph=Graph.model_validate(graph(work,count=2)),project_path=None,
        provider="deepseek",model=None,api_key=None,project_dir=str(work),allow_code=True,
        provider_keys={"deepseek":"fixture-parallel-key"},
        dispatch_policy=DispatchPolicy(engines=["deepseek-harness"],maxAgentAttempts=6,parallelWorkers=2))
    manifest=None
    async with asyncio.timeout(15):
        async for frame in stream:
            event,payload=frame.strip().split("\n",1)
            data=json.loads(payload[6:])
            if event=="event: workspace" and data.get("manifest"):manifest=Path(data["manifest"])
            if event=="event: progress" and data.get("status")=="running" and "实施" in data.get("nodeTitle",""):
                break
    await stream.aclose()
    assert manifest and json.loads(manifest.read_text())["status"]=="cancelled"
    assert git(work,"rev-parse","HEAD")==base and git(work,"status","--porcelain")==""
    assert not (manifest.parent/"result.patch").exists()


FAKE_CODEX='''
import json,pathlib,sys,time,os
def send(**v):print(json.dumps(v),flush=True)
args=sys.argv[1:];prompt=sys.stdin.read()
ro=args[args.index("--sandbox")+1]=="read-only"
if ro:
    answer='{"passed":true,"feedback":"verified"}' if "独立验收" in prompt else "analysis"
else:
    time.sleep(0.5)
    assert "Beta · 实施" in prompt
    pathlib.Path("b.py").write_text("VALUE = 2\\n")
    answer="implemented"
send(type="thread.started",thread_id="codex-"+str(os.getpid()))
send(type="item.completed",item={"id":"message","type":"agent_message","text":answer})
send(type="turn.completed",usage={"input_tokens":10,"output_tokens":2})
'''


def test_parallel_spread_actual_two_cli_engines(work,monkeypatch):
    cli=work.parent/"fake_codex.py";cli.write_text(FAKE_CODEX)
    monkeypatch.setenv("MAG_CODEX_CODE_CMD",shlex.join([sys.executable,str(cli)]))
    g=graph(work)
    r=events(TestClient(app).post("/run/dag",json={"graph":g,"projectDir":str(work),"allowCode":True,
        "provider":"deepseek","providerKeys":{"deepseek":"fixture-parallel-key"},
        "dispatchPolicy":{"engines":["deepseek-harness","codex-code"],"maxAgentAttempts":9,"parallelWorkers":2,"parallelDistribution":"spread"}}))
    s=report(r)
    assert s["status"]=="ready",r
    assert [m["writerEngine"] for m in s["modules"]]==["deepseek-harness","codex-code","deepseek-harness"]
    progress=only(r,"progress")
    writers=[x["executionEngine"] for x in progress if x["status"]=="running" and "实施" in x.get("nodeTitle","")]
    assert writers==["deepseek-harness","codex-code","deepseek-harness"] or writers==["codex-code","deepseek-harness","deepseek-harness"]
    assert s["sourceUnchanged"]


def test_global_budget_during_retries_stops_dependency(work,monkeypatch):
    monkeypatch.setenv("FAKE_PARALLEL_MODE","failure")
    g=graph(work,count=3)
    # Initial 3-module cost = 9. Beta's gate retries are allowed, but the
    # global budget cannot exceed 9 even as other workers run concurrently.
    for n in g["nodes"]:
        if n["title"]=="Beta · 审核":n["data"]["maxReviewRetries"]=3
    r=execute(work,g,budget=9)
    s=report(r)
    assert s["status"]=="failed" and s["agentAttempts"]==9
    assert s["modules"][2]["status"]=="pending"
    assert "patch" not in s


def test_tracked_lfs_or_symlink_rejected_before_clone(work):
    (work/".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    commit(work)
    r=execute(work,graph(work,count=2),budget=6)
    assert "LFS" in report(r)["error"]
    assert not (work.parent/".mag-runs").exists()
    (work/".gitattributes").unlink()
    try:(work/"alias.py").symlink_to("a.py")
    except OSError:pytest.skip("Symlinks unavailable")
    commit(work)
    r=execute(work,graph(work,count=2),budget=6)
    assert "symlinks" in report(r)["error"]
    assert not (work.parent/".mag-runs").exists()
