"""Operator-run, same-input isolated benchmark. No credentials are persisted.

Example (from backend):
  python -m app.services.benchmark --project /path/to/clean-fixture \
    --graph /path/to/approved-flat-plan.json --holdout /path/to/holdout.py \
    --engine deepseek-harness --engine codex-code --rounds 3 \
    --report /path/to/benchmark.json --execute-live
The holdout is trusted operator Python, not Agent-supplied code. It receives
the private integration path as its single argument; no credentials are
forwarded. An absent/failed infrastructure run is inconclusive.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from app.schemas import BenchmarkTrial, DispatchPolicy, Graph
from app.services import code_runner
from app.services.parallel_executor import extract_modules, source_preflight, run_parallel_dag_stream


def case_fingerprint(graph: Graph, base: str, holdout: Path) -> str:
    data = graph.model_dump(mode="json", by_alias=True)
    for n in data["nodes"]:
        n.pop("runHistory", None)
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()+base.encode()+holdout.read_bytes()).hexdigest()


async def holdout_exit(script: Path, work: Path) -> int | None:
    env={k:v for k,v in os.environ.items() if not any(sub in k.upper() for sub in ("KEY","TOKEN","SECRET","PASSWORD","AUTH","CREDENTIAL"))}
    env["PYTHONDONTWRITEBYTECODE"]="1"
    flags={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {"start_new_session":True}
    proc=await asyncio.create_subprocess_exec(sys.executable,str(script),str(work),cwd=work,env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,**flags)
    try:
        await asyncio.wait_for(proc.wait(),120)
        return proc.returncode
    except (TimeoutError,asyncio.CancelledError) as exc:
        if proc.returncode is None:await code_runner._kill_process_tree(proc,"mag-benchmark-holdout")
        await proc.wait()
        if isinstance(exc,asyncio.CancelledError):raise
        return None


async def run_trial(*, graph: Graph, src: Path, base: str, holdout: Path, case_id: str,
                    pair_id: str, engine: str, mode: str, budget: int) -> BenchmarkTrial:
    begin=time.monotonic()
    metrics=[]
    validation=[]
    workspace={}
    final_id=extract_modules(graph)[2].id
    final_failure=False
    async for frame in run_parallel_dag_stream(graph=graph,project_path=None,provider=None,model=None,api_key=None,
            project_dir=str(src),allow_code=True,expected_base=base,require_human_review=True,
            dispatch_policy=DispatchPolicy(engines=[engine],parallelWorkers=2,parallelDistribution="ranked",
                                           maxAgentAttempts=budget)):
        event,payload=frame.strip().split("\n",1)
        if event=="event: workspace":
            workspace=json.loads(payload[6:])
        elif event=="event: metrics":
            metrics.append(json.loads(payload[6:]))
        elif event=="event: validation":
            validation.append(json.loads(payload[6:]))
        elif event=="event: tool_result":
            data=json.loads(payload[6:])
            if data.get("nodeId")==final_id and data.get("tool")=="run_command":
                code=data.get("output",{}).get("exitCode")
                if type(code) is int and code!=0:final_failure=True
    result="inconclusive"
    if (workspace.get("status")=="awaiting_review" and workspace.get("finalTestPassed") and
        workspace.get("sourceUnchanged")):
        integration=Path(workspace["integrationDir"])
        from app.services.parallel_executor import head,status
        before=await head(integration)
        rc=await holdout_exit(holdout,integration)
        if await head(integration)==before and not await status(integration):
            if rc==0:result="passed"
            elif rc is not None:result="rejected"
    elif final_failure or (workspace.get("status")=="failed" and validation and validation[-1].get("outcome")=="rejected"):
        result="rejected"
    measured=[m for m in metrics if m.get("executionEngine")]
    complete=(len(measured)==workspace.get("agentAttempts") and bool(measured) and
              all(m.get("usageEvents",0)>0 and type(m.get("inputTokens")) is int and type(m.get("outputTokens")) is int for m in measured))
    return BenchmarkTrial(pairId=pair_id,caseId=case_id,engine=engine,mode=mode,outcome=result,
        durationMs=int((time.monotonic()-begin)*1000),
        inputTokens=sum(m["inputTokens"] for m in measured) if complete else None,
        outputTokens=sum(m["outputTokens"] for m in measured) if complete else None)


async def benchmark(src: Path, graph: Graph, holdout: Path, engines: list[str],
                    rounds: int, mode: str, budget: int) -> dict:
    _,modules,final=extract_modules(graph)
    if budget < 3*len(modules):
        raise ValueError("Insufficient attempt budget.")
    src=src.resolve()
    holdout=holdout.resolve()
    if holdout.is_relative_to(src) or not holdout.is_file():
        raise ValueError("Place trusted independent holdout outside the source repository.")
    base,_=await source_preflight(src,[m.test for m in modules]+[final])
    case_id=case_fingerprint(graph,base,holdout)
    if len(set(engines))!=len(engines) or len(engines)!=2 or any(e not in ("deepseek-harness","codex-code") for e in engines):
        raise ValueError("Select both supported independent analysis/write/review CLI engines.")
    if mode=="live-cli":
        if any(os.environ.get(k) for k in ("MAG_DSH_CODE_CMD","MAG_CODEX_CODE_CMD")):
            raise ValueError("Live mode rejects CLI command overrides; fixture mode only.")
        if not shutil.which("dsh") or not shutil.which("codex"):
            raise ValueError("Install both official CLI programs on PATH before live runs.")
    elif not all(os.environ.get(k) for k in ("MAG_DSH_CODE_CMD","MAG_CODEX_CODE_CMD")):
        raise ValueError("Fixture mode requires both explicit test launcher overrides.")
    trials=[]
    for r in range(rounds):
        pair_id=hashlib.sha256((case_id+uuid.uuid4().hex).encode()).hexdigest()
        # Alternate starting engine to reduce ordering bias.
        for engine in (engines if r%2==0 else list(reversed(engines))):
            if case_fingerprint(graph,base,holdout)!=case_id:
                raise ValueError("Benchmark input changed; discard partial comparison.")
            trials.append((await run_trial(graph=graph.model_copy(deep=True),src=src,base=base,holdout=holdout,case_id=case_id,
                                          pair_id=pair_id,engine=engine,mode=mode,budget=budget)).model_dump())
    if case_fingerprint(graph,base,holdout)!=case_id:
        raise ValueError("Benchmark input changed; discard partial comparison.")
    return {"schema":"mag-benchmark-v1","mode":mode,"baseCommit":base,"caseId":case_id,
            "rounds":rounds,"trials":trials,"note":"CLI mode is operator-declared; not independent model or billing attestation."}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",required=True,type=Path);p.add_argument("--graph",required=True,type=Path)
    p.add_argument("--holdout",required=True,type=Path);p.add_argument("--report",required=True,type=Path)
    p.add_argument("--engine",action="append",required=True,choices=["deepseek-harness","codex-code"])
    p.add_argument("--rounds",type=int,default=3);p.add_argument("--budget",type=int,default=12)
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--execute-live",action="store_true",help="Authorize actual local CLI calls and potential charges")
    mode.add_argument("--fixture",action="store_true",help="Fixture-only evidence; never used for paired routing")
    a=p.parse_args()
    if not 1<=a.rounds<=20 or not 1<=a.budget<=100:
        p.error("rounds 1–20, budget 1–100")
    if a.report.resolve().is_relative_to(a.project.resolve()) or a.report.exists():
        p.error("Choose a new report outside the source repo.")
    result=asyncio.run(benchmark(a.project,Graph.model_validate_json(a.graph.read_text()),a.holdout,a.engine,
                                 a.rounds,"live-cli" if a.execute_live else "fixture",a.budget))
    with a.report.open("x",encoding="utf-8") as f:json.dump(result,f,indent=2)
    print("Report:",a.report,"—",len(result["trials"]),"trials; mode:",result["mode"])


if __name__=="__main__":
    main()
