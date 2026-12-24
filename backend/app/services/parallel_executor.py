"""V0.5 isolated parallel module executor.

Only a strictly shaped, reviewed module graph may enter this mode. Clone the
committed source into a run directory, remove its origin, and make detached Git
worktrees. The application never commits to or merges into the user's source.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from app.schemas import DispatchPolicy, Edge, Graph, Node
from app.services import code_runner
from app.services.agent_planner import DENY
from app.services.agent_registry import REGISTRY
from app.services.dag_executor import AttemptBudget, Workflow, WorkflowError, WorkflowPaused, sse, topological_sort


@dataclass
class Module:
    analysis: Node
    writer: Node
    test: Node
    review: Node
    deps: set[str] = field(default_factory=set)

    @property
    def id(self) -> str:
        return self.writer.id

    @property
    def nodes(self) -> list[Node]:
        return [self.analysis, self.writer, self.test, self.review]


def extract_modules(graph: Graph) -> tuple[Node, list[Module], Node]:
    nodes = [n for n in graph.nodes if not n.metadata.get("traceNode")]
    by_id = {n.id:n for n in nodes}
    if len(by_id)!=len(nodes) or any(n.parentId or n.memoryRef for n in nodes):
        raise ValueError("Parallel mode requires a flat, self-contained module graph without memory writes.")
    ids=set(by_id)
    trace_ids={n.id for n in graph.nodes if n.metadata.get("traceNode")}
    links=[l for l in graph.links if l.source not in trace_ids and l.target not in trace_ids]
    if any(l.source not in ids or l.target not in ids for l in links):
        raise ValueError("Graph contains missing edge endpoints.")
    pairs={(l.source,l.target) for l in links}
    if len(pairs)!=len(links):
        raise ValueError("Duplicate module edges.")
    topological_sort(nodes,links)
    incoming={i:{a for a,b in pairs if b==i} for i in ids}
    outgoing={i:{b for a,b in pairs if a==i} for i in ids}
    roots=[n for n in nodes if n.type=="asset" and not incoming[n.id]]
    if len(roots)!=1:
        raise ValueError("Parallel graph must contain exactly one requirement asset.")
    root=roots[0]
    review_nodes=[n for n in nodes if n.type in {"task","prompt"} and n.data.get("reviewTargetNodeId")]
    if not 1<=len(review_nodes)<=8:
        raise ValueError("Parallel graph requires 1–8 independent reviewed modules.")
    modules=[];used={root.id}
    for review in review_nodes:
        writer=by_id.get(str(review.data["reviewTargetNodeId"]))
        if not writer or writer.type!="code" or not writer.fileScope.allow:
            raise ValueError("Every module must have an Execution node with explicit file scope.")
        if len(incoming[writer.id])!=1 or len(incoming[review.id])!=1:
            raise ValueError("Module must be Analysis → Execution → Test → Review.")
        analysis=by_id[next(iter(incoming[writer.id]))]
        test=by_id[next(iter(incoming[review.id]))]
        if analysis.type!="analysis" or test.type!="test" or incoming[test.id]!={writer.id}:
            raise ValueError("Module must be Analysis → Execution → Test → Review.")
        if outgoing[analysis.id]!={writer.id} or outgoing[writer.id]!={test.id} or outgoing[test.id]!={review.id}:
            raise ValueError("Unreviewed module artifacts cannot have downstream consumers.")
        module=Module(analysis,writer,test,review)
        if used.intersection(n.id for n in module.nodes):
            raise ValueError("Module nodes must not be shared.")
        used.update(n.id for n in module.nodes)
        retries=review.data.get("maxReviewRetries",1)
        if type(retries) is not int or not 0<=retries<=3:
            raise ValueError("Invalid module retry limit.")
        modules.append(module)
    remainder=[n for n in nodes if n.id not in used]
    if len(remainder)!=1 or remainder[0].type!="test":
        raise ValueError("Parallel mode requires a single final integration Test.")
    final=remainder[0]
    reviews={m.review.id:m.id for m in modules}
    if incoming[final.id]!=set(reviews) or outgoing[final.id]:
        raise ValueError("All module reviews must feed the final integration Test.")
    analysis_ids={m.analysis.id for m in modules}
    if outgoing[root.id]!=analysis_ids:
        raise ValueError("Requirement asset must connect to each module Analysis.")
    for m in modules:
        parents=incoming[m.analysis.id]
        if root.id not in parents or parents-{root.id}-set(reviews):
            raise ValueError("Module dependencies must originate at upstream reviews.")
        m.deps={reviews[r] for r in parents if r!=root.id}
        if m.id in m.deps or outgoing[m.review.id]-analysis_ids-{final.id}:
            raise ValueError("Invalid module review dependency.")
    for n in [m.test for m in modules]+[final]:
        code_runner._parse_allowed_command(str(n.data.get("testCommand") or ""))
    return root,modules,final


def git_env() -> dict[str,str]:
    # Avoid ambient Git destination/index overrides and hooks, credential
    # prompts, LFS downloads and optional index writes in the source repo.
    env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0",GIT_LFS_SKIP_SMUDGE="1")
    return env


class GitFailure(RuntimeError):
    def __init__(self,args,stderr):
        super().__init__(f"Git {args[0]} failed: {stderr.decode('utf-8','replace')[-1500:]}")
        self.stderr=stderr


async def git(path: Path, *args: str, check: bool=True, timeout: int=120) -> tuple[int,bytes,bytes]:
    flags={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {"start_new_session":True}
    proc=await asyncio.create_subprocess_exec("git","-c","core.hooksPath="+os.devnull,
        "-c","user.name=MindAgentGraph","-c","user.email=mag@local.invalid",
        "-c","commit.gpgsign=false","--no-optional-locks","--literal-pathspecs",*args,
        cwd=str(path),env=git_env(),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,**flags)
    try:
        out,err=await asyncio.wait_for(proc.communicate(),timeout)
    except (asyncio.CancelledError,TimeoutError):
        if proc.returncode is None:
            await code_runner._kill_process_tree(proc,"mag-git")
        await proc.communicate()
        raise
    if check and proc.returncode:
        raise GitFailure(args,err)
    return proc.returncode or 0,out,err


async def git_text(path: Path,*args: str) -> str:
    return (await git(path,*args))[1].decode("utf-8","replace").strip()


async def head(path: Path) -> str:
    return await git_text(path,"rev-parse","HEAD")


async def status(path: Path) -> bytes:
    return (await git(path,"status","--porcelain=v1","-z","--untracked-files=all"))[1]


def paths_from(raw: bytes) -> list[str]:
    return [x.decode("utf-8","strict").replace("\\","/") for x in raw.split(b"\0") if x]


async def changed_paths(path: Path) -> list[str]:
    tracked=(await git(path,"diff","--name-only","--no-renames","-z","HEAD","--"))[1]
    untracked=(await git(path,"ls-files","--others","--exclude-standard","-z"))[1]
    return sorted(set(paths_from(tracked)+paths_from(untracked)))


async def source_preflight(src: Path, tests: list[Node]) -> tuple[str,bytes]:
    if not src.is_dir() or Path(await git_text(src,"rev-parse","--show-toplevel")).resolve()!=src:
        raise ValueError("Choose a Git repository root (committed clean source).")
    baseline=await status(src)
    if baseline:
        raise ValueError("Source has uncommitted/untracked changes. Commit or use a separate clean repository first.")
    base=await head(src)
    indexed=(await git(src,"ls-files","--stage","-z"))[1]
    if any(line.startswith((b"160000 ",b"120000 ")) for line in indexed.split(b"\0")):
        raise ValueError("Submodules and tracked symlinks are unsupported in isolated parallel mode.")
    # LFS payloads are deliberately not downloaded/copy-smudged.
    for line in paths_from((await git(src,"ls-files","-z"))[1]):
        if Path(line).name==".gitattributes":
            content=(await git(src,"show","HEAD:"+line))[1]
            if b"filter=lfs" in content:
                raise ValueError("Git LFS checkout is unsupported; use a clean source-only repository.")
    for n in tests:
        _,tokens=code_runner._parse_allowed_command(str(n.data.get("testCommand") or ""))
        if code_runner._targeted_pytest(tokens):
            target=(src/tokens[-1]).resolve()
            if not target.is_relative_to(src) or not target.is_file():
                raise ValueError("Targeted test file must exist inside committed source.")
    return base,baseline


def validate_scope(module: Module, files: list[str], test_files: list[str], work: Path) -> None:
    allow=module.writer.fileScope.allow
    deny=module.writer.fileScope.deny+DENY+test_files+[".git",".git/**"]
    for name in files:
        file=work/name
        if (not name or any(p in {".","..",".git"} for p in name.split("/")) or
            not file.resolve().is_relative_to(work) or file.is_symlink() or
            any(part.is_symlink() for part in file.parents if part!=work and part.is_relative_to(work)) or
            not code_runner._matches_scope(name,allow) or code_runner._matches_scope(name,deny)):
            raise ValueError(f"Module changed file outside approved scope: {name}")


async def run_parallel_dag_stream(*,graph: Graph,project_path: str|None,provider: str|None,
        model: str|None,api_key: str|None,allow_code: bool=False,root_node_id: str|None=None,
        project_dir: str|None=None,provider_keys: dict[str,str]|None=None,
        max_concurrency: int=2,dispatch_policy: DispatchPolicy|None=None,
        expected_base: str|None=None, require_human_review: bool=False) -> AsyncIterator[str]:
    queue: asyncio.Queue[tuple[str,dict]|None]=asyncio.Queue()
    secrets=[k for k in [api_key,*(provider_keys or {}).values(),os.environ.get("DEEPSEEK_API_KEY"),os.environ.get("OPENAI_API_KEY"),os.environ.get("ANTHROPIC_API_KEY")] if k]
    def scrub(v):
        if isinstance(v,str):
            for key in secrets:v=v.replace(key,"[redacted]")
        elif isinstance(v,dict):return {k:scrub(x) for k,x in v.items()}
        elif isinstance(v,list):return [scrub(x) for x in v]
        return v
    def emit(name,payload):queue.put_nowait((name,scrub(payload)))
    budget=AttemptBudget()
    outputs={}
    report:dict[str,Any]={"status":"preflight","modules":[],"agentAttempts":0}
    manifest:Path|None=None
    def publish():
        report["agentAttempts"]=budget.used
        safe=scrub(report)
        if manifest:
            temp=manifest.with_suffix(".tmp")
            temp.write_text(json.dumps(safe,ensure_ascii=False,indent=2),encoding="utf-8")
            temp.replace(manifest)
        emit("workspace",safe)
    def wf(path:Path):
        # No .mag project memory writes and no reuse of foreign project paths.
        return Workflow(project_path=None,project_dir=str(path),provider=provider,model=model,
                        api_key=api_key,provider_keys=provider_keys,allow_code=True,
                        max_concurrency=1,emit=emit,dispatch_policy=dispatch_policy,shared_budget=budget)
    async def run():
        nonlocal manifest
        try:
            if not allow_code or not dispatch_policy or not dispatch_policy.parallelWorkers or root_node_id:
                raise ValueError("Parallel mode requires explicitly authorized full DAG execution.")
            if not project_dir:
                raise ValueError("Select Project Dir.")
            root,modules,final=extract_modules(graph)
            if 3*len(modules)>dispatch_policy.maxAgentAttempts:
                raise ValueError("Agent attempt budget too small for all modules.")
            src=Path(project_dir).resolve()
            base,baseline=await source_preflight(src,[m.test for m in modules]+[final])
            if expected_base and base!=expected_base:
                raise ValueError("Source baseline changed since queue authorization; reauthorize a new run.")
            # Verify every selected execution role before cloning/launching.
            probe=wf(src)
            for m in modules:
                for n in [m.analysis,m.writer,m.review]:probe.route(n)
            eligible_writers=[e for e in probe.code_order if e in probe.readiness and "code" in REGISTRY[e].roles]
            run_parent=src.parent/".mag-runs"
            run_parent.mkdir(exist_ok=True)
            if run_parent.is_symlink() or run_parent.resolve().is_relative_to(src):
                raise ValueError("Run output directory cannot point into source.")
            run_dir=(run_parent/("mag-"+uuid.uuid4().hex)).resolve()
            run_dir.mkdir(mode=0o700)
            integration=run_dir/"integration"
            manifest=run_dir/"manifest.json"
            report.update(runId=run_dir.name,runDir=str(run_dir),integrationDir=str(integration),
                          manifest=str(manifest),baseCommit=base,status="preparing",
                          modules=[{"id":m.id,"title":m.writer.title,"status":"pending",
                                    "dependsOn":sorted(m.deps)} for m in modules])
            records={r["id"]:r for r in report["modules"]}
            publish()
            await git(run_dir,"clone","--no-local","--no-checkout","--no-tags","--",str(src),str(integration),timeout=300)
            await git(integration,"remote","remove","origin")
            await git(integration,"checkout","--detach",base)
            if await head(integration)!=base or await status(integration):
                raise ValueError("Clone baseline mismatch.")
            report.update(status="running",integrationCommit=base);publish()
            # Asset is a static node, visible in the original canvas once.
            root_result=await wf(integration).node(root,{})
            outputs[root.id]=root_result.output
            test_files=[]
            for n in [m.test for m in modules]+[final]:
                _,tokens=code_runner._parse_allowed_command(str(n.data["testCommand"]))
                if code_runner._targeted_pytest(tokens):test_files.append(tokens[-1])
            done:set[str]=set()
            reviews={}
            by_id={m.id:m for m in modules}
            while len(done)<len(modules):
                ready=[m for m in modules if m.id not in done and m.deps<=done][:dispatch_policy.parallelWorkers]
                if not ready:
                    raise ValueError("No runnable module.")
                wave_base=await head(integration)
                wave_paths={}
                for i,m in enumerate(ready):
                    work=run_dir/("module-"+str(len(wave_paths)+len(done)+1)+"-"+uuid.uuid4().hex[:8])
                    await git(integration,"worktree","add","--detach",str(work),wave_base)
                    wave_paths[m.id]=work
                    index=i%len(eligible_writers) if dispatch_policy.parallelDistribution=="spread" else 0
                    assigned=eligible_writers[index]
                    records[m.id].update(status="running",workDir=str(work),baseCommit=wave_base,assignedEngine=assigned)
                publish()
                async def run_module(m:Module):
                    work=wave_paths[m.id]
                    runner=wf(work)
                    assigned=records[m.id]["assignedEngine"]
                    if assigned in runner.code_order:
                        runner.code_order=[assigned]+[e for e in runner.code_order if e!=assigned]
                    runner.rank_reason=" · ".join(x for x in [runner.rank_reason,
                        f"Parallel {dispatch_policy.parallelDistribution}: initial writer {assigned}"] if x)
                    try:
                        # Runtime copy, original graph remains intact.
                        local=[n.model_copy(deep=True) for n in m.nodes]
                        local[1].fileScope.deny=list(dict.fromkeys(local[1].fileScope.deny+DENY+test_files))
                        edges=[Edge(id=f"edge-{a.id}-{b.id}",source=a.id,target=b.id) for a,b in zip(local,local[1:])]
                        inputs={"Requirement":root_result.output}
                        for dep in sorted(m.deps):
                            inputs[f"Approved dependency {by_id[dep].writer.title}"]=reviews[dep]
                        result,_=await runner.graph(local,edges,external_inputs=inputs)
                        if await head(work)!=wave_base:
                            raise ValueError("Unexpected module HEAD change.")
                        files=await changed_paths(work)
                        validate_scope(m,files,test_files,work)
                        # Commit the actual approved files, not a model assertion.
                        if files:
                            await git(work,"add","--",*files)
                            staged=paths_from((await git(work,"diff","--cached","--name-only","--no-renames","-z"))[1])
                            validate_scope(m,staged,test_files,work)
                            if set(staged)!=set(files):
                                raise ValueError("Module staging mismatch.")
                            modes=(await git(work,"ls-files","--stage","-z","--",*files))[1]
                            if any(line.startswith((b"160000 ",b"120000 ")) for line in modes.split(b"\0")):
                                raise ValueError("New/changed Git links and symlinks cannot be integrated.")
                            await git(work,"commit","--no-gpg-sign","-m","MAG approved module")
                        commit=await head(work)
                        if await status(work):
                            raise ValueError("Module worktree is not clean after commit.")
                        records[m.id].update(status="approved",commit=commit,files=files,writerEngine=result[m.writer.id].engine)
                        reviews[m.id]=result[m.review.id].output
                    except WorkflowPaused as exc:
                        records[m.id].update(status="paused",error="Module requested confirmation.")
                        return exc
                    except asyncio.CancelledError:
                        records[m.id].update(status="cancelled");raise
                    except Exception as exc:
                        records[m.id].update(status="failed",error="Module failed; inspect retained worktree." if require_human_review else scrub(str(exc)))
                        return exc
                    finally:
                        outputs.update(runner.output);publish()
                    return None
                tasks=[asyncio.create_task(run_module(m)) for m in ready]
                try:
                    outcomes=await asyncio.gather(*tasks)
                finally:
                    for t in tasks:
                        if not t.done():t.cancel()
                    await asyncio.gather(*tasks,return_exceptions=True)
                # Keep all completed artifacts on failure; do not cherry-pick
                # any member of a rejected wave.
                if any(outcomes):
                    first=next(x for x in outcomes if x)
                    if isinstance(first,WorkflowPaused):raise first
                    if isinstance(first,WorkflowError):raise first
                    raise ValueError(str(first))
                if await head(integration)!=wave_base or await status(integration):
                    raise ValueError("Integration checkout changed unexpectedly.")
                for m in ready:
                    record=records[m.id]
                    commit=record["commit"]
                    if commit!=wave_base:
                        rc,_,err=await git(integration,"cherry-pick","--no-gpg-sign",commit,check=False)
                        if rc:
                            conflicts=paths_from((await git(integration,"diff","--name-only","--diff-filter=U","-z",check=False))[1])
                            abort_rc,_,_=await git(integration,"cherry-pick","--abort",check=False)
                            report["integrationClean"]=abort_rc==0 and not bool(await status(integration))
                            report["integrationCommit"]=await head(integration)
                            if conflicts:
                                record.update(status="conflict",conflicts=conflicts)
                                report.update(status="conflict",conflicts=conflicts)
                                publish()
                                raise WorkflowError(m.review.id,"Integration conflict. Approved module commits retained.")
                            raise GitFailure(("cherry-pick",),err)
                    record.update(status="integrated",integratedCommit=await head(integration))
                    done.add(m.id)
                    report["integrationCommit"]=await head(integration);publish()
            report.update(status="validating");publish()
            final_head=await head(integration)
            final_runner=wf(integration)
            result=await final_runner.node(final,{"Approved modules":"\n".join(reviews.values())})
            outputs.update(final_runner.output)
            if result.test_failed:
                raise WorkflowError(final.id,"Final integration test failed; no delivery patch.")
            if await head(integration)!=final_head or await status(integration):
                raise WorkflowError(final.id,"Integration modified by the final test; no delivery patch.")
            # Export only the tested change set. Original repo still untouched.
            patch=(await git(integration,"diff","--binary",base,final_head,"--"))[1]
            if len(patch)>100_000_000:
                raise ValueError("Result patch exceeds 100 MB; inspect retained checkout.")
            patch_path=run_dir/"result.patch"
            unchanged=await head(src)==base and await status(src)==baseline
            report.update(status="awaiting_review" if require_human_review else "ready",
                          integrationCommit=final_head,patchSha256=hashlib.sha256(patch).hexdigest(),
                          sourceUnchanged=unchanged,finalTestPassed=True)
            if not require_human_review:
                patch_path.write_bytes(patch)
                report["patch"]=str(patch_path)
            publish()
            emit("done",{"results":outputs,"agentAttempts":budget.used,"workspace":report})
        except WorkflowPaused as exc:
            report.update(status="paused",error="Confirmation required; isolated artifacts retained.")
            publish();emit("done",{"results":outputs,"pausedAt":exc.node_id,"agentAttempts":budget.used,"workspace":report})
        except asyncio.CancelledError:
            report.update(status="cancelled",error="Run cancelled; isolated artifacts retained.")
            publish()
            raise
        except Exception as exc:
            if report.get("status")!="conflict":report["status"]="failed"
            report["error"]="Run failed; inspect retained worktree and conflict metadata." if require_human_review else scrub(str(exc))
            if manifest:
                try:report["sourceUnchanged"]=await head(src)==base and await status(src)==baseline
                except Exception:pass
            publish()
            node_id=exc.node_id if isinstance(exc,WorkflowError) else None
            if node_id:emit("progress",{"nodeId":node_id,"status":"error","message":str(exc)})
            emit("error",{"message":str(exc),"nodeId":node_id})
            emit("done",{"results":outputs,"failedAt":node_id or "workflow","agentAttempts":budget.used,"workspace":report})
        finally:
            queue.put_nowait(None)
    task=asyncio.create_task(run())
    try:
        while True:
            item=await queue.get()
            if item is None:break
            yield sse(*item)
    finally:
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
