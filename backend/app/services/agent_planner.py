"""Read-only planning Agent -> validated, executable-when-approved multi-module DAG.

The model may choose only module IDs/dependencies, approved file-scope indices
and approved command indices. It cannot choose providers, arbitrary commands,
permissions, node types, executable code, loops or run the result.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from contextlib import aclosing
from pydantic import BaseModel, ConfigDict, Field
from app.schemas import AgentPlanRequest, Edge, FileScope, Graph, Node, Position
from app.services import code_runner
from app.services.agent_registry import REGISTRY, available
from app.services.operator_runner import run_code_operator, split_code_marker
from app.services.planner import DEFAULT_MODELS

DENY = ["test_*.py", "**/test_*.py", "*_test.py", "**/*_test.py", "tests/**",
        "**/tests/**", "**/*.test.*", "**/*.spec.*", "pytest.ini", "conftest.py",
        "**/conftest.py", ".git/**", ".env", ".env.*"]


class ModulePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    title: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=1, max_length=2000)
    acceptance: str = Field(min_length=1, max_length=1000)
    dependsOn: list[str] = Field(default_factory=list, max_length=8)
    fileIds: list[int] = Field(min_length=1, max_length=40)
    testId: int = Field(ge=0, le=9, strict=True)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=2000)
    modules: list[ModulePlan] = Field(min_length=1, max_length=8)


def validated_inputs(req: AgentPlanRequest) -> tuple[list[str], list[str]]:
    if not req.goal.strip():
        raise ValueError("Planning goal cannot be blank.")
    if not os.path.isdir(req.projectDir):
        raise ValueError("Project Dir is not a directory.")
    files = []
    for raw in req.allowedFiles:
        value = raw.strip().replace("\\", "/")
        if (not value or len(value) > 300 or value.startswith(("/", "~")) or ":" in value
                or any(p in {"", ".", "..", ".git", ".codex", ".aws"} for p in value.split("/"))
                or any(ord(c) < 32 for c in value)):
            raise ValueError("Allowed files must be relative file/glob paths within the project.")
        if value in files:
            raise ValueError("Duplicate allowed file scope.")
        files.append(value)
    tests = []
    for cmd in req.testCommands:
        _, tokens = code_runner._parse_allowed_command(cmd)
        normalized = " ".join(tokens)
        if normalized in tests:
            raise ValueError("Duplicate approved test command.")
        if code_runner._targeted_pytest(tokens):
            root = os.path.realpath(req.projectDir)
            path = os.path.realpath(os.path.join(root, tokens[-1]))
            if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
                raise ValueError("Targeted pytest file must exist inside the selected project.")
        tests.append(normalized)
    if req.finalTestId >= len(tests):
        raise ValueError("Final test index is not in the approved test list.")
    return files, tests


def parse_plan(text: str, req: AgentPlanRequest) -> tuple[Plan, dict[str, int]]:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fenced:
        text = fenced.group(1)
    if len(text) > 48_000:
        raise ValueError("Planner output too large.")
    # Reject bool, decimal or string scope indices rather than letting Pydantic
    # coerce them into a broader file list.
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict) or not isinstance(raw.get("modules"), list):
            raise ValueError("Planner must return a JSON object with modules.")
        if any(not isinstance(m, dict) or not isinstance(m.get("fileIds"), list)
               or any(type(x) is not int for x in m["fileIds"]) for m in raw["modules"]):
            raise ValueError("fileIds must contain integer indices only.")
        plan = Plan.model_validate(raw)
    except Exception:
        raise ValueError("Invalid planner JSON. Expected strictly typed summary/modules; no extra fields or scope changes.") from None
    if len(plan.modules) > req.maxModules:
        raise ValueError("Planner exceeded approved number of modules.")
    by_id = {m.id: m for m in plan.modules}
    if len(by_id) != len(plan.modules):
        raise ValueError("Duplicate module ID.")
    for m in plan.modules:
        if (m.id in m.dependsOn or len(set(m.dependsOn)) != len(m.dependsOn)
                or any(d not in by_id for d in m.dependsOn)):
            raise ValueError("Invalid module dependency.")
        if len(set(m.fileIds)) != len(m.fileIds) or any(i < 0 or i >= len(req.allowedFiles) for i in m.fileIds):
            raise ValueError("Plan tried to expand the approved file scope.")
        if m.testId >= len(req.testCommands):
            raise ValueError("Plan tried to select an unapproved command.")
    levels: dict[str, int] = {}
    while len(levels) < len(by_id):
        ready = [m for m in plan.modules if m.id not in levels and all(d in levels for d in m.dependsOn)]
        if not ready:
            raise ValueError("Plan contains a dependency cycle.")
        for m in ready:
            levels[m.id] = max((levels[d] + 1 for d in m.dependsOn), default=0)
    return plan, levels


def compile_graph(plan: Plan, levels: dict[str, int], req: AgentPlanRequest,
                  files: list[str], tests: list[str]) -> Graph:
    nodes: list[Node] = []
    links: list[Edge] = []
    # The planner cannot choose node IDs or executable fields.
    def add(kind, title, purpose, x, y, data=None, allow=None):
        node_id = uuid.uuid4().hex
        nodes.append(Node(id=node_id, type=kind, title=title, purpose=purpose,
                          position=Position(x=x, y=y),
                          fileScope=FileScope(allow=allow or [], deny=DENY + [
                              t.split()[-1] for t in tests if t.split()[-1].endswith(".py")
                          ] if kind == "code" else []),
                          data={"purpose":purpose, **(data or {})}))
        return node_id
    def connect(a, b):
        links.append(Edge(id=uuid.uuid4().hex, source=a, target=b))
    goal = add("asset", "任务目标", req.goal, 0, 0, {"output":req.goal})
    groups = {}
    for row, m in enumerate(plan.modules):
        y = row * 360
        x = 340 + levels[m.id] * 1320
        purpose = f"{req.goal}\n\n模块：{m.title}\n{m.objective}\n验收：{m.acceptance}"
        analysis = add("analysis", f"{m.title} · 分析", purpose+"\n只读定位实现与验证方法；不要修改文件。", x,y,{"executionEngine":req.plannerEngine})
        writer = add("code", f"{m.title} · 实施", purpose+"\n仅修改已批准的文件，不修改测试，不提交 Git。", x+320,y,
                     {"executionEngine":req.plannerEngine}, [files[i] for i in m.fileIds])
        test = add("test", f"{m.title} · 测试", "运行用户批准的实际测试命令；失败不得交付。", x+640,y,
                   {"testCommand":tests[m.testId],"timeoutSeconds":120})
        # In ordinary manual mode use a mature reviewer; smart run will choose
        # a fresh authorized reviewer. Native-tools planner isn't a reviewer.
        reviewer = req.plannerEngine if req.plannerEngine in ("codex-code","deepseek-harness") else "deepseek-harness"
        review = add("task", f"{m.title} · 审核", purpose+"\n核实实际 diff、测试和范围，返回严格 JSON。", x+960,y,
                     {"reviewEngine":reviewer,"provider":REGISTRY[reviewer].provider,
                      "reviewTargetNodeId":writer,"maxReviewRetries":req.maxReviewRetries})
        connect(goal,analysis);connect(analysis,writer);connect(writer,test);connect(test,review)
        groups[m.id] = (analysis, review)
    for m in plan.modules:
        for dep in m.dependsOn:
            connect(groups[dep][1],groups[m.id][0])
    final = add("test", "全局集成验收", "所有模块通过独立审核后，执行用户批准的最终测试。", 340+(max(levels.values())+1)*1320,0,
                {"testCommand":tests[req.finalTestId],"timeoutSeconds":120})
    for _,review in groups.values():
        connect(review,final)
    return Graph(nodes=nodes,links=links,metadata={"generatedBy":"agent-plan-v0.4","moduleCount":len(groups)})


async def create_agent_plan(req: AgentPlanRequest, api_key: str | None = None) -> dict:
    files, tests = validated_inputs(req)
    cap = REGISTRY[req.plannerEngine]
    if not {"analysis", "review"} <= set(cap.roles) or not available(cap, has_deepseek_key=bool(api_key and cap.provider=="deepseek")):
        raise ValueError("Selected mature planning engine (Codex/Harness) is not available or not read-only capable.")
    prompt = (
        "You are the read-only workflow planner. Inspect the project only to understand the goal. "
        "Do not modify files, run tests, install dependencies, or execute the plan. "
        "Decompose into small independently verifiable modules. A module may depend only on an earlier or another acyclic module. "
        "Pick only listed 0-based file and test indices. Each selected test should be runnable before dependent modules; "
        "combine modules if the test cannot pass independently. Use one module if genuinely inseparable. "
        "Output ONLY a strict JSON object with keys summary and modules. Each module has id (lowercase ASCII slug), title, "
        "objective, acceptance, dependsOn (array of module ids), fileIds (nonempty integer array), testId (integer). "
        "Do not output commands, node configuration, provider settings or credentials.\n"
        + json.dumps({"goal":req.goal,"maxModules":req.maxModules,"approvedFileScopes":files,
                      "approvedTests":tests,"finalTestId":req.finalTestId},ensure_ascii=False))
    last = ""
    usage = {"events":0, "inputTokens":0, "outputTokens":0}
    start = time.monotonic()
    stream = run_code_operator(execution_engine=cap.id, read_only=True, provider=cap.provider,
                               api_key=api_key if cap.provider=="deepseek" else None,
                               model=DEFAULT_MODELS.get(cap.provider) if cap.id=="native-tools" else None,
                               node_title="Workflow planner", node_type="analysis", node_purpose=req.goal,
                               project_dir=req.projectDir, file_scope_allow=[], file_scope_deny=[],
                               user_prompt=prompt, context_mode="isolated", run_id="plan-"+uuid.uuid4().hex)
    async with asyncio.timeout(180), aclosing(stream):
        async for chunk in stream:
            marker = split_code_marker(chunk)
            if marker:
                name, data = marker
                if name=="usage" and isinstance(data,dict):
                    usage["events"] += 1
                    for field in ("inputTokens","outputTokens"):
                        if type(data.get(field)) is int and data[field]>=0: usage[field]+=data[field]
                if name=="diff" and isinstance(data,dict) and data.get("warnings"):
                    raise ValueError("Read-only planner reported workspace audit warnings.")
                continue
            if chunk.strip():
                last = chunk.replace(api_key,"[redacted]") if api_key else chunk
                if len(last)>48_000: raise ValueError("Planner output too large.")
    plan, levels = parse_plan(last, req)
    graph = compile_graph(plan, levels, req, files, tests)
    return {"graph":graph.model_dump(by_alias=True),"plan":plan.model_dump(),"engine":cap.id,
            "durationMs":round((time.monotonic()-start)*1000),
            "usage":usage if usage["events"] else None}
