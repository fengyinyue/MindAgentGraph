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
  if (node.type === "analysis") return value === "codex-code" ? "codex-code" : "native-tools";
  return value === "native-tools" || value === "codex-code" ? value : "claude-code";
}

export function fixedExecutionProvider(engine: CodeExecutionEngine): NodeProvider {
  if (engine === "codex-code") return "local-codex";
  return engine === "claude-code" ? "local-claude" : "deepseek";
}

/** Manual execution and DAG dispatch use the same per-node override precedence. */
export function resolveNodeModel(node: NodeBase, executingCode = false) {
  const settings = useProviderStore.getState();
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
