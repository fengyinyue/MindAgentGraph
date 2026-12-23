from typing import Any, Literal, Optional
from pydantic import BaseModel, Field, SecretStr, field_validator

NodeType = Literal[
    "prompt", "planning", "subgraph", "subgraph_input", "subgraph_output", "memory", "filescope",
    "analysis", "code", "api", "asset", "agent", "test", "task", "tool", "semantic",
]
ContextMode = Literal["inherit", "explicit", "isolated"]
ProviderName = Literal["anthropic", "deepseek", "openai", "local-claude", "local-codex"]
CodeExecutionEngine = Literal["native-tools", "claude-code", "codex-code", "deepseek-harness"]


class Position(BaseModel):
    x: float
    y: float


class FileScope(BaseModel):
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class ToolPolicy(BaseModel):
    tools: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class RunRecord(BaseModel):
    id: str
    startedAt: str
    attempt: Optional[int] = None
    dagRunId: Optional[str] = None
    finishedAt: Optional[str] = None
    status: Literal["running", "done", "error", "cancelled"]
    provider: Optional[str] = None
    model: Optional[str] = None
    inputTokens: Optional[int] = None
    outputTokens: Optional[int] = None
    executionEngine: Optional[str] = None
    routingReason: Optional[str] = None
    durationMs: Optional[int] = None
    usageEvents: Optional[int] = None
    cachedInputTokens: Optional[int] = None
    error: Optional[str] = None
    changedFiles: list[str] = Field(default_factory=list)
    diff: Optional[str] = None
    diffTruncated: Optional[bool] = None
    diffWarnings: list[str] = Field(default_factory=list)
    toolTrace: list[dict[str, Any]] = Field(default_factory=list)


class Node(BaseModel):
    id: str
    type: NodeType
    title: str
    position: Position
    contextMode: ContextMode = "inherit"
    fileScope: FileScope = Field(default_factory=FileScope)
    toolPolicy: ToolPolicy = Field(default_factory=ToolPolicy)
    memoryRef: Optional[str] = None
    systemPrompt: Optional[str] = None
    parentId: Optional[str] = None
    data: dict[str, Any] = Field(default_factory=dict)
    summary: Optional[str] = None
    purpose: Optional[str] = None
    output: Optional[str] = None
    runHistory: list[RunRecord] = Field(default_factory=list)
    resourceRefs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EdgeChannel(BaseModel):
    from_: str = Field(alias="from")
    to: str

    model_config = {"populate_by_name": True}


class Edge(BaseModel):
    id: str
    source: str
    sourceHandle: Optional[str] = None
    target: str
    targetHandle: Optional[str] = None
    label: Optional[str] = None
    channel: Optional[EdgeChannel] = None


class Graph(BaseModel):
    nodes: list[Node]
    links: list[Edge]
    metadata: dict[str, Any] = Field(default_factory=dict)


class PlanRequest(BaseModel):
    goal: str
    provider: Optional[ProviderName] = None
    model: Optional[str] = None


class RunNodeInput(BaseModel):
    id: Optional[str] = None
    title: str
    type: NodeType
    purpose: Optional[str] = ""
    contextMode: ContextMode = "inherit"
    memoryRef: Optional[str] = None
    systemPrompt: Optional[str] = None


class DispatchPolicy(BaseModel):
    # Ordering is deliberate authorization, not a claim of measured quality.
    engines: list[CodeExecutionEngine] = Field(min_length=1, max_length=4)
    maxAgentAttempts: int = Field(default=12, ge=1, le=100, strict=True)

    @field_validator("engines")
    @classmethod
    def unique_engines(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Dispatch engine allowlist must be unique")
        return value


class RunDagRequest(BaseModel):
    graph: Graph
    projectPath: Optional[str] = None
    provider: Optional[ProviderName] = None
    model: Optional[str] = None
    projectDir: Optional[str] = None
    providerKeys: dict[ProviderName, SecretStr] = Field(default_factory=dict, repr=False)
    maxConcurrency: int = Field(default=2, ge=1, le=4)
    dispatchPolicy: Optional[DispatchPolicy] = None
    allowCode: bool = False
    rootNodeId: Optional[str] = None


class RunNodeRequest(BaseModel):
    strict: bool = True
    node: RunNodeInput
    userPrompt: Optional[str] = None
    parentOutputs: Optional[dict[str, str]] = None
    projectPath: Optional[str] = None
    provider: Optional[ProviderName] = None
    model: Optional[str] = None


class CodeRunRequest(BaseModel):
    node: RunNodeInput
    projectDir: str
    projectPath: Optional[str] = None
    fileScopeAllow: Optional[list[str]] = None
    fileScopeDeny: Optional[list[str]] = None
    parentOutputs: Optional[dict[str, str]] = None
    userPrompt: Optional[str] = None
    provider: Optional[ProviderName] = None
    model: Optional[str] = None
    runId: Optional[str] = None
    readOnly: bool = False
    executionEngine: CodeExecutionEngine = "claude-code"


class CodeAnalysisRequest(BaseModel):
    node: RunNodeInput
    projectDir: str
    projectPath: Optional[str] = None
    fileScopeAllow: Optional[list[str]] = None
    fileScopeDeny: Optional[list[str]] = None
    parentOutputs: Optional[dict[str, str]] = None
    userPrompt: Optional[str] = None
    model: Optional[str] = None
    runId: Optional[str] = None
    executionEngine: CodeExecutionEngine = "native-tools"


class CodeCancelRequest(BaseModel):
    runId: str


class ToolBinding(BaseModel):
    targetArg: str          # 下游工具的参数键（输入端口 id）
    sourceStepId: str       # 上游步骤 id
    sourceField: str        # 上游结果字段名（输出端口 id）


class ToolStep(BaseModel):
    id: Optional[str] = None
    tool: str
    input: dict[str, Any] = Field(default_factory=dict)
    bindings: list[ToolBinding] = Field(default_factory=list)


class ToolSequenceRequest(BaseModel):
    projectDir: str
    fileScopeAllow: Optional[list[str]] = None
    fileScopeDeny: Optional[list[str]] = None
    steps: list[ToolStep] = Field(default_factory=list)
    runId: Optional[str] = None


class ExpandNodeSummary(BaseModel):
    id: str
    type: NodeType
    title: str
    purpose: Optional[str] = None
    hasOutput: bool = False
    outputSummary: Optional[str] = None


class ExpandPlanRequest(BaseModel):
    plan_text: str
    graph_kind: Literal["workflow", "structure"] = "workflow"
    expand_subgraphs: bool = False
    existing_nodes: list[ExpandNodeSummary] = Field(default_factory=list)
    upstream_outputs: dict[str, str] = Field(default_factory=dict)
    provider: Optional[ProviderName] = None
    model: Optional[str] = None


class ExpandModulesRequest(BaseModel):
    analysis_text: str
    existing_nodes: list[ExpandNodeSummary] = Field(default_factory=list)
    upstream_outputs: dict[str, str] = Field(default_factory=dict)
    provider: Optional[ProviderName] = None
    model: Optional[str] = None


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class GraphEditRequest(BaseModel):
    message: str
    history: list[ChatMessage] = Field(default_factory=list)
    graph: Graph
    activeParentId: Optional[str] = None
    provider: Optional[ProviderName] = None
    model: Optional[str] = None


class GraphEditResult(BaseModel):
    reply: str
    createNodes: list[dict[str, Any]] = Field(default_factory=list)
    updateNodes: list[dict[str, Any]] = Field(default_factory=list)
    deleteNodeIds: list[str] = Field(default_factory=list)
    createLinks: list[dict[str, Any]] = Field(default_factory=list)
    deleteLinkIds: list[str] = Field(default_factory=list)


class ProjectScanRequest(BaseModel):
    node: RunNodeInput
    projectDir: str
    projectPath: Optional[str] = None
    fileScopeAllow: Optional[list[str]] = None
    fileScopeDeny: Optional[list[str]] = None
    maxFiles: int = 200
    maxBytesPerFile: int = 4000


class ProjectScanFile(BaseModel):
    path: str
    kind: str
    reason: Optional[str] = None


class ProjectScanCommand(BaseModel):
    name: str
    command: str


class ProjectScanResult(BaseModel):
    summary: str
    files: list[ProjectScanFile] = Field(default_factory=list)
    detectedStack: list[str] = Field(default_factory=list)
    suggestedFileScope: FileScope = Field(default_factory=FileScope)
    commands: list[ProjectScanCommand] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "0.1.0"
