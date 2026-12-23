export type NodeType =
  | "prompt"
  | "planning"
  | "subgraph"
  | "subgraph_input"
  | "subgraph_output"
  | "memory"
  | "filescope"
  | "analysis"
  | "code"
  | "api"
  | "asset"
  | "agent"
  | "test"
  | "task"
  | "tool"
  | "semantic";

export const NODE_TYPES: NodeType[] = [
  "prompt", "planning", "subgraph", "memory", "filescope",
  "analysis", "code", "api", "asset", "agent", "test", "task", "tool", "semantic",
];

// Workflow layer: top-level nodes should be reusable AI engineering operators,
// not only Agent calls. Keep the broader design vocabulary inside containers.
export const EXECUTION_LAYER_TYPES: NodeType[] = [
  "prompt",
  "analysis",
  "planning",
  "filescope",
  "code",
  "test",
  "task",
];

/** A node whose own type makes it a design container (drill-in = design layer). */
export function isDesignContainer(type: NodeType | null | undefined): boolean {
  return type === "planning" || type === "subgraph";
}

/** Node types creatable in the given layer, decided by the active container's type. */
export function allowedNodeTypes(containerType: NodeType | null | undefined): NodeType[] {
  return isDesignContainer(containerType) ? NODE_TYPES : EXECUTION_LAYER_TYPES;
}

export type ContextMode = "inherit" | "explicit" | "isolated";
export type NodeProvider = "anthropic" | "deepseek" | "openai" | "local-claude" | "local-codex";
export type CodeExecutionEngine = "native-tools" | "claude-code" | "codex-code" | "deepseek-harness";

/** Persist only non-secret configuration in .mag files. API keys never belong here. */
export interface NodeExecutionData extends Record<string, unknown> {
  executionEngine?: CodeExecutionEngine;
  provider?: NodeProvider;
  model?: string;
  /** A separate read-only Harness reviewer; undefined uses the node provider. */
  reviewEngine?: "deepseek-harness";
  reviewTargetNodeId?: string;
  maxReviewRetries?: number;
}

export type DataPortType =
  | "spline"
  | "point"
  | "polygon"
  | "bounds"
  | "graph"
  | "debug"
  | "asset"
  | "unknown";

export interface DataPort {
  id: string;
  name: string;
  type: DataPortType;
}

export interface Position {
  x: number;
  y: number;
}

export interface FileScope {
  allow: string[];
  deny: string[];
}

export interface ToolPolicy {
  tools: string[];
  deny: string[];
}

export interface ToolTraceItem {
  id: string;
  step: number;
  tool: string;
  status: "running" | "done" | "error";
  startedAt: string;
  finishedAt?: string;
  input: Record<string, unknown>;
  outputSummary?: string;
  output?: unknown;
  error?: string;
  affectedFiles?: string[];
}

export interface RunRecord {
  id: string;
  startedAt: string;
  finishedAt?: string;
  status: "running" | "done" | "error" | "cancelled";
  provider?: string;
  model?: string;
  inputTokens?: number;
  outputTokens?: number;
  executionEngine?: string;
  routingReason?: string;
  durationMs?: number;
  usageEvents?: number;
  cachedInputTokens?: number;
  validationOutcome?: "passed" | "rejected";
  /** 1-based attempt in a DAG run; a review retry is a separate record. */
  attempt?: number;
  dagRunId?: string;
  error?: string;
  changedFiles?: string[];
  diff?: string;
  diffTruncated?: boolean;
  diffWarnings?: string[];
  toolTrace?: ToolTraceItem[];
}

export interface NodeBase {
  id: string;
  type: NodeType;
  title: string;
  position: Position;
  contextMode: ContextMode;
  fileScope: FileScope;
  toolPolicy: ToolPolicy;
  memoryRef?: string;
  systemPrompt?: string;
  parentId?: string;
  data: Record<string, unknown>;
  summary?: string;
  purpose?: string;
  output?: string;
  runHistory?: RunRecord[];
  resourceRefs?: string[];
  metadata?: Record<string, unknown>;
}

export interface Edge {
  id: string;
  source: string;
  sourceHandle?: string;
  target: string;
  targetHandle?: string;
  label?: string;
  channel?: {
    from: string;
    to: string;
  };
}

export interface Graph {
  nodes: NodeBase[];
  links: Edge[];
  metadata?: Record<string, unknown>;
}

export interface ProjectMeta {
  name: string;
  version: string;
  rootGraph: string;
  description?: string;
  createdAt: string;
  updatedAt: string;
}
