import type { CodeExecutionEngine, Edge, NodeBase, NodeProvider } from "@shared/types";
import { useProviderStore } from "@/store/providerStore";

export const NODE_PROVIDERS: { value: NodeProvider; label: string }[] = [
  { value: "anthropic", label: "Anthropic API" },
  { value: "deepseek", label: "DeepSeek API" },
  { value: "openai", label: "OpenAI API" },
  { value: "local-claude", label: "Local Claude" },
  { value: "local-codex", label: "Local Codex" },
];

export function isProvider(value: unknown): value is NodeProvider {
  return NODE_PROVIDERS.some((item) => item.value === value);
}

/** Legacy execution nodes default to Claude Code; Analysis defaults to read-only Native Tools. */
export function codeExecutionEngine(node: NodeBase): CodeExecutionEngine {
  const value = node.data?.executionEngine;
  if (node.type === "analysis") return value === "codex-code" || value === "deepseek-harness" ? value : "native-tools";
  return value === "native-tools" || value === "codex-code" || value === "deepseek-harness" ? value : "claude-code";
}

export function fixedExecutionProvider(engine: CodeExecutionEngine): NodeProvider {
  if (engine === "codex-code") return "local-codex";
  return engine === "claude-code" ? "local-claude" : "deepseek";
}

export function isHarnessReview(node: NodeBase) {
  return (node.type === "task" || node.type === "prompt") &&
    !!node.data?.reviewTargetNodeId && node.data?.reviewEngine === "deepseek-harness";
}

/** Manual execution and DAG dispatch use the same per-node override precedence. */
export function resolveNodeModel(node: NodeBase, executingCode = false) {
  const settings = useProviderStore.getState();
  const harness = executingCode ? codeExecutionEngine(node) === "deepseek-harness" : isHarnessReview(node);
  // Let the installed DSH headless profile own model selection. Do not inherit the cloud default.
  if (harness) return { provider: "deepseek" as const, model: undefined };
  const provider = executingCode
    ? fixedExecutionProvider(codeExecutionEngine(node))
    : isProvider(node.data?.provider) ? node.data.provider : settings.provider;
  const configuredModel = typeof node.data?.model === "string" ? node.data.model.trim() : "";
  return { provider, model: configuredModel || settings.getModel(provider) || undefined };
}

export function upstreamNodeIds(links: Edge[], nodeId: string): Set<string> {
  const result = new Set<string>();
  const queue = [nodeId];
  while (queue.length) {
    const id = queue.pop()!;
    for (const link of links) {
      if (link.target !== id || result.has(link.source) || link.source === nodeId) continue;
      result.add(link.source);
      queue.push(link.source);
    }
  }
  return result;
}
