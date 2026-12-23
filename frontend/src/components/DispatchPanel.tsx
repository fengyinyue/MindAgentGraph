import { useEffect, useState } from "react";
import { getAgentCapabilities, type AgentCapability, type DispatchPolicy } from "@/api/backend";
import { useGraphStore } from "@/store/graphStore";
import { useKeyStore } from "@/store/keyStore";
import type { CodeExecutionEngine, Graph, NodeBase } from "@shared/types";

const TESTS = ["python -m pytest", "uv run pytest", "npm test", "npm run test", "npm run build", "tsc --noEmit"];
const order: CodeExecutionEngine[] = ["deepseek-harness", "codex-code", "claude-code", "native-tools"];

export function repairGraph(goal: string, allow: string[], test: string, retries: number): Graph {
  const nodes: NodeBase[] = [];
  const make = (type: NodeBase["type"], title: string, purpose: string, extra: Record<string, unknown> = {}) => {
    const id = crypto.randomUUID();
    nodes.push({
      id, type, title, purpose, position: { x: nodes.length * 330, y: 120 },
      contextMode: "inherit", fileScope: { allow: type === "code" ? allow : [], deny: type === "code" ? ["test_*.py", "**/test_*.py", "tests/**", "**/tests/**", "**/*.test.*", "**/*.spec.*", "pytest.ini", "conftest.py", "**/conftest.py"] : [] },
      toolPolicy: { tools: [], deny: [] }, data: { purpose, ...extra }, runHistory: [],
    });
    return id;
  };
  make("asset", "任务目标", goal, { output: goal });
  make("analysis", "只读分析", "检查工程、目标和现有测试，定位原因并设计可验证的最小修复；不修改文件。");
  const writer = make("code", "Agent 实施", "根据上游分析完成实际修改；遵守 FileScope，不修改测试以掩盖失败，不提交 Git。");
  make("test", "确定性测试", "运行选定的实际测试命令，记录退出码。", { testCommand: test, timeoutSeconds: 120 });
  make("task", "独立审核", "审查实际差异和测试证据，拒绝不合规修改；只返回严格 JSON。", {
    reviewTargetNodeId: writer, maxReviewRetries: retries,
    reviewEngine: "deepseek-harness", provider: "deepseek",
  });
  nodes[1].data.executionEngine = "deepseek-harness";
  nodes[2].data.executionEngine = "deepseek-harness";
  const links = nodes.slice(1).map((n, i) => ({ id: crypto.randomUUID(), source: nodes[i].id, target: n.id }));
  return { nodes, links };
}

export default function DispatchPanel({ onClose, onRun }: {
  onClose: () => void;
  onRun: (policy: DispatchPolicy) => void;
}) {
  const [agents, setAgents] = useState<AgentCapability[]>([]);
  const [priority, setPriority] = useState(order);
  const [selected, setSelected] = useState<CodeExecutionEngine[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [budget, setBudget] = useState(12);
  const [goal, setGoal] = useState("");
  const [scope, setScope] = useState("");
  const [test, setTest] = useState(TESTS[0]);
  const [retries, setRetries] = useState(1);
  const nodes = useGraphStore(s => s.nodes);
  const projectDir = useGraphStore(s => s.projectDir);
  const keyConfigured = !!useKeyStore(s => s.keys.deepseek);
  const records = nodes.flatMap(n => n.runHistory ?? []);
  const refresh = () => {
    setLoading(true);
    setError("");
    getAgentCapabilities().then(setAgents).catch(e => setError(String(e))).finally(() => setLoading(false));
  };
  useEffect(refresh, []);
  const eligible = (a: AgentCapability) => a.available || (a.requiresApiKey && keyConfigured);
  const checked = priority.filter(id => selected.includes(id));
  const approvedAgents = agents.filter(a => checked.includes(a.id) && eligible(a));
  const covers = ["analysis", "code", "review"].every(role => approvedAgents.some(a => a.roles.includes(role as AgentCapability["roles"][number])));
  const paths = scope.split(/[\n,]/).map(p => p.trim()).filter(Boolean);
  const stats = (id: CodeExecutionEngine) => {
    const r = records.filter(x => x.executionEngine === id && x.status !== "running");
    const durations = r.filter(x => typeof x.durationMs === "number");
    const usage = r.filter(x => (x.usageEvents ?? 0) > 0);
    const totals = (field: "inputTokens" | "outputTokens") => usage.reduce((sum, x) => sum + (x[field] ?? 0), 0);
    return r.length > 0 ? `${r.filter(x => x.status === "done").length}/${r.length} 完成 · ${durations.length ? (durations.reduce((n, x) => n + (x.durationMs ?? 0), 0) / durations.length / 1000).toFixed(1) + "s/次" : "耗时未知"} · ${usage.length ? `${totals("inputTokens")} in / ${totals("outputTokens")} out (${usage.length}/${r.length} 有上报)` : "用量未上报"}` : "本图暂无记录";
  };
  const move = (id: CodeExecutionEngine, d: number) => {
    const i = priority.indexOf(id), j = i + d;
    if (j < 0 || j >= priority.length) return;
    const copy = [...priority];
    [copy[i], copy[j]] = [copy[j], copy[i]];
    setPriority(copy);
  };
  const build = () => {
    const state = useGraphStore.getState();
    if (state.nodes.length && !window.confirm("新建智能修复图会替换当前画布，尚未保存的改动将丢失。继续？")) return;
    if (!goal.trim() || paths.length === 0) return;
    state.setProjectPath(null);
    state.setProjectMeta(null);
    state.setGraph(repairGraph(goal.trim(), paths, test, retries));
  };
  return (
    <div className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4" onClick={onClose}>
      <section role="dialog" aria-modal="true" aria-label="智能调度" className="w-full max-w-3xl max-h-[92vh] overflow-y-auto bg-panel border border-zinc-700 rounded-xl p-5 shadow-2xl text-sm text-zinc-200" onClick={e=>e.stopPropagation()}>
        <header className="flex items-center justify-between mb-3">
          <div><h2 className="text-lg font-semibold">智能调度 · Agent Registry</h2><p className="text-xs text-zinc-400">选择本次可用的引擎并指定优先级；不更改原节点配置。</p></div>
          <button className="mag-button" onClick={onClose} aria-label="关闭">×</button>
        </header>
        <div className="flex items-center gap-3 mb-2"><button className="mag-button" onClick={refresh} disabled={loading}>重新检测</button><span className="text-xs text-zinc-500">可用仅代表 CLI 已发现或 API Key 已配置，不保证登录和额度。</span></div>
        {error && <p className="text-red-300">{error}</p>}
        {loading && <p className="text-zinc-400">检测本机执行器…</p>}
        <div className="space-y-2">
          {priority.map((id, i) => {
            const a = agents.find(x => x.id === id);
            if (!a) return null;
            return <div key={id} className="flex items-start gap-3 border border-zinc-700/70 rounded-lg p-3">
              <input aria-label={`授权 ${a.label}`} type="checkbox" checked={selected.includes(id)} disabled={!eligible(a)} onChange={e => setSelected(prev=>e.target.checked ? [...prev,id] : prev.filter(x=>x!==id))} className="mt-1"/>
              <div className="flex-1 min-w-0"><div className="flex flex-wrap gap-2 items-center"><strong>{a.label}</strong><span className={eligible(a)?"text-emerald-400 text-xs":"text-amber-400 text-xs"}>{eligible(a)?"已发现 / 凭据待验证":"未检测到"}</span><span className="text-xs text-zinc-400">优先级 {i+1}</span></div>
                <div className="text-xs text-zinc-400 mt-1">{a.roles.join(" / ")} · {a.supportsResume ? "支持同引擎续跑" : "全新会话"} · {a.modelSelection}</div>
                <div className="text-xs text-zinc-500 mt-1">{stats(id)} · {a.auth}</div>
              </div>
              <button className="mag-button" aria-label={`提高 ${a.label} 优先级`} disabled={i===0} onClick={()=>move(id,-1)}>↑</button>
              <button className="mag-button" aria-label={`降低 ${a.label} 优先级`} disabled={i===priority.length-1} onClick={()=>move(id,1)}>↓</button>
            </div>;
          })}
        </div>
        <div className="my-4 border-t border-zinc-700 pt-3">
          <label className="flex items-center gap-3">本次 Agent 节点启动预算 <input aria-label="Agent 启动预算" className="mag-input w-20" type="number" min={1} max={100} value={budget} onChange={e=>setBudget(Number(e.target.value))}/></label>
          <p className="text-xs text-zinc-400 mt-2">覆盖分析、实施、独立审核；审核不通过时按顺序升级，下一个引擎不会继承之前的 Session ID。其他文本节点仍用原有 Provider。预算限制启动次数，不是 Token 或金额硬上限。</p>
          {checked.length > 0 && !covers && <p className="text-amber-300 text-xs mt-2">当前选择缺少分析、实施或审核能力，完整修复流程不可运行。</p>}
          <button className="mag-button mag-button-primary mt-3" disabled={!covers || !nodes.length || !projectDir || !Number.isInteger(budget) || budget<1 || budget>100 || loading} onClick={()=>onRun({engines:checked,maxAgentAttempts:budget})}>运行智能调度</button>
          {!projectDir && <span className="ml-2 text-xs text-amber-300">请先设置 Project Dir</span>}
        </div>
        <details className="border-t border-zinc-700 pt-3">
          <summary className="cursor-pointer text-accent font-medium">从需求创建修复工作流</summary>
          <p className="text-xs text-zinc-400 mt-2">自动生成需求 → 只读分析 → 执行 → 真实测试 → 独立审核五节点。先生成、检查，再按上方按钮启动。</p>
          <label className="block mt-3">任务目标<textarea className="mag-input w-full mt-1" rows={3} value={goal} onChange={e=>setGoal(e.target.value)} placeholder="修复山地道路算法在陡坡上穿越的问题"/></label>
          <label className="block mt-2">允许修改的文件或 glob<textarea className="mag-input w-full mt-1" rows={2} value={scope} onChange={e=>setScope(e.target.value)} placeholder="terrain_route.py（逗号或换行分隔）"/></label>
          <label className="block mt-2">实际测试<select className="mag-input ml-2" value={test} onChange={e=>setTest(e.target.value)}>{TESTS.map(t=><option key={t}>{t}</option>)}</select></label>
          <label className="block mt-2">最大返工次数<select className="mag-input ml-2" value={retries} onChange={e=>setRetries(Number(e.target.value))}>{[0,1,2,3].map(n=><option key={n} value={n}>{n}</option>)}</select></label>
          <button className="mag-button mag-button-primary mt-3" disabled={!goal.trim() || paths.length===0} onClick={build}>生成五节点工作流</button>
        </details>
      </section>
    </div>
  );
}
