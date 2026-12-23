import { create } from "zustand";
import type { AgentEvidence } from "@/api/backend";
import type { CodeExecutionEngine, RunRecord } from "@shared/types";

const KEY = "mag.dispatchEvidence.v1";
type Evidence = AgentEvidence & { id: string };
const engines = new Set(["deepseek-harness","codex-code","claude-code","native-tools"]);
const numeric = (v: unknown, max: number) => typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= max ? v : undefined;
function sanitize(v: unknown): Evidence | undefined {
  if (!v || typeof v !== "object") return;
  const r = v as Record<string,unknown>;
  if (typeof r.id !== "string" || r.id.length > 160 || !engines.has(String(r.engine)) || (r.outcome !== "passed" && r.outcome !== "rejected")) return;
  return {
    id: r.id, engine: r.engine as CodeExecutionEngine, outcome: r.outcome,
    durationMs: numeric(r.durationMs,7_200_000),
    inputTokens: numeric(r.inputTokens,100_000_000),
    outputTokens: numeric(r.outputTokens,100_000_000),
    cachedInputTokens: numeric(r.cachedInputTokens,100_000_000),
  };
}
function load(): Evidence[] {
  try {
    const raw = JSON.parse(localStorage.getItem(KEY) ?? "[]") as unknown;
    return Array.isArray(raw) ? raw.map(sanitize).filter((x): x is Evidence => !!x).slice(-120) : [];
  } catch { return []; }
}
function save(evidence: Evidence[]) { try { localStorage.setItem(KEY,JSON.stringify(evidence)); } catch { /* optional local history */ } }
export const useDispatchHistoryStore = create<{
  evidence: Evidence[];
  record: (record: RunRecord, outcome: "passed" | "rejected") => void;
  clear: () => void;
}>((set) => ({
  evidence: load(),
  record: (record,outcome) => set(s => {
    // Store only counters and validation status. No paths, prompts, credentials, diffs or file contents.
    const entry=sanitize({id:record.id,engine:record.executionEngine,outcome,durationMs:record.durationMs,
      inputTokens:record.inputTokens,outputTokens:record.outputTokens,cachedInputTokens:record.cachedInputTokens});
    if (!entry) return s;
    const evidence=[...s.evidence.filter(e=>e.id!==entry.id),entry].slice(-120);
    save(evidence);return {evidence};
  }),
  clear: () => { save([]); set({evidence:[]}); },
}));
