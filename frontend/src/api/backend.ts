import type { ContextMode, DataPort, Graph, ToolTraceItem, NodeProvider, CodeExecutionEngine as SharedCodeExecutionEngine } from "@shared/types";
import type { DagProgress, TokenUsage } from "@/store/monitorStore";

const isTauri = typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;

let cachedPort: number | null = null;

async function getBackendUrl(): Promise<string> {
  if (!isTauri) {
    // 浏览器 dev 模式：从 VITE_BACKEND_PORT 读端口（用户手动跑 backend）
    const envPort = (import.meta as { env?: Record<string, string> }).env?.VITE_BACKEND_PORT;
    return `http://127.0.0.1:${envPort ?? "8765"}`;
  }
  if (cachedPort === null) {
    const { invoke } = await import("@tauri-apps/api/core");
    cachedPort = await invoke<number>("get_backend_port");
  }
  return `http://127.0.0.1:${cachedPort}`;
}

export async function checkHealth(): Promise<boolean> {
  try {
    const url = await getBackendUrl();
    const res = await fetch(`${url}/health`);
    return res.ok;
  } catch {
    return false;
  }
}

export type Provider = NodeProvider;
export type CodeExecutionEngine = SharedCodeExecutionEngine;

export async function planGraph(
  goal: string,
  opts: { provider?: Provider; model?: string; apiKey?: string } = {},
): Promise<Graph> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.apiKey) headers["X-Provider-Key"] = opts.apiKey;
  const res = await fetch(`${url}/plan`, {
    method: "POST",
    headers,
    body: JSON.stringify({ goal, provider: opts.provider, model: opts.model }),
  });
  if (!res.ok) {
    throw new Error(`/plan failed: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

export interface RunNodeInput {
  node: {
    id?: string;
    title: string;
    type: string;
    purpose?: string;
    contextMode?: ContextMode;
    memoryRef?: string;
    systemPrompt?: string;
  };
  userPrompt?: string;
  parentOutputs?: Record<string, string>;
  projectPath?: string | null;
  provider?: Provider;
  model?: string;
  apiKey?: string;
}

export interface RunNodeCallbacks {
  onText: (chunk: string) => void;
  onDone: () => void;
  onError: (message: string) => void;
  onLog?: (entry: { level?: "info" | "warn" | "error"; source?: string; status?: string; message?: string; nodeId?: string; nodeTitle?: string }) => void;
  onUsage?: (usage: Partial<TokenUsage>) => void;
  onProgress?: (progress: Partial<DagProgress>) => void;
  signal?: AbortSignal;
}

/**
 * POST /run/node — consumes SSE response, dispatching events to callbacks.
 * Resolves when the stream ends (done or error). Use opts.signal to cancel.
 */
export async function runNodeStream(
  input: RunNodeInput,
  cb: RunNodeCallbacks,
): Promise<void> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (input.apiKey) headers["X-Provider-Key"] = input.apiKey;
  const res = await fetch(`${url}/run/node`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      node: input.node,
      userPrompt: input.userPrompt,
      parentOutputs: input.parentOutputs,
      projectPath: input.projectPath,
      provider: input.provider,
      model: input.model,
    }),
    signal: cb.signal,
  });
  if (!res.ok || !res.body) {
    cb.onError(`/run/node failed: ${res.status}`);
    return;
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      // Split on the SSE event boundary (blank line).
      let idx;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const event = parseSseEvent(raw);
        if (!event) continue;
        if (event.type === "text") {
          try {
            cb.onText(JSON.parse(event.data));
          } catch {
            cb.onText(event.data);
          }
        } else if (event.type === "done") {
          cb.onDone();
          return;
        } else if (event.type === "error") {
          try {
            cb.onError(JSON.parse(event.data).message ?? event.data);
          } catch {
            cb.onError(event.data);
          }
          return;
        } else if (event.type === "log") {
          cb.onLog?.(parseJson(event.data, { message: event.data }));
        } else if (event.type === "usage") {
          cb.onUsage?.(parseJson(event.data, {}));
        } else if (event.type === "progress") {
          cb.onProgress?.(parseJson(event.data, {}));
        }
      }
    }
    if (!cb.signal?.aborted) cb.onError("Node stream ended before a terminal result.");
  } catch (e) {
    if ((e as Error).name === "AbortError") return;
    cb.onError(e instanceof Error ? e.message : String(e));
  }
}

export interface CodeRunInput {
  node: {
    id?: string;
    title: string;
    type: string;
    purpose?: string;
    contextMode?: ContextMode;
    memoryRef?: string;
    systemPrompt?: string;
  };
  projectDir: string;
  projectPath?: string | null;
  fileScopeAllow?: string[];
  fileScopeDeny?: string[];
  parentOutputs?: Record<string, string>;
  userPrompt?: string;
  provider?: Provider;
  model?: string;
  apiKey?: string;
  runId?: string;
  readOnly?: boolean;
  executionEngine?: CodeExecutionEngine;
}

export interface CodeDiffInfo {
  available: boolean;
  isGitRepo: boolean;
  changedFiles: string[];
  diff: string;
  truncated: boolean;
  warnings: string[];
}

export interface CodeRunCallbacks {
  onText: (chunk: string) => void;
  onFiles: (files: string[]) => void;
  onDiff?: (diff: CodeDiffInfo) => void;
  onDone: () => void;
  onError: (message: string) => void;
  onLog?: RunNodeCallbacks["onLog"];
  onUsage?: RunNodeCallbacks["onUsage"];
  onProgress?: RunNodeCallbacks["onProgress"];
  onToolStart?: (trace: ToolTraceItem) => void;
  onToolResult?: (trace: ToolTraceItem) => void;
  signal?: AbortSignal;
}

export type CodeAnalysisInput = Omit<CodeRunInput, "runId"> & { runId?: string };

export async function runNodeCode(
  input: CodeRunInput,
  cb: CodeRunCallbacks,
): Promise<void> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (input.apiKey) headers["X-Provider-Key"] = input.apiKey;
  const res = await fetch(`${url}/run/node/code`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      node: input.node,
      projectDir: input.projectDir,
      projectPath: input.projectPath,
      fileScopeAllow: input.fileScopeAllow,
      fileScopeDeny: input.fileScopeDeny,
      parentOutputs: input.parentOutputs,
      userPrompt: input.userPrompt,
      provider: input.provider,
      model: input.model,
      runId: input.runId,
      readOnly: input.readOnly,
      executionEngine: input.executionEngine,
    }),
    signal: cb.signal,
  });
  if (!res.ok || !res.body) {
    cb.onError(`/run/node/code failed: ${res.status}`);
    return;
  }
  await consumeCodeSse(res, cb);
}

// Shared SSE consumer for the code-runner wire format
// (text/files/diff/tool_start/tool_result/log/usage/progress/done/error).
// Used by both runNodeCode and replayToolSequence.
async function consumeCodeSse(
  res: Response,
  cb: CodeRunCallbacks,
): Promise<void> {
  const reader = res.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      let idx;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const event = parseSseEvent(raw);
        if (!event) continue;
        if (event.type === "text") {
          try { cb.onText(JSON.parse(event.data)); } catch { cb.onText(event.data); }
        } else if (event.type === "files") {
          try { cb.onFiles(JSON.parse(event.data)); } catch { /* ignore */ }
        } else if (event.type === "diff") {
          cb.onDiff?.(parseJson<CodeDiffInfo>(event.data, {
            available: false,
            isGitRepo: false,
            changedFiles: [],
            diff: "",
            truncated: false,
            warnings: ["Failed to parse diff event."],
          }));
        } else if (event.type === "done") {
          cb.onDone(); return;
        } else if (event.type === "error") {
          try { cb.onError(JSON.parse(event.data).message ?? event.data); } catch { cb.onError(event.data); }
          return;
        } else if (event.type === "log") {
          cb.onLog?.(parseJson(event.data, { message: event.data }));
        } else if (event.type === "usage") {
          cb.onUsage?.(parseJson(event.data, {}));
        } else if (event.type === "progress") {
          cb.onProgress?.(parseJson(event.data, {}));
        } else if (event.type === "tool_start") {
          cb.onToolStart?.(parseJson<ToolTraceItem>(event.data, {
            id: crypto.randomUUID(),
            step: 0,
            tool: "finish",
            status: "running",
            startedAt: new Date().toISOString(),
            input: {},
          }));
        } else if (event.type === "tool_result") {
          cb.onToolResult?.(parseJson<ToolTraceItem>(event.data, {
            id: crypto.randomUUID(),
            step: 0,
            tool: "finish",
            status: "error",
            startedAt: new Date().toISOString(),
            input: {},
            error: "Failed to parse tool result.",
          }));
        }
      }
    }
    if (!cb.signal?.aborted) cb.onError("Execution stream ended before a terminal result.");
  } catch (e) {
    if ((e as Error).name === "AbortError") return;
    cb.onError(e instanceof Error ? e.message : String(e));
  }
}

export interface ToolBinding {
  targetArg: string;
  sourceStepId: string;
  sourceField: string;
}

export interface ToolStep {
  id?: string;
  tool: string;
  input: Record<string, unknown>;
  bindings?: ToolBinding[];
}

export interface ReplayToolSequenceInput {
  projectDir: string;
  fileScopeAllow?: string[];
  fileScopeDeny?: string[];
  steps: ToolStep[];
  runId?: string;
}

// Deterministic replay of a recorded tool sequence (no LLM). Same SSE wire
// format as runNodeCode, so it reuses consumeCodeSse.
export async function replayToolSequence(
  input: ReplayToolSequenceInput,
  cb: CodeRunCallbacks,
): Promise<void> {
  const url = await getBackendUrl();
  const res = await fetch(`${url}/run/tool-sequence`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      projectDir: input.projectDir,
      fileScopeAllow: input.fileScopeAllow,
      fileScopeDeny: input.fileScopeDeny,
      steps: input.steps,
      runId: input.runId,
    }),
    signal: cb.signal,
  });
  if (!res.ok || !res.body) {
    cb.onError(`/run/tool-sequence failed: ${res.status}`);
    return;
  }
  await consumeCodeSse(res, cb);
}

export async function runNodeCodeAnalysis(
  input: CodeAnalysisInput,
  cb: Omit<CodeRunCallbacks, "onFiles" | "onDiff">,
): Promise<void> {
  const url = await getBackendUrl();
  const res = await fetch(`${url}/run/node/code-analysis`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
    signal: cb.signal,
  });
  if (!res.ok || !res.body) {
    cb.onError(`/run/node/code-analysis failed: ${res.status}`);
    return;
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      let idx;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const event = parseSseEvent(raw);
        if (!event) continue;
        if (event.type === "text") {
          try { cb.onText(JSON.parse(event.data)); } catch { cb.onText(event.data); }
        } else if (event.type === "done") {
          cb.onDone(); return;
        } else if (event.type === "error") {
          try { cb.onError(JSON.parse(event.data).message ?? event.data); } catch { cb.onError(event.data); }
          return;
        } else if (event.type === "log") {
          cb.onLog?.(parseJson(event.data, { message: event.data }));
        } else if (event.type === "usage") {
          cb.onUsage?.(parseJson(event.data, {}));
        } else if (event.type === "progress") {
          cb.onProgress?.(parseJson(event.data, {}));
        }
      }
    }
    cb.onDone();
  } catch (e) {
    if ((e as Error).name === "AbortError") return;
    cb.onError(e instanceof Error ? e.message : String(e));
  }
}

export interface ProjectScanResult {
  summary: string;
  files: Array<{ path: string; kind: string; reason?: string }>;
  detectedStack: string[];
  suggestedFileScope: {
    allow: string[];
    deny: string[];
  };
  commands: Array<{ name: string; command: string }>;
  warnings: string[];
}

export interface ProjectScanInput {
  node: RunNodeInput["node"];
  projectDir: string;
  projectPath?: string | null;
  fileScopeAllow?: string[];
  fileScopeDeny?: string[];
  maxFiles?: number;
  maxBytesPerFile?: number;
}

export async function scanProject(input: ProjectScanInput): Promise<ProjectScanResult> {
  const url = await getBackendUrl();
  const res = await fetch(`${url}/project/scan`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new Error(`/project/scan failed: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

export interface ExpandPlanResult {
  nodes: Array<{
    id: string;
    type: string;
    title: string;
    x: number;
    y: number;
    purpose?: string;
    inputs?: DataPort[];
    outputs?: DataPort[];
    parent_id?: string;
  }>;
  links: Array<{
    source: string;
    target: string;
    sourceHandle?: string;
    targetHandle?: string;
    label?: string;
  }>;
}

export interface ExpandNodeSummary {
  id: string;
  type: string;
  title: string;
  purpose?: string;
  hasOutput: boolean;
  outputSummary?: string;
}

export async function expandPlan(
  planText: string,
  opts: {
    graphKind?: "workflow" | "structure";
    expandSubgraphs?: boolean;
    provider?: Provider;
    model?: string;
    apiKey?: string;
    existingNodes?: ExpandNodeSummary[];
    upstreamOutputs?: Record<string, string>;
  } = {},
): Promise<ExpandPlanResult> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.apiKey) headers["X-Provider-Key"] = opts.apiKey;
  const res = await fetch(`${url}/plan/expand`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      plan_text: planText,
      graph_kind: opts.graphKind ?? "workflow",
      expand_subgraphs: opts.expandSubgraphs ?? false,
      existing_nodes: opts.existingNodes ?? [],
      upstream_outputs: opts.upstreamOutputs ?? {},
      provider: opts.provider,
      model: opts.model,
    }),
  });
  if (!res.ok) {
    throw new Error(`/plan/expand failed: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

export async function expandModules(
  analysisText: string,
  opts: {
    provider?: Provider;
    model?: string;
    apiKey?: string;
    existingNodes?: ExpandNodeSummary[];
    upstreamOutputs?: Record<string, string>;
  } = {},
): Promise<ExpandPlanResult> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.apiKey) headers["X-Provider-Key"] = opts.apiKey;
  const res = await fetch(`${url}/code-analysis/expand-modules`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      analysis_text: analysisText,
      existing_nodes: opts.existingNodes ?? [],
      upstream_outputs: opts.upstreamOutputs ?? {},
      provider: opts.provider,
      model: opts.model,
    }),
  });
  if (!res.ok) {
    throw new Error(`/code-analysis/expand-modules failed: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

export interface GraphEditResult {
  reply: string;
  createNodes: Array<{
    clientId?: string;
    type?: string;
    title?: string;
    purpose?: string;
    summary?: string;
    x?: number;
    y?: number;
    data?: Record<string, unknown>;
    metadata?: Record<string, unknown>;
  }>;
  updateNodes: Array<{
    id: string;
    type?: string;
    title?: string;
    purpose?: string;
    summary?: string;
    data?: Record<string, unknown>;
    metadata?: Record<string, unknown>;
  }>;
  deleteNodeIds: string[];
  createLinks: Array<{
    source: string;
    target: string;
    label?: string;
    sourceHandle?: string;
    targetHandle?: string;
  }>;
  deleteLinkIds: string[];
}

export interface ChatHistoryMessage {
  role: "user" | "assistant";
  content: string;
}

export async function editGraphWithChat(
  message: string,
  opts: {
    history?: ChatHistoryMessage[];
    graph: Graph;
    activeParentId?: string | null;
    provider?: Provider;
    model?: string;
    apiKey?: string;
  },
): Promise<GraphEditResult> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.apiKey) headers["X-Provider-Key"] = opts.apiKey;
  const res = await fetch(`${url}/chat/graph-edit`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      message,
      history: opts.history ?? [],
      graph: opts.graph,
      activeParentId: opts.activeParentId ?? null,
      provider: opts.provider,
      model: opts.model,
    }),
  });
  if (!res.ok) {
    throw new Error(`/chat/graph-edit failed: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

export async function editGraphWithChatStream(
  message: string,
  opts: {
    history?: ChatHistoryMessage[];
    graph: Graph;
    activeParentId?: string | null;
    provider?: Provider;
    model?: string;
    apiKey?: string;
    onText: (chunk: string) => void;
    onPatch: (patch: GraphEditResult) => void;
    signal?: AbortSignal;
  },
): Promise<void> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.apiKey) headers["X-Provider-Key"] = opts.apiKey;
  const res = await fetch(`${url}/chat/graph-edit/stream`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      message,
      history: opts.history ?? [],
      graph: opts.graph,
      activeParentId: opts.activeParentId ?? null,
      provider: opts.provider,
      model: opts.model,
    }),
    signal: opts.signal,
  });
  if (!res.ok || !res.body) {
    throw new Error(`/chat/graph-edit/stream failed: ${res.status} ${await res.text()}`);
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let idx;
    while ((idx = buffer.indexOf("\n\n")) !== -1) {
      const raw = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const event = parseSseEvent(raw);
      if (!event) continue;
      if (event.type === "text") {
        try {
          opts.onText(JSON.parse(event.data));
        } catch {
          opts.onText(event.data);
        }
      } else if (event.type === "patch") {
        opts.onPatch(parseJson<GraphEditResult>(event.data, {
          reply: "",
          createNodes: [],
          updateNodes: [],
          deleteNodeIds: [],
          createLinks: [],
          deleteLinkIds: [],
        }));
      } else if (event.type === "error") {
        const data = parseJson<{ message?: string }>(event.data, {});
        throw new Error(data.message ?? event.data);
      } else if (event.type === "done") {
        return;
      }
    }
  }
}

export async function cancelCodeRun(runId: string): Promise<boolean> {
  const url = await getBackendUrl();
  const res = await fetch(`${url}/run/node/code/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ runId }),
  });
  if (!res.ok) return false;
  const data = await res.json() as { cancelled?: boolean };
  return data.cancelled === true;
}

export interface AgentCapability {
  id: CodeExecutionEngine;
  label: string;
  provider: Provider;
  roles: ("analysis" | "code" | "review")[];
  supportsResume: boolean;
  modelSelection: string;
  auth: string;
  available: boolean;
  authVerified: boolean;
  requiresApiKey: boolean;
}

export interface AgentEvidence {
  engine: CodeExecutionEngine;
  outcome: "passed" | "rejected";
  durationMs?: number;
  inputTokens?: number;
  outputTokens?: number;
  cachedInputTokens?: number;
}

export interface AgentRate { inputPerMillion: number; outputPerMillion: number }

export interface BenchmarkTrial {
  pairId: string; caseId: string; engine: CodeExecutionEngine;
  mode: "live-cli"|"fixture"; outcome: "passed"|"rejected"|"inconclusive";
  durationMs: number; inputTokens?: number|null; outputTokens?: number|null;
}
export interface DispatchPolicy {
  engines: CodeExecutionEngine[];
  maxAgentAttempts: number;
  strategy?: "priority" | "validated" | "paired";
  benchmarks?: BenchmarkTrial[];
  queueWallSeconds?: number;
  parallelWorkers?: number;
  parallelDistribution?: "spread" | "ranked";
  history?: AgentEvidence[];
  rates?: Partial<Record<CodeExecutionEngine, AgentRate>>;
}

export interface AgentMetrics {
  attempt: number;
  executionEngine?: string | null;
  routingReason?: string | null;
  durationMs: number;
  usageEvents: number;
  inputTokens?: number;
  outputTokens?: number;
  cachedInputTokens?: number;
}

export async function getAgentCapabilities(): Promise<AgentCapability[]> {
  const url = await getBackendUrl();
  const res = await fetch(`${url}/agents/capabilities`);
  if (!res.ok) throw new Error(`Agent registry HTTP ${res.status}`);
  return ((await res.json()) as { agents: AgentCapability[] }).agents;
}

export interface AgentPlanInput {
  projectDir: string;
  goal: string;
  plannerEngine: CodeExecutionEngine;
  allowedFiles: string[];
  testCommands: string[];
  finalTestId: number;
  maxModules: number;
  maxReviewRetries: number;
}

export interface AgentPlanResult {
  graph: Graph;
  engine: CodeExecutionEngine;
  durationMs: number;
  usage?: { events: number; inputTokens: number; outputTokens: number } | null;
  plan: {
    summary: string;
    modules: { id: string; title: string; objective: string; acceptance: string; dependsOn: string[]; fileIds: number[]; testId: number }[];
  };
}

export async function createAgentPlan(input: AgentPlanInput, apiKey?: string): Promise<AgentPlanResult> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (apiKey && (input.plannerEngine === "deepseek-harness" || input.plannerEngine === "native-tools")) headers["X-Provider-Key"] = apiKey;
  const res = await fetch(`${url}/agents/plan`, { method: "POST", headers, body: JSON.stringify(input) });
  if (!res.ok) {
    const body = await res.json().catch(() => ({})) as { detail?: unknown };
    const message = typeof body.detail === "string" ? body.detail : `Planning HTTP ${res.status}`;
    throw new Error(apiKey ? message.split(apiKey).join("[redacted]") : message);
  }
  return await res.json() as AgentPlanResult;
}

export interface RunDagInput {
  graph: Graph;
  projectPath?: string | null;
  projectDir?: string | null;
  provider?: Provider;
  model?: string;
  /** Request-only credentials. Never part of graph data or node history. */
  providerKeys?: Partial<Record<Provider, string>>;
  apiKey?: string;
  allowCode?: boolean;
  rootNodeId?: string;
  dispatchPolicy?: DispatchPolicy;
}

export interface DagNodeProgress extends Omit<DagProgress, "runId"> {
  runId?: string;
  output?: string;
}

export interface WorkspaceRun {
  status: "preflight" | "preparing" | "running" | "validating" | "awaiting_review" | "ready" | "failed" | "conflict" | "paused" | "cancelled" | "cancel_requested";
  runId?: string;
  runDir?: string;
  integrationDir?: string;
  manifest?: string;
  baseCommit?: string;
  integrationCommit?: string;
  patch?: string;
  sourceUnchanged?: boolean;
  finalTestPassed?: boolean;
  integrationClean?: boolean;
  agentAttempts: number;
  error?: string;
  conflicts?: string[];
  modules: { id: string; title: string; status: string; dependsOn: string[]; workDir?: string; baseCommit?: string; commit?: string; integratedCommit?: string; assignedEngine?: string; writerEngine?: string; files?: string[]; conflicts?: string[]; error?: string }[];
}

export interface DurableJob {
  id: string;
  status: "queued"|"running"|"cancel_requested"|"awaiting_review"|"ready"|"failed"|"conflict"|"cancelled"|"interrupted"|"paused"|"rejected";
  createdAt: number;
  updatedAt: number;
  baseCommit: string;
  engines: CodeExecutionEngine[];
  modulesCount: number;
  maxAgentAttempts: number;
  retryOf?: string | null;
  note?: string;
  workspace?: WorkspaceRun;
}
async function queueRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch((await getBackendUrl()) + "/agents/queue" + path, init);
  if (!res.ok) {
    const data = await res.json().catch(()=>({})) as {detail?:unknown};
    throw new Error(typeof data.detail==="string"?data.detail:"Queue HTTP "+res.status);
  }
  return await res.json() as T;
}
export async function listDurableJobs(projectDir: string): Promise<DurableJob[]> {
  return (await queueRequest<{jobs:DurableJob[]}>("?"+new URLSearchParams({projectDir}))).jobs;
}
export async function enqueueDurableJob(req: RunDagInput, retryOf?:string): Promise<DurableJob> {
  return queueRequest<DurableJob>(retryOf?"?"+new URLSearchParams({retryOf}):"",{
    method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({...req,allowCode:true,apiKey:undefined}),
  });
}
export async function cancelDurableJob(projectDir:string,id:string): Promise<DurableJob> {
  return queueRequest<DurableJob>("/"+encodeURIComponent(id)+"/cancel?"+new URLSearchParams({projectDir}),{method:"POST"});
}
export async function reviewDurableJob(projectDir:string,id:string,approve:boolean): Promise<DurableJob> {
  return queueRequest<DurableJob>("/"+encodeURIComponent(id)+"/decision?"+new URLSearchParams({projectDir,approve:String(approve),confirmed:"true"}),{method:"POST"});
}

export interface DagTerminal {
  results?: Record<string, string>;
  pausedAt?: string;
  failedAt?: string;
  agentAttempts?: number;
  workspace?: WorkspaceRun;
}

export interface RunDagCallbacks {
  onText: (nodeId: string, chunk: string) => void;
  onProgress: (progress: DagNodeProgress) => void;
  onLog: (entry: { level?: "info" | "warn" | "error"; source?: string; status?: string; message?: string; nodeId?: string; nodeTitle?: string }) => void;
  onFiles?: (nodeId: string, files: string[]) => void;
  onDiff?: (nodeId: string, diff: CodeDiffInfo) => void;
  onToolStart?: (nodeId: string, trace: ToolTraceItem) => void;
  onToolResult?: (nodeId: string, trace: ToolTraceItem) => void;
  onUsage?: (nodeId: string, usage: Partial<TokenUsage>) => void;
  onMetrics?: (nodeId: string, metrics: AgentMetrics) => void;
  onValidation?: (nodeId: string, attempt: number, outcome: "passed" | "rejected") => void;
  onWorkspace?: (workspace: WorkspaceRun) => void;
  onDone: (result: DagTerminal) => void;
  onError: (message: string, nodeId?: string) => void;
  signal?: AbortSignal;
}

export async function runDagStream(input: RunDagInput, cb: RunDagCallbacks): Promise<void> {
  const url = await getBackendUrl();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (input.apiKey) headers["X-Provider-Key"] = input.apiKey;
  // Do not forward a raw provider error containing a configured credential to logs/history.
  const keys = [input.apiKey, ...Object.values(input.providerKeys ?? {})]
    .filter((key): key is string => typeof key === "string" && key.length > 0);
  const redact = (text: string) => keys.reduce((value, key) => value.split(key).join("[redacted]"), text);
  let terminal = false;
  let reader: ReadableStreamDefaultReader<string> | undefined;
  try {
    const res = await fetch(`${url}/run/dag`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        graph: input.graph,
        projectPath: input.projectPath,
        projectDir: input.projectDir,
        provider: input.provider,
        model: input.model,
        providerKeys: input.providerKeys ?? {},
        allowCode: input.allowCode ?? false,
        rootNodeId: input.rootNodeId ?? null,
        dispatchPolicy: input.dispatchPolicy ?? null,
      }),
      signal: cb.signal,
    });
    if (!res.ok || !res.body) {
      cb.onError(`/run/dag failed: ${res.status}`);
      return;
    }
    reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    while (!terminal) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      // Accept SSE streams emitted using either LF or CRLF framing.
      buffer = buffer.replace(/\r\n/g, "\n");
      let idx: number;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const event = parseSseEvent(raw);
        if (!event) continue;
        // Decode and scrub values rather than editing JSON syntax. Keep event shape intact.
        let safeData: string;
        try {
          safeData = JSON.stringify(JSON.parse(event.data), (_key, value: unknown) =>
            typeof value === "string" ? redact(value) : value,
          );
        } catch {
          safeData = redact(event.data);
        }
        if (event.type === "text") {
          const data = parseJson<{ nodeId?: string; chunk?: string }>(safeData, {});
          if (data.nodeId && typeof data.chunk === "string") cb.onText(data.nodeId, data.chunk);
        } else if (event.type === "progress") {
          const data = parseJson<DagNodeProgress | null>(safeData, null);
          if (data?.nodeId && data.status) cb.onProgress(data);
        } else if (event.type === "log") {
          cb.onLog(parseJson(safeData, { message: safeData }));
        } else if (["files", "diff", "tool_start", "tool_result", "usage"].includes(event.type)) {
          const data = parseJson<Record<string, unknown>>(safeData, {});
          const nodeId = typeof data.nodeId === "string" ? data.nodeId : undefined;
          if (!nodeId) continue;
          const { nodeId: _nodeId, ...flat } = data;
          const payload = data.payload && typeof data.payload === "object"
            ? data.payload as Record<string, unknown> : flat;
          if (event.type === "files") {
            const files = Array.isArray(payload.files) ? payload.files : Array.isArray(payload) ? payload : [];
            cb.onFiles?.(nodeId, files.filter((file): file is string => typeof file === "string"));
          } else if (event.type === "diff") {
            cb.onDiff?.(nodeId, payload as unknown as CodeDiffInfo);
          } else if (event.type === "tool_start" || event.type === "tool_result") {
            const trace = payload as unknown as ToolTraceItem;
            if (typeof trace.id !== "string" || typeof trace.tool !== "string") continue;
            trace.startedAt ||= new Date().toISOString();
            if (event.type === "tool_result") trace.finishedAt ||= new Date().toISOString();
            if (event.type === "tool_start") cb.onToolStart?.(nodeId, trace);
            else cb.onToolResult?.(nodeId, trace);
          } else {
            cb.onUsage?.(nodeId, payload as Partial<TokenUsage>);
          }
        } else if (event.type === "metrics") {
          const data = parseJson<(AgentMetrics & { nodeId?: string }) | null>(safeData, null);
          if (data?.nodeId) cb.onMetrics?.(data.nodeId, data);
        } else if (event.type === "validation") {
          const data = parseJson<{ nodeId?: string; attempt?: number; outcome?: "passed" | "rejected" }>(safeData,{});
          if (data.nodeId && typeof data.attempt === "number" && (data.outcome === "passed" || data.outcome === "rejected"))
            cb.onValidation?.(data.nodeId,data.attempt,data.outcome);
        } else if (event.type === "workspace") {
          const data = parseJson<WorkspaceRun | null>(safeData,null);
          if (data?.status && Array.isArray(data.modules)) cb.onWorkspace?.(data);
        } else if (event.type === "done") {
          terminal = true;
          cb.onDone(parseJson<DagTerminal>(safeData, {}));
          return;
        } else if (event.type === "error") {
          terminal = true;
          const data = parseJson<{ message?: string; nodeId?: string }>(safeData, { message: safeData });
          cb.onError(data.message ?? safeData, data.nodeId);
          return;
        }
      }
    }
    if (!terminal && !cb.signal?.aborted) cb.onError("DAG stream ended before a terminal result.");
  } catch (e) {
    if ((e as Error).name === "AbortError" || cb.signal?.aborted) return;
    cb.onError(redact(e instanceof Error ? e.message : String(e)));
  } finally {
    // An explicit terminal event may arrive before the HTTP response itself closes.
    // Release reader resources without cancelling successful completed execution.
    if (reader) {
      if (terminal || cb.signal?.aborted) void reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }
}

function parseSseEvent(raw: string): { type: string; data: string } | null {
  let type = "message";
  const dataLines: string[] = [];
  for (const line of raw.split(/\r?\n/)) {
    if (line.startsWith("event:")) type = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
  }
  if (dataLines.length === 0) return null;
  return { type, data: dataLines.join("\n") };
}

function parseJson<T>(raw: string, fallback: T): T {
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}
