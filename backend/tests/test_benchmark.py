"""Paired evidence unit tests and true isolated benchmark fixture execution."""
import os
import shlex
import sys
from pathlib import Path

import pytest

from app.schemas import BenchmarkTrial,Graph,AgentRate
from app.services.agent_registry import paired_evidence_order
from app.services.benchmark import benchmark
from test_parallel_executor import work, graph, FAKE_CODEX, git

A="deepseek-harness";B="codex-code"


def trials(mode="live-cli"):
    out=[]
    for i in range(3):
        for e in (A,B):
            out.append(BenchmarkTrial(pairId=f"{i:064x}",caseId="f"*64,engine=e,mode=mode,
                        outcome="passed" if e==B else "rejected",durationMs=500 if e==A else 900,
                        inputTokens=100,outputTokens=10))
    return out


def test_paired_quality_and_no_fixture_contamination():
    assert paired_evidence_order([A,B],{A,B},trials(),{})[0]==[B,A]
    assert paired_evidence_order([A,B],{A,B},trials("fixture"),{})[0]==[A,B]
    assert paired_evidence_order([A,B],{A,B},trials()[:-1],{})[0]==[A,B]
    mixed=trials();mixed[-1].caseId="0"*64
    assert paired_evidence_order([A,B],{A,B},mixed,{})[0]==[A,B]
    assert paired_evidence_order([A,B],{A,B},trials()+[trials()[0]],{})[0]==[A,B]


def test_cost_then_duration_only_when_comparable():
    t=trials()
    for x in t:x.outcome="passed"
    assert paired_evidence_order([B,A],{A,B},t,{})[0]==[A,B]
    rates={A:AgentRate(inputPerMillion=10,outputPerMillion=10),B:AgentRate(inputPerMillion=1,outputPerMillion=1)}
    assert paired_evidence_order([A,B],{A,B},t,rates)[0]==[B,A]
    t[0].inputTokens=None
    assert paired_evidence_order([B,A],{A,B},t,rates)[0]==[A,B]


@pytest.mark.asyncio
async def test_real_git_and_cli_fixture_benchmark(work,monkeypatch):
    cli=work.parent/"fake_codex_bench.py"
    cli.write_text(FAKE_CODEX.replace('assert "Beta · 实施" in prompt\n    pathlib.Path("b.py").write_text("VALUE = 2\\n")',
          'for title,file,n in [("Alpha","a",1),("Beta","b",2),("Gamma","c",3)]:\n        if title+" · 实施" in prompt:pathlib.Path(file+".py").write_text(f"VALUE = {n}\\n")'))
    monkeypatch.setenv("MAG_CODEX_CODE_CMD",shlex.join([sys.executable,str(cli)]))
    monkeypatch.setenv("DEEPSEEK_API_KEY","fixture-parallel-key")
    holdout=work.parent/"holdout.py"
    holdout.write_text("import pathlib,sys\np=pathlib.Path(sys.argv[1])\nassert [(p/(x+'.py')).read_text() for x in 'abc']==['VALUE = 1\\n','VALUE = 2\\n','VALUE = 3\\n']\n")
    base=git(work,"rev-parse","HEAD")
    report=await benchmark(work,Graph.model_validate(graph(work)),holdout,[A,B],1,"fixture",9)
    assert report["baseCommit"]==base and report["mode"]=="fixture"
    assert len(report["trials"])==2
    assert all(t["mode"]=="fixture" and t["outcome"]=="passed" for t in report["trials"]),report
    assert len({t["pairId"] for t in report["trials"]})==1
    assert len({t["caseId"] for t in report["trials"]})==1
    assert git(work,"status","--porcelain")=="" and git(work,"rev-parse","HEAD")==base
    assert all(t["inputTokens"] is not None for t in report["trials"]),report
    assert not list((work.parent/".mag-runs").glob("*/result.patch"))
    with pytest.raises(ValueError,match="overrides"):
        await benchmark(work,Graph.model_validate(graph(work)),holdout,[A,B],1,"live-cli",9)
