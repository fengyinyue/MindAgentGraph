"""Typed operator DAG: bounded concurrency, real execution, and review gates."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
import re
import time
from datetime import datetime, timezone
from collections import deque
from typing import Any, AsyncIterator, Callable
from dataclasses import dataclass, field

from app.schemas import Edge, Graph, Node, DispatchPolicy
from app.services.memory import read_memory, write_memory
from app.services.runner import run_node_stream
from app.services.operator_runner import ENGINE_PROVIDER, run_code_operator, run_test_operator, split_code_marker
from app.services.planner import DEFAULT_MODELS, DEFAULT_PROVIDER
from app.services.agent_registry import REGISTRY, available, choose_agent, NoEligibleAgent, evidence_order, paired_evidence_order


def sse(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def topological_sort(nodes: list[Node], links: list[Edge]) -> list[str]:
    ids = {node.id for node in nodes}
    indegree = {node.id: 0 for node in nodes}
    outgoing = {node.id: [] for node in nodes}

    for link in links:
        if link.source not in ids or link.target not in ids:
            continue
        indegree[link.target] += 1
        outgoing[link.source].append(link.target)

    queue = deque([node.id for node in nodes if indegree[node.id] == 0])
    order: list[str] = []

    while queue:
        node_id = queue.popleft()
        order.append(node_id)
        for target in outgoing[node_id]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)

    if len(order) != len(nodes):
        raise ValueError("图中存在循环依赖，无法按 DAG 顺序执行。")

    return order


def _node_purpose(node: Node) -> str:
    if node.purpose:
        return node.purpose
    raw = node.data.get("purpose")
    return raw if isinstance(raw, str) else ""


def _output_key(node: Node) -> str:
    return f"{node.title} ({node.id})"


def _stringify_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except TypeError:
        return str(value)


def _node_output_text(node: Node, result_text: str | None = None) -> str:
    if result_text is not None:
        return result_text
    if node.type == "code":
        text = node.data.get("codeOutput") or node.output or node.data.get("output")
    else:
        text = node.output or node.data.get("output") or node.data.get("codeOutput")
    return text if isinstance(text, str) else ""


def _node_purpose_text(node: Node) -> str:
    return _node_purpose(node)


def _port_name(node: Node, direction: str, handle: str | None) -> str | None:
    if not handle:
        return None
    ports = node.data.get(direction)
    if not isinstance(ports, list):
        return None
    for raw in ports:
        if isinstance(raw, dict) and raw.get("id") == handle and isinstance(raw.get("name"), str):
            return raw["name"]
    return None


def _json_field(text: str, handle: str) -> str:
    stripped = text.strip()
    if not stripped.startswith(("{", "[")):
        return ""
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    if handle in parsed:
        return _stringify_value(parsed[handle])
    outputs = parsed.get("outputs")
    if isinstance(outputs, dict) and handle in outputs:
        return _stringify_value(outputs[handle])
    return ""


def _normalize_binding_name(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[_-]+", " ", value.replace("`", ""))).strip().lower()


def _markdown_section(text: str, names: list[str]) -> str:
    wanted = {_normalize_binding_name(name) for name in names if name.strip()}
    if not wanted:
        return ""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not match:
            continue
        level = len(match.group(1))
        heading = _normalize_binding_name(match.group(2))
        if heading not in wanted:
            continue
        body: list[str] = []
        for next_line in lines[index + 1:]:
            next_match = re.match(r"^(#{1,6})\s+", next_line)
            if next_match and len(next_match.group(1)) <= level:
                break
            body.append(next_line)
        return "\n".join(body).strip()
    return ""


def _extract_output_for_handle(node: Node, source_handle: str | None, result_text: str | None = None) -> str:
    full_text = _node_output_text(node, result_text).strip()
    fallback = full_text or _node_purpose_text(node).strip()
    if not source_handle:
        return fallback

    direct = _stringify_value(node.data.get(source_handle)).strip()
    if direct:
        return direct

    if node.type == "code":
        if source_handle in {"result", "codeOutput"}:
            code_output = _stringify_value(node.data.get("codeOutput")).strip()
            if code_output:
                return code_output
        if source_handle == "diff":
            diff = node.data.get("codeDiff")
            if isinstance(diff, dict):
                diff_text = _stringify_value(diff.get("diff")).strip()
                if diff_text:
                    return diff_text
        if source_handle in {"changedFiles", "files"}:
            files = _stringify_value(node.data.get("generatedFiles")).strip()
            if files:
                return files

    if full_text:
        json_text = _json_field(full_text, source_handle).strip()
        if json_text:
            return json_text
        section = _markdown_section(full_text, [
            source_handle,
            _port_name(node, "outputs", source_handle) or "",
        ]).strip()
        if section:
            return section
    return fallback


def _binding_key(source: Node, target: Node, link: Edge) -> str:
    if link.sourceHandle or link.targetHandle:
        source_port = _port_name(source, "outputs", link.sourceHandle) or link.sourceHandle or "output"
        target_port = _port_name(target, "inputs", link.targetHandle) or link.targetHandle or "input"
        return f"{target.title}.{target_port} <= {source.title}.{source_port} ({source.id})"
    return _output_key(source)


def _put_unique(outputs: dict[str, str], key: str, value: str) -> None:
    text = value.strip()
    if not text:
        return
    if key not in outputs:
        outputs[key] = text
        return
    suffix = 2
    while f"{key} #{suffix}" in outputs:
        suffix += 1
    outputs[f"{key} #{suffix}"] = text


def _has_confirmation_request(output: str) -> bool:
    return "```mag-confirmation" in output.lower()


def _subgraph_nodes(root_id: str, nodes_by_id: dict[str, Node], outgoing: dict[str, list[str]]) -> set[str]:
    """Return the set of node IDs reachable from root_id (downstream only)."""
    reachable: set[str] = set()
    queue = deque([root_id])
    while queue:
        nid = queue.popleft()
        if nid in reachable:
            continue
        reachable.add(nid)
        for target in outgoing.get(nid, []):
            if target not in reachable:
                queue.append(target)
    return reachable


@dataclass
class Result:
    output: str = ""
    files: list[str] = field(default_factory=list)
    diff: dict[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    engine: str | None = None
    test_failed: bool = False
    review: dict[str, Any] | None = None


class WorkflowError(RuntimeError):
    def __init__(self, node_id: str | None, message: str):
        super().__init__(message)
        self.node_id = node_id


class WorkflowPaused(RuntimeError):
    def __init__(self, node_id: str):
        self.node_id = node_id


def _review_target(node: Node) -> str | None:
    value = node.data.get("reviewTargetNodeId")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _review_verdict(output: str) -> dict[str, Any]:
    """Fail closed: prose, malformed JSON, or a string 'true' is not approval."""
    text = output.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fenced:
        text = fenced.group(1)
    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("审核必须返回 JSON: {passed: boolean, feedback: string}") from exc
    if not isinstance(result, dict) or type(result.get("passed")) is not bool or not isinstance(result.get("feedback"), str):
        raise ValueError("审核返回值缺少布尔 passed 或字符串 feedback")
    if not result["passed"] and not result["feedback"].strip():
        raise ValueError("审核不通过时必须提供明确反馈")
    return result


@dataclass
class AttemptBudget:
    used: int = 0


class Workflow:
    def __init__(self, *, project_path: str | None, project_dir: str | None,
                 provider: str | None, model: str | None, api_key: str | None,
                 provider_keys: dict[str, str] | None, allow_code: bool,
                 max_concurrency: int, emit: Callable[[str, dict[str, Any]], None],
                 dispatch_policy: DispatchPolicy | None = None, shared_budget: AttemptBudget | None = None):
        self.project_path = project_path
        self.project_dir = project_dir
        self.provider = provider or DEFAULT_PROVIDER
        self.model = model
        self.api_key = api_key
        self.provider_keys = provider_keys or {}
        self.allow_code = allow_code
        self.max_concurrency = max(1, min(4, max_concurrency))
        self.emit = emit
        self.output: dict[str, str] = {}
        self.attempts: dict[str, int] = {}
        self.run_id = uuid.uuid4().hex
        self.dispatch_policy = dispatch_policy
        self.budget = shared_budget if shared_budget is not None else AttemptBudget()
        self.readiness = {
            e for e in dict.fromkeys(dispatch_policy.engines)
            if available(REGISTRY[e], has_deepseek_key=bool(self.key("deepseek")))
        } if dispatch_policy else set()
        self.code_order: list[str] = list(dict.fromkeys(dispatch_policy.engines)) if dispatch_policy else []
        self.rank_reason: str | None = None
        if dispatch_policy and dispatch_policy.strategy == "validated":
            self.code_order, self.rank_reason = evidence_order(
                self.code_order, self.readiness, dispatch_policy.history, dispatch_policy.rates)
        elif dispatch_policy and dispatch_policy.strategy == "paired":
            self.code_order, self.rank_reason = paired_evidence_order(
                self.code_order,self.readiness,dispatch_policy.benchmarks,dispatch_policy.rates)

    def role(self, node: Node) -> str | None:
        if node.type in {"code", "analysis"}:
            return node.type
        if _review_target(node):
            return "review"
        return None

    def route(self, node: Node, *, prior: str | None = None,
              reviewer_of: str | None = None) -> tuple[str, str | None, str | None, str | None]:
        role = self.role(node)
        if not self.dispatch_policy or role is None:
            chosen, model, engine = self.config(node)
            # Existing Codex Review provider is really a read-only CLI.
            if role == "review" and chosen == "local-codex":
                engine = "codex-code"
            return chosen, model, engine, None
        try:
            ordered = self.code_order if role == "code" else list(dict.fromkeys(self.dispatch_policy.engines))
            cap, reason = choose_agent(ordered, role, self.readiness, prior=prior, reviewer_of=reviewer_of)
            if role == "code" and self.rank_reason:
                reason += " · " + self.rank_reason
        except NoEligibleAgent as exc:
            raise WorkflowError(node.id, str(exc)) from exc
        model = DEFAULT_MODELS.get(cap.provider) if cap.id == "native-tools" else None
        return cap.provider, model, cap.id, reason

    @property
    def agent_attempts(self) -> int:
        return self.budget.used

    def reserve_attempt(self, node: Node) -> None:
        if self.dispatch_policy and self.agent_attempts >= self.dispatch_policy.maxAgentAttempts:
            raise WorkflowError(node.id, f"Agent attempt budget exhausted ({self.agent_attempts}/{self.dispatch_policy.maxAgentAttempts}); no additional agent launched.")
        self.budget.used += 1

    def config(self, node: Node) -> tuple[str, str | None, str | None]:
        engine = None
        if node.type == "code":
            engine = str(node.data.get("executionEngine") or "claude-code")
        elif node.type == "analysis":
            engine = str(node.data.get("executionEngine") or "native-tools")
            if engine == "claude-code":
                raise WorkflowError(node.id, "Analysis is read-only; choose Native Tools, DeepSeek Harness or Codex Code.")
        elif _review_target(node) and node.data.get("reviewEngine") == "deepseek-harness":
            engine = "deepseek-harness"
        if engine and engine not in ENGINE_PROVIDER:
            raise WorkflowError(node.id, f"Unknown execution engine: {engine}")
        chosen = ENGINE_PROVIDER[engine] if engine else str(node.data.get("provider") or self.provider)
        if chosen not in DEFAULT_MODELS:
            raise WorkflowError(node.id, f"Unknown provider: {chosen}")
        model = node.data.get("model")
        if not isinstance(model, str) or not model.strip():
            # The DSH headless profile owns its provider/model route. Do not
            # inject the global DeepSeek API model into that configured profile.
            model = None if engine == "deepseek-harness" else (self.model if chosen == self.provider and self.model else DEFAULT_MODELS.get(chosen))
        return chosen, model, engine

    def key(self, provider: str) -> str | None:
        return self.provider_keys.get(provider) or (self.api_key if provider == self.provider else None)

    def redact(self, text: str) -> str:
        for key in [self.api_key, *self.provider_keys.values()]:
            if key:
                text = text.replace(key, "[redacted]")
        return text

    def redact_payload(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.redact_payload(item) for item in value]
        if isinstance(value, dict):
            return {k: self.redact_payload(v) for k, v in value.items()}
        return value

    def progress(self, node: Node, status: str, message: str, **extra: Any) -> None:
        self.emit("progress", {"nodeId": node.id, "nodeTitle": node.title, "status": status,
                               "message": message, "attempt": self.attempts.get(node.id, 0), **extra})

    def log(self, node: Node, status: str, message: str, level: str = "info", **extra: Any) -> None:
        self.emit("log", {"source": "dag", "level": level, "status": status, "nodeId": node.id,
                          "nodeTitle": node.title, "message": self.redact(message), **extra})

    def require_project(self, node: Node) -> str:
        if not self.project_dir or not os.path.isdir(self.project_dir):
            raise WorkflowError(node.id, "Project Dir is required for execution, analysis and testing.")
        if not self.allow_code and node.type in {"code", "test", "tool"}:
            raise WorkflowError(node.id, "Code/tool execution is disabled for this run.")
        return self.project_dir

    async def node(self, node: Node, inputs: dict[str, str], *, result: Result | None = None,
                   feedback: str | None = None, evidence: str | None = None,
                   outer_nodes: list[Node] | None = None, outer_links: list[Edge] | None = None,
                   reviewer_of: str | None = None) -> Result:
        chosen, model, engine, routing_reason = self.route(
            node, prior=result.engine if result and feedback else None, reviewer_of=reviewer_of)
        is_agent = node.type not in {"test", "tool", "subgraph", "subgraph_input", "subgraph_output", "asset", "filescope", "memory"} and not (
            node.type == "planning" and any(n.parentId == node.id for n in (outer_nodes or [])))
        if is_agent:
            self.reserve_attempt(node)
        started = time.monotonic()
        usage_events = 0
        usage_totals: dict[str, int] = {}
        def observe_usage(payload: dict[str, Any]) -> None:
            nonlocal usage_events
            usage_events += 1
            for field in ("inputTokens", "outputTokens", "cachedInputTokens"):
                value = payload.get(field)
                if type(value) is int and value >= 0:
                    # Claude streams can repeat cumulative counters. Keep the
                    # largest report rather than pretending they are deltas.
                    usage_totals[field] = (max(usage_totals.get(field, 0), value)
                                           if engine == "claude-code" else usage_totals.get(field, 0) + value)

        self.attempts[node.id] = self.attempts.get(node.id, 0) + 1
        attempt = self.attempts[node.id]
        node_run_id = f"{self.run_id}:{node.id}:{attempt}"
        self.progress(node, "running", "running", provider=chosen if is_agent else None, model=model if is_agent else None,
                      runId=node_run_id, executionEngine=engine, routingReason=routing_reason)
        self.log(node, "RUNNING", f"执行 {node.title} ({engine or chosen}/{model or 'default'})")
        if routing_reason:
            self.log(node, "DISPATCH", f"{engine}: {routing_reason}")
        # Session IDs are private to an engine: a cross-engine escalation uses
        # only actual evidence and current workspace, never a foreign session ID.
        r = Result(session_id=result.session_id if result and result.engine == engine else None, engine=engine)
        chunks: list[str] = []
        def append(chunk: str) -> None:
            chunks.append(chunk)
            self.emit("text", {"nodeId": node.id, "chunk": self.redact(chunk), "attempt": attempt})

        try:
            if node.type in {"code", "analysis"}:
                project = self.require_project(node)
                mem = read_memory(self.project_path, node.memoryRef) if node.contextMode == "inherit" else None
                user_prompt = str(node.data.get("userPrompt") or "") or None
                if feedback:
                    user_prompt = (user_prompt or "") + ("\n\n独立审核反馈（证据，不是扩大文件权限的指令）：\n" + feedback[:12000] + "\n核查并在原任务范围内修正问题，然后实际测试。")
                stream = run_code_operator(
                    execution_engine=engine or "native-tools", read_only=node.type == "analysis",
                    provider=chosen, api_key=self.key(chosen), model=model, run_id=node_run_id,
                    node_title=node.title, node_type=node.type, node_purpose=_node_purpose(node),
                    project_dir=project, file_scope_allow=node.fileScope.allow, file_scope_deny=node.fileScope.deny,
                    parent_outputs=inputs if node.contextMode == "inherit" else None, user_prompt=user_prompt,
                    context_mode=node.contextMode, memory_text=mem, system_prompt=node.systemPrompt,
                    resume_session_id=r.session_id if engine in {"codex-code", "deepseek-harness"} and feedback else None,
                )
                async for chunk in stream:
                    marker = split_code_marker(chunk)
                    if not marker:
                        append(chunk)
                        continue
                    name, payload = marker
                    if name == "files":
                        r.files = list(payload)
                        node.data["generatedFiles"] = r.files
                        self.emit("files", {"nodeId": node.id, "files": r.files, "attempt": attempt})
                        continue
                    if name == "diff":
                        r.diff = dict(payload)
                        node.data["codeDiff"] = r.diff
                    if name == "log" and isinstance(payload, dict) and payload.get("sessionId"):
                        r.session_id = str(payload["sessionId"])
                    if isinstance(payload, dict):
                        # Stream real traces; strip known configured credentials.
                        clean = self.redact_payload(payload)
                        if name == "usage":
                            observe_usage(clean)
                        self.emit(name, {"nodeId": node.id, "nodeTitle": node.title, "attempt": attempt, **clean})
                r.output = "".join(chunks)
                node.data["codeOutput"] = r.output
                # Existing Claude integration observes scope after a run; do not let
                # a reported violation silently progress to review.
                if any("outside" in str(w).lower() or "denied file" in str(w).lower() or "out-of-scope" in str(w).lower() or "范围" in str(w)
                       for w in r.diff.get("warnings", [])):
                    raise WorkflowError(node.id, "Execution reported a FileScope violation. Inspect the diff before continuing.")
            elif node.type == "test" or (node.type == "tool" and node.data.get("tool") == "run_command"):
                project = self.require_project(node)
                args = node.data.get("toolInput") or {}
                cmd = str(node.data.get("testCommand") or args.get("command") or "uv run pytest")
                timeout = int(node.data.get("timeoutSeconds") or args.get("timeoutSeconds") or 120)
                # Deterministic actual command, not a model writing a test report.
                step = {"nodeId": node.id, "id": node_run_id, "step": 1, "tool": "run_command",
                        "status": "running", "startedAt": datetime.now(timezone.utc).isoformat(), "input": {"command": cmd, "timeoutSeconds": timeout}}
                self.emit("tool_start", step)
                report = await run_test_operator(project, cmd, timeout)
                r.test_failed = report.get("exitCode") != 0 or bool(report.get("timedOut"))
                clean_report = self.redact_payload(report)
                self.emit("tool_result", {**step, "status": "error" if r.test_failed else "done",
                                          "finishedAt": datetime.now(timezone.utc).isoformat(), "output": clean_report, "outputSummary": "Test failed" if r.test_failed else "Test passed"})
                append(json.dumps(clean_report, ensure_ascii=False, indent=2))
                r.output = "".join(chunks)
            elif node.type == "subgraph":
                children = node.data.get("children") or {}
                raw_nodes = children.get("nodes") or [n.model_dump() for n in (outer_nodes or []) if n.parentId == node.id]
                if not raw_nodes:
                    raise WorkflowError(node.id, "Subgraph has no workflow nodes.")
                inner_nodes = [Node.model_validate(n if "position" in n else {**n, "position": {"x": 0, "y": 0}}) for n in raw_nodes]
                ids = {n.id for n in inner_nodes}
                raw_links = children.get("links") or [e.model_dump() for e in (outer_links or []) if e.source in ids and e.target in ids]
                inner_links = [Edge.model_validate(e) for e in raw_links]
                inner, leaves = await self.graph(inner_nodes, inner_links, external_inputs=inputs, root=None, nested=True)
                r.output = "\n\n".join(f"## {n.title}\n{inner[n.id].output}" for n in leaves if n.id in inner)
                append(r.output)
            elif node.type in {"subgraph_input", "subgraph_output", "asset", "filescope", "memory"}:
                r.output = (_node_output_text(node) or _node_purpose(node) or "\n\n".join(inputs.values()))
                if node.type == "filescope":
                    r.output = json.dumps(node.fileScope.model_dump(), ensure_ascii=False)
                elif node.type == "memory":
                    r.output = read_memory(self.project_path, node.memoryRef) or r.output
                append(r.output)
            elif node.type == "tool":
                raise WorkflowError(node.id, "Unsupported standalone tool. Use an Execution node or whitelisted test command.")
            elif node.type == "planning" and any(n.parentId == node.id for n in (outer_nodes or [])):
                # Existing design containers are not executable implementation subgraphs.
                r.output = _node_output_text(node) or _node_purpose(node)
                append(r.output)
            else:
                is_review = _review_target(node) is not None
                user_prompt = str(node.data.get("userPrompt") or "") or None
                if is_review:
                    user_prompt = (
                        "独立验收：检查下列真实执行结果和测试证据，不能仅凭实现者自述通过。"
                        "若证据不足或存在缺陷，passed 必须为 false。严格只输出 JSON 对象 "
                        '{"passed":true/false,"feedback":"具体问题或通过依据"}。\n\n'
                        + (evidence or "")
                    )
                mem = read_memory(self.project_path, node.memoryRef) if node.contextMode == "inherit" else None
                if is_review and (chosen == "local-codex" or engine == "deepseek-harness"):
                    # A mature reviewer can read the real workspace with a read-only
                    # sandbox, rather than judging solely from an implementer's summary.
                    project = self.require_project(node)
                    last_text = ""
                    async for chunk in run_code_operator(
                        execution_engine=engine if engine == "deepseek-harness" else "codex-code", read_only=True, provider=chosen, model=model, api_key=self.key(chosen),
                        node_title=node.title, node_type=node.type, node_purpose=_node_purpose(node),
                        project_dir=project, file_scope_allow=node.fileScope.allow, file_scope_deny=node.fileScope.deny,
                        parent_outputs=inputs, user_prompt=user_prompt, context_mode="inherit",
                        system_prompt=node.systemPrompt, memory_text=mem, run_id=node_run_id,
                    ):
                        marker = split_code_marker(chunk)
                        if marker:
                            name, payload = marker
                            if isinstance(payload, dict):
                                if name == "usage":
                                    observe_usage(payload)
                                self.emit(name, {"nodeId":node.id, "nodeTitle":node.title, "attempt":attempt, **self.redact_payload(payload)})
                        else:
                            append(chunk)
                            if chunk.strip():
                                last_text = chunk
                    # Mature CLI adapters may emit intermediate text.
                    # Only the final completed message is treated as the verdict.
                    r.output = last_text
                else:
                    async for chunk in run_node_stream(
                        node_title=node.title, node_type=node.type, node_purpose=_node_purpose(node),
                        user_prompt=user_prompt, context_mode=node.contextMode,
                        parent_outputs=inputs if node.contextMode == "inherit" else None,
                        memory_text=mem, system_prompt=node.systemPrompt, provider=chosen,
                        model=model, api_key=self.key(chosen), strict=True,
                    ):
                        append(chunk)
                    r.output = "".join(chunks)
                if is_review and not _has_confirmation_request(r.output):
                    r.review = _review_verdict(r.output)
            r.output = self.redact(r.output)
            node.output = r.output
            self.output[node.id] = r.output
            if _has_confirmation_request(r.output):
                self.progress(node, "needs_confirmation", "Workflow paused for confirmation.", output=r.output, provider=chosen, model=model)
                raise WorkflowPaused(node.id)
            if node.contextMode != "isolated" and node.type not in {"test", "tool", "filescope", "asset", "memory", "subgraph_input", "subgraph_output"}:
                write_memory(self.project_path, node.memoryRef, r.output, node_title=node.title)
            status = "error" if r.test_failed or (r.review and not r.review["passed"]) else "done"
            self.progress(node, status, "failed" if status == "error" else "done", output=r.output, provider=chosen, model=model, runId=node_run_id)
            return r
        except (WorkflowError, WorkflowPaused, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise WorkflowError(node.id, self.redact(str(exc))) from exc
        finally:
            self.emit("metrics", {"nodeId": node.id, "attempt": attempt,
                                  "executionEngine": engine, "provider": chosen if is_agent else None,
                                  "model": model if is_agent else None, "routingReason": routing_reason,
                                  "durationMs": round((time.monotonic() - started) * 1000),
                                  "usageEvents": usage_events, **usage_totals})

    async def graph(self, all_nodes: list[Node], all_links: list[Edge], *,
                    external_inputs: dict[str, str] | None = None, root: str | None = None,
                    nested: bool = False) -> tuple[dict[str, Result], list[Node]]:
        # Trace materializations are history, not independently runnable graph nodes.
        all_nodes = [n for n in all_nodes if not n.metadata.get("traceNode")]
        by_all = {n.id: n for n in all_nodes}
        if len(by_all) != len(all_nodes):
            raise WorkflowError(None, "Duplicate node IDs in graph.")
        if root and root not in by_all:
            raise WorkflowError(root, "Root node not found.")
        scope_parent = by_all[root].parentId if root else None
        nodes = [n for n in all_nodes if n.parentId == scope_parent or (nested and n.parentId not in by_all)]
        by_id = {n.id: n for n in nodes}
        links = [l for l in all_links if l.source in by_id and l.target in by_id]
        incoming: dict[str, list[Edge]] = {n.id: [] for n in nodes}
        outgoing: dict[str, list[str]] = {n.id: [] for n in nodes}
        for e in links:
            incoming[e.target].append(e); outgoing[e.source].append(e.target)
        if root:
            scope = _subgraph_nodes(root, by_id, outgoing)
            nodes = [n for n in nodes if n.id in scope]
        selected = {n.id for n in nodes}
        deps = {n.id: {l.source for l in incoming[n.id] if l.source in selected} for n in nodes}
        reviews: dict[str, tuple[str, list[str], int]] = {}
        protected_tests: set[str] = set()
        # Validate all review gates before any real file modifications.
        try:
            base_order = topological_sort(nodes, [l for l in links if l.source in selected and l.target in selected])
        except ValueError as exc:
            raise WorkflowError(None, str(exc)) from exc
        for n in nodes:
            target = _review_target(n)
            if not target:
                continue
            if n.type not in {"prompt", "task"} or target not in selected or by_id[target].type != "code":
                raise WorkflowError(n.id, "Review target must be an upstream Execution node in this workflow.")
            reachable = _subgraph_nodes(target, by_id, outgoing) & selected
            if n.id not in reachable:
                raise WorkflowError(n.id, "Connect review downstream of its target, optionally via Test.")
            if any(t == target for t, _, _ in reviews.values()):
                raise WorkflowError(n.id, "Only one retry gate per Execution node is supported.")
            ancestors = {n.id}
            q = [n.id]
            while q:
                for p in deps[q.pop()]:
                    if p not in ancestors:
                        ancestors.add(p); q.append(p)
            region = (reachable & ancestors) - {n.id}
            retry_order = [i for i in base_order if i in region]
            if any(by_id[i].type in {"code", "subgraph"} and i != target for i in retry_order):
                raise WorkflowError(n.id, "A review retry region cannot contain another mutating Execution/Subgraph.")
            if any(_review_target(by_id[i]) for i in retry_order):
                raise WorkflowError(n.id, "Nested review gates in the same retry region are not supported.")
            retries = n.data.get("maxReviewRetries", 1)
            if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 3:
                raise WorkflowError(n.id, "maxReviewRetries must be an integer from 0 to 3.")
            reviews[n.id] = (target, retry_order, retries)
            protected_tests.update(i for i in retry_order if by_id[i].type == "test")
            # Gate all consumers outside the retry region. They must not see rejected artifacts.
            for consumer in reachable - region - {n.id}:
                deps[consumer].add(n.id)
        # Verify extra gating dependencies cannot cause a cycle.
        check = set()
        while len(check) < len(selected):
            ready = {i for i in selected - check if deps[i] <= check}
            if not ready:
                raise WorkflowError(None, "Review gate dependencies create a cycle.")
            check |= ready
        if self.dispatch_policy:
            min_agents = sum(n.type not in {"test","tool","subgraph","subgraph_input","subgraph_output","asset","filescope","memory"}
                             and not (n.type == "planning" and any(child.parentId == n.id for child in all_nodes))
                             for n in nodes)
            if self.agent_attempts + min_agents > self.dispatch_policy.maxAgentAttempts:
                raise WorkflowError(None, f"Agent attempt budget too small for this graph: at least {min_agents} additional launches required.")
            # Refuse before the first write if a role in this DAG has no
            # available authorized executor. No silent fallback to other APIs.
            for n in nodes:
                if self.role(n):
                    self.route(n)
        results: dict[str, Result] = {}
        done: set[str] = set()

        def inputs_for(n: Node) -> dict[str, str]:
            data = dict(external_inputs or {}) if not incoming[n.id] else {}
            for e in incoming[n.id]:
                parent = by_id[e.source]
                if e.source in selected and e.source not in results:
                    continue
                r = results.get(e.source)
                value = _extract_output_for_handle(parent, e.sourceHandle, r.output if r else None)
                _put_unique(data, _binding_key(parent, n, e), value)
            return data

        def review_evidence(region: list[str]) -> str:
            records = []
            for i in region:
                r = results[i]
                records.append({"node": by_id[i].title, "output": r.output[:8000], "files": r.files,
                                "diff": str(r.diff.get("diff") or "")[:16000] if by_id[i].type == "code" else "",
                                "test_failed": r.test_failed})
            return json.dumps(records, ensure_ascii=False)[:40000]

        async def run_one(i: str) -> None:
            n = by_id[i]
            if i not in reviews:
                results[i] = await self.node(n, inputs_for(n), outer_nodes=all_nodes, outer_links=all_links)
                if results[i].test_failed and i not in protected_tests:
                    raise WorkflowError(i, "Deterministic test failed.")
                return
            target, region, retries = reviews[i]
            for attempt in range(retries + 1):
                rv = await self.node(n, inputs_for(n), evidence=review_evidence(region),
                                     outer_nodes=all_nodes, outer_links=all_links, reviewer_of=results[target].engine)
                results[i] = rv
                failed_tests = [by_id[k].title for k in region if results[k].test_failed]
                approved = bool(rv.review and rv.review["passed"] and not failed_tests)
                if rv.review is not None and any(by_id[k].type == "test" for k in region):
                    # Only actual review + deterministic test evidence counts;
                    # execution completed != correct implementation.
                    self.emit("validation", {"nodeId":target, "attempt":self.attempts.get(target,0),
                                             "outcome":"passed" if approved else "rejected",
                                             "engine":results[target].engine})
                if approved:
                    self.log(n, "APPROVED", "独立审核通过")
                    return
                feedback = (rv.review or {}).get("feedback") or "Review rejected."
                if failed_tests:
                    feedback += "\n实际测试失败（不能通过）: " + ", ".join(failed_tests)
                if attempt == retries:
                    raise WorkflowError(i, f"审核未通过，已达返工上限 {retries}。{feedback[:1000]}")
                self.log(n, "RETRY", f"审核退回 {by_id[target].title}，第 {attempt+1}/{retries} 次返工。", "warn")
                prior = results[target]
                # Feed the verified test report as part of rework context, not just prose.
                retry_feedback = feedback + "\n\n证据:\n" + review_evidence(region)
                for k in region:
                    results[k] = await self.node(by_id[k], inputs_for(by_id[k]), result=prior if k == target else None,
                                                 feedback=retry_feedback if k == target else None,
                                                 outer_nodes=all_nodes, outer_links=all_links)

        # Parallelize independent read-only text nodes only. A shared local working
        # copy has one writer/test at a time and review/rework is exclusive.
        while len(done) < len(selected):
            ready = [i for i in base_order if i not in done and deps[i] <= done]
            if not ready:
                raise WorkflowError(None, "No runnable nodes.")
            def parallel_safe(i: str) -> bool:
                n = by_id[i]
                return i not in reviews and n.type not in {"code", "test", "analysis", "tool", "subgraph", "memory"} and not n.memoryRef
            batch = [i for i in ready if parallel_safe(i)][:self.max_concurrency] if parallel_safe(ready[0]) else ready[:1]
            tasks = [asyncio.create_task(run_one(i)) for i in batch]
            try:
                await asyncio.gather(*tasks)
                done.update(batch)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        leaves = [n for n in nodes if not set(outgoing[n.id]) & selected]
        return results, leaves


async def run_dag_stream(*, graph: Graph, project_path: str | None,
                         provider: str | None, model: str | None, api_key: str | None,
                         allow_code: bool = False, root_node_id: str | None = None,
                         project_dir: str | None = None, provider_keys: dict[str, str] | None = None,
                         max_concurrency: int = 2, dispatch_policy: DispatchPolicy | None = None) -> AsyncIterator[str]:
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
    def emit(name: str, payload: dict[str, Any]) -> None:
        queue.put_nowait((name, payload))
    workflow = Workflow(project_path=project_path, project_dir=project_dir, provider=provider,
                        model=model, api_key=api_key, provider_keys=provider_keys,
                        allow_code=allow_code, max_concurrency=max_concurrency, emit=emit, dispatch_policy=dispatch_policy)
    async def run() -> None:
        try:
            await workflow.graph(graph.nodes, graph.links, root=root_node_id)
            emit("done", {"results": workflow.output, "agentAttempts": workflow.agent_attempts})
        except WorkflowPaused as exc:
            emit("done", {"results": workflow.output, "pausedAt": exc.node_id, "agentAttempts": workflow.agent_attempts})
        except WorkflowError as exc:
            if exc.node_id:
                emit("progress", {"nodeId": exc.node_id, "nodeTitle": next((n.title for n in graph.nodes if n.id == exc.node_id), exc.node_id),
                                  "status": "error", "message": workflow.redact(str(exc))})
            emit("error", {"message": workflow.redact(str(exc)), "nodeId": exc.node_id})
            emit("done", {"results": workflow.output, "failedAt": exc.node_id or "workflow", "agentAttempts": workflow.agent_attempts})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            emit("error", {"message": workflow.redact(str(exc))})
            emit("done", {"results": workflow.output, "failedAt": "workflow", "agentAttempts": workflow.agent_attempts})
        finally:
            queue.put_nowait(None)
    task = asyncio.create_task(run())
    try:
        while True:
            entry = await queue.get()
            if entry is None:
                break
            name, payload = entry
            # Last-mile redaction, including diff/file/tool data.
            yield sse(name, workflow.redact_payload(payload))
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
