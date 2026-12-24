import { useEffect, useRef, useState } from "react";
import { createAgentPlan, getAgentCapabilities, type AgentCapability, type DispatchPolicy, type AgentPlanInput, type AgentPlanResult, type AgentRate, type BenchmarkTrial } from "@/api/backend";
import DurableQueuePanel from "@/components/DurableQueuePanel";
import { useGraphStore } from "@/store/graphStore";
import { useKeyStore } from "@/store/keyStore";
import { useDispatchHistoryStore } from "@/store/dispatchHistoryStore";
import { useMonitorStore } from "@/store/monitorStore";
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
  const [parallelWorkers,setParallelWorkers]=useState(0);
  const [parallelDistribution,setParallelDistribution]=useState<"spread"|"ranked">("spread");
  const workspace=useMonitorStore(s=>s.workspaceRun);
  const [strategy, setStrategy] = useState<"priority" | "validated" | "paired">("priority")
  const [benchmarks,setBenchmarks]=useState<BenchmarkTrial[]>([]);
  const [benchmarkError,setBenchmarkError]=useState("");
  const [wallSeconds,setWallSeconds]=useState(0);
  const [rateDrafts, setRateDrafts] = useState<Partial<Record<CodeExecutionEngine,{input:string;output:string}>>>({});
  const [planner, setPlanner] = useState<CodeExecutionEngine>("deepseek-harness");
  const [approvedTests, setApprovedTests] = useState("python -m pytest");
  const [moduleLimit,setModuleLimit] = useState(4);
  const [planning,setPlanning] = useState(false);
  const [planError,setPlanError] = useState("");
  const [planned,setPlanned] = useState<{input: AgentPlanInput; result:AgentPlanResult} | null>(null);
  const previewRef=useRef<HTMLDivElement>(null);
  useEffect(()=>{if(planned)previewRef.current?.scrollIntoView({block:"nearest"});},[planned]);
  const evidence=useDispatchHistoryStore(s=>s.evidence);
  const clearEvidence=useDispatchHistoryStore(s=>s.clear);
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
  const plannerOptions = approvedAgents.filter(a=>a.roles.includes("analysis")&&a.roles.includes("review"));
  const planningTests = approvedTests.split("\n").map(s=>s.trim()).filter(Boolean);
  const activePlanner = plannerOptions.some(a=>a.id===planner) ? planner : plannerOptions[0]?.id;
  const rates: Partial<Record<CodeExecutionEngine,AgentRate>> = {};
  for(const id of checked){
    const d=rateDrafts[id];
    if(d && d.input.trim()!=="" && d.output.trim()!=="" && [Number(d.input),Number(d.output)].every(v=>Number.isFinite(v)&&v>=0&&v<=10000))
      rates[id]={inputPerMillion:Number(d.input),outputPerMillion:Number(d.output)};
  }
  const loadBenchmark=async(file:File)=>{
    setBenchmarkError("");
    try{
      if(file.size>1000000)throw new Error("报告不得超过 1 MB");
      const data=JSON.parse(await file.text()) as {schema?:unknown;trials?:unknown};
      if(data.schema!=="mag-benchmark-v1"||!Array.isArray(data.trials)||data.trials.length>240)throw new Error("无效的 benchmark-v1 报告");
      const parsed:BenchmarkTrial[]=data.trials.map((row:Record<string,unknown>)=>{
        if(!row||!order.includes(row.engine as CodeExecutionEngine)||!["live-cli","fixture"].includes(String(row.mode))||
          !["passed","rejected","inconclusive"].includes(String(row.outcome))||!(/^[a-f0-9]{64}$/.test(String(row.caseId)))||
          !(/^[a-f0-9]{64}$/.test(String(row.pairId)))||typeof row.durationMs!=="number"||!Number.isInteger(row.durationMs)||
          row.durationMs<0||row.durationMs>86400000)throw new Error("基准记录格式错误");
        const tok=(v:unknown)=>typeof v==="number"&&Number.isInteger(v)&&v>=0&&v<=100000000?v:null;
        return {pairId:String(row.pairId),caseId:String(row.caseId),engine:row.engine as CodeExecutionEngine,
          mode:row.mode as BenchmarkTrial["mode"],outcome:row.outcome as BenchmarkTrial["outcome"],
          durationMs:row.durationMs,inputTokens:tok(row.inputTokens),outputTokens:tok(row.outputTokens)};
      });
      setBenchmarks(parsed);
    }catch(e){setBenchmarkError(String(e));}
  };
  const policy: DispatchPolicy = {engines:checked,maxAgentAttempts:budget,strategy,
    ...(parallelWorkers ? {parallelWorkers,parallelDistribution} : {}),
    ...(strategy==="validated" ? {history:evidence.map(({id: _id,...other})=>other),rates} : {}),
    ...(strategy==="paired" ? {benchmarks,rates} : {}),
    ...(wallSeconds>=30&&wallSeconds<=86400&&Number.isInteger(wallSeconds)?{queueWallSeconds:wallSeconds}:{})};
  const generatePlan = async () => {
    if(!projectDir || !activePlanner || !goal.trim() || !paths.length || !planningTests.length) return;
    const input: AgentPlanInput={projectDir,goal:goal.trim(),plannerEngine:activePlanner,allowedFiles:paths,testCommands:planningTests,
      finalTestId:planningTests.length-1,maxModules:moduleLimit,maxReviewRetries:retries};
    if(!window.confirm(`使用 ${activePlanner} 只读规划工程 ${projectDir}？此操作会向该 Agent 提供需求和可读取的工程内容，可能消耗模型额度，但只生成计划，不运行测试或修改文件。`))return;
    setPlanning(true);setPlanError("");setPlanned(null);
    try {
      const result=await createAgentPlan(input,useKeyStore.getState().keys.deepseek);
      setPlanned({input,result});
    }catch(e){setPlanError(e instanceof Error?e.message:String(e));}
    finally{setPlanning(false);}
  };
  const applyPlan = () => {
    if(!planned)return;
    const state=useGraphStore.getState();
    if(state.projectDir!==planned.input.projectDir){setPlanError("工程目录已变更，请重新规划。");return;}
    if(state.nodes.length&&!window.confirm("应用计划将替换当前画布；尚未保存的改动将丢失。继续？"))return;
    state.setProjectPath(null);state.setProjectMeta(null);state.setGraph(planned.result.graph);
    setBudget(v=>Math.max(v,planned.result.plan.modules.length*3));
    setPlanned(null);
  };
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
    <div className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4" onClick={()=>{if(!planning)onClose();}}>
      <section role="dialog" aria-modal="true" aria-label="智能调度" className="w-full max-w-3xl max-h-[92vh] overflow-y-auto bg-panel border border-zinc-700 rounded-xl p-5 shadow-2xl text-sm text-zinc-200" onClick={e=>e.stopPropagation()}>
        <header className="sticky top-0 z-10 bg-panel py-1 flex items-center justify-between mb-3">
          <div><h2 className="text-lg font-semibold">智能调度 · Agent Registry</h2><p className="text-xs text-zinc-400">选择本次可用的引擎并指定优先级；不更改原节点配置。</p></div>
          <button className="mag-button" disabled={planning} onClick={onClose} aria-label="关闭">×</button>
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
          <label className="block mt-3">调度策略 <select aria-label="调度策略" className="mag-input ml-2" value={strategy} onChange={e=>setStrategy(e.target.value as "priority"|"validated"|"paired")}><option value="priority">人工优先级</option><option value="validated">按已验收历史自适应</option><option value="paired">同任务基准排序（V0.7）</option></select></label>
          {strategy==="paired"&&<div className="mt-2 text-xs border border-zinc-700 rounded p-3">
            <p className="text-zinc-400">导入本机 CLI 基准报告。同一输入、同一验收测试，至少 3 组所有候选都完成的 live-cli 对照；质量优先，费用估算及耗时次之。fixture 或不确定结果不参与排序。</p>
            <input aria-label="导入基准报告" type="file" accept=".json,application/json" className="mt-2" onChange={e=>{const f=e.target.files?.[0];if(f)void loadBenchmark(f);}}/>
            {benchmarkError&&<p role="alert" className="text-red-300">{benchmarkError}</p>}
            <p className="mt-1">已导入 {benchmarks.length} 条：live-cli {benchmarks.filter(b=>b.mode==="live-cli").length} / fixture {benchmarks.filter(b=>b.mode==="fixture").length}。报告由本机操作者提交，并非模型身份或账单认证。</p>
            {checked.map(id=><p key={id}>{id}：{benchmarks.filter(b=>b.mode==="live-cli"&&b.engine===id&&b.outcome==="passed").length} 通过 / {benchmarks.filter(b=>b.mode==="live-cli"&&b.engine===id).length} 条 live-cli</p>)}
          </div>}
          {strategy!=="priority"&&<div className="mt-2 text-xs border border-zinc-700 rounded p-3">
            <p className="text-zinc-400">仅依据真实测试+独立审核的已验收写入尝试。每个候选至少 3 条，数据不足保留优先级；质量优先，再看可比费用估算及耗时。</p>
            <p className="mt-1">本机无内容统计：{evidence.length} 条 <button className="mag-button ml-2" onClick={()=>{if(window.confirm("清空本机调度统计？不会删除图文件。"))clearEvidence();}}>清空统计</button></p>
            {checked.map(id=><div key={id} className="flex flex-wrap items-center gap-1 mt-2 text-zinc-400"><span className="w-40">{id} · {evidence.filter(e=>e.engine===id&&e.outcome==="passed").length}/{evidence.filter(e=>e.engine===id).length} 验收</span>
              <input aria-label={`${id} 输入价格`} className="mag-input w-24" type="number" min="0" step="0.01" placeholder="输入 USD/M" value={rateDrafts[id]?.input??""} onChange={e=>setRateDrafts(s=>({...s,[id]:{...s[id],output:s[id]?.output??"",input:e.target.value}}))}/>
              <input aria-label={`${id} 输出价格`} className="mag-input w-24" type="number" min="0" step="0.01" placeholder="输出 USD/M" value={rateDrafts[id]?.output??""} onChange={e=>setRateDrafts(s=>({...s,[id]:{...s[id],input:s[id]?.input??"",output:e.target.value}}))}/>
            </div>)}
            <p className="mt-2 text-zinc-500">费率可留空；仅按上报输入/输出 Token 估算，不含缓存差异、订阅费用或账单保证。</p>
          </div>}
          <div className="my-3 border border-zinc-700 rounded-lg p-3">
            <label>并行工作区 <select aria-label="并行工作区" className="mag-input ml-2" value={parallelWorkers} onChange={e=>setParallelWorkers(Number(e.target.value))}>
              <option value={0}>关闭（原工作目录串行）</option>{[2,3,4].map(n=><option key={n} value={n}>{n} 个独立工作区</option>)}
            </select></label>
            <p className="mt-2 text-xs text-zinc-400">开启后仅支持完整多模块图（各模块 Analysis→Execution→Test→Review，最终集成 Test），从干净 Git 源克隆到相邻 .mag-runs；模块并行、依赖审核、实际冲突停止。不会改动或推送原仓库；不包含未提交、忽略文件；不支持 LFS、子模块或跟踪的符号链接。</p>
            {parallelWorkers>0&&<div><label className="block mt-2 text-xs">并行分配 <select aria-label="并行分配" className="mag-input ml-2" value={parallelDistribution} onChange={e=>setParallelDistribution(e.target.value as "spread"|"ranked")}><option value="spread">分散到不同已授权 Agent</option><option value="ranked">按优先级/历史集中</option></select></label><p className="mt-1 text-xs text-amber-300">所有模块共用上面的 Agent 启动预算；需要独立测试。启用并行可能同时消耗多个 Agent 的账号额度。</p></div>}
          </div>
          {workspace&&<div className="my-3 border border-zinc-700 rounded-lg p-3" aria-label="隔离工作区运行结果">
            <div className="flex items-center gap-2"><strong>最近隔离运行</strong><span className={workspace.status==="ready"?"text-emerald-400":workspace.status==="conflict"||workspace.status==="failed"?"text-red-300":"text-zinc-400"}>{({ready:"已验收交付",conflict:"集成冲突",failed:"失败",paused:"待确认",cancelled:"已取消",cancel_requested:"已请求取消",preflight:"检查",preparing:"准备",running:"运行中",validating:"最终验收",awaiting_review:"待人工验收"})[workspace.status]}</span></div>
            {workspace.error&&<p className="mt-1 text-xs text-red-300 break-all">{workspace.error}</p>}
            {workspace.conflicts?.length ? <p className="mt-1 text-xs text-red-300">冲突：{workspace.conflicts.join(", ")}{workspace.integrationClean===false?"（集成目录可能仍有冲突状态）":""}</p>:null}
            {workspace.modules.map(m=><div key={m.id} className="mt-2 text-xs border-t border-zinc-700 pt-1"><strong>{m.title}</strong> · {m.status} {m.writerEngine??m.assignedEngine??""} {m.commit? `· ${m.commit.slice(0,10)}`:""}<div className="text-zinc-500 break-all">{m.workDir}</div>{m.error&&<p className="text-red-300">{m.error}</p>}</div>)}
            {workspace.sourceUnchanged===true&&<p className="mt-2 text-xs text-emerald-400">源仓库 HEAD 与工作树未变。</p>}
            {workspace.sourceUnchanged===false&&<p className="mt-2 text-xs text-amber-300">源仓库在运行期间变化，交付仍基于起始提交，请人工核对。</p>}
            {[["集成目录",workspace.integrationDir],["运行记录",workspace.manifest],["通过验收的补丁",workspace.patch]].map(([label,value])=>value&&<label key={label} className="block mt-2 text-xs">{label}<input className="mag-input w-full mt-1" value={value} readOnly onFocus={e=>e.target.select()}/></label>)}
            {workspace.integrationCommit&&<p className="text-xs text-zinc-500 mt-1">集成 Commit：{workspace.integrationCommit}</p>}
          </div>}
          <label className="block my-2 text-xs">队列任务时限（秒，0 为不限）
            <input aria-label="队列任务时限" className="mag-input ml-2 w-24" type="number" min={0} max={86400} value={wallSeconds} onChange={e=>setWallSeconds(Number(e.target.value))}/>
            <span className="ml-2 text-zinc-500">仅后台队列，至少 30 秒；到时请求取消，非精确模型计费上限。</span>
          </label>
          <DurableQueuePanel policy={policy} canSubmit={covers && !loading && !planning && !!nodes.length && Number.isInteger(budget) && budget>=1 && budget<=100 && (wallSeconds===0 || (Number.isInteger(wallSeconds)&&wallSeconds>=30&&wallSeconds<=86400))}/>
          <p className="text-xs text-zinc-400 mt-2">覆盖分析、实施、独立审核；审核不通过时按顺序升级，下一个引擎不会继承之前的 Session ID。其他文本节点仍用原有 Provider。预算限制启动次数，不是 Token 或金额硬上限。</p>
          {checked.length > 0 && !covers && <p className="text-amber-300 text-xs mt-2">当前选择缺少分析、实施或审核能力，完整修复流程不可运行。</p>}
          <button className="mag-button mag-button-primary mt-3" disabled={planning || !covers || !nodes.length || !projectDir || !Number.isInteger(budget) || budget<1 || budget>100 || loading} onClick={()=>onRun(policy)}>运行智能调度</button>
          {!projectDir && <span className="ml-2 text-xs text-amber-300">请先设置 Project Dir</span>}
        </div>
        <details className="border-t border-zinc-700 pt-3">
          <summary className="cursor-pointer text-accent font-medium">从需求创建修复工作流</summary>
          <p className="text-xs text-zinc-400 mt-2">自动生成需求 → 只读分析 → 执行 → 真实测试 → 独立审核五节点。先生成、检查，再按上方按钮启动。</p>
          <label className="block mt-3">任务目标<textarea className="mag-input w-full mt-1" rows={3} value={goal} onChange={e=>setGoal(e.target.value)} placeholder="修复山地道路算法在陡坡上穿越的问题"/></label>
          <label className="block mt-2">允许修改的文件或 glob<textarea className="mag-input w-full mt-1" rows={2} value={scope} onChange={e=>setScope(e.target.value)} placeholder="terrain_route.py（逗号或换行分隔）"/></label>
          <label className="block mt-2">实际测试<select className="mag-input ml-2" value={test} onChange={e=>setTest(e.target.value)}>{TESTS.map(t=><option key={t}>{t}</option>)}</select></label>
          <label className="block mt-2">最大返工次数<select className="mag-input ml-2" value={retries} onChange={e=>setRetries(Number(e.target.value))}>{[0,1,2,3].map(n=><option key={n} value={n}>{n}</option>)}</select></label>
          <button className="mag-button mag-button-primary mt-3" disabled={planning || !goal.trim() || paths.length===0} onClick={build}>生成五节点工作流</button>
          <div className="border-t border-zinc-700 mt-4 pt-3">
            <h3 className="font-semibold">AI 多模块规划</h3>
            <label className="block mt-2">规划 Agent <select className="mag-input ml-2" aria-label="规划 Agent" value={activePlanner??""} onChange={e=>setPlanner(e.target.value as CodeExecutionEngine)}><option value="" disabled>请选择已授权的只读 Agent</option>{plannerOptions.map(a=><option key={a.id} value={a.id}>{a.label}</option>)}</select></label>
            <label className="block mt-2">批准的测试命令（每行一条，最后一条是全局验收）<textarea className="mag-input w-full mt-1" rows={3} aria-label="批准的测试命令" value={approvedTests} onChange={e=>setApprovedTests(e.target.value)} placeholder={"python -m pytest tests/test_road.py\npython -m pytest"}/></label>
            <label className="block mt-2">最多模块 <select className="mag-input ml-2" value={moduleLimit} onChange={e=>setModuleLimit(Number(e.target.value))}>{[1,2,3,4,5,6,7,8].map(n=><option key={n}>{n}</option>)}</select></label>
            <button className="mag-button mag-button-primary mt-3" disabled={planning||!activePlanner||!projectDir||!goal.trim()||!paths.length||!planningTests.length||!covers} onClick={()=>void generatePlan()}>{planning?"只读规划中…":"生成 AI 多模块计划"}</button>
            {planError&&<p className="text-red-300 text-xs mt-2">{planError}</p>}
            {planned&&<div ref={previewRef} className="mt-3 border border-accent/50 rounded-lg p-3">
              <h4 className="font-medium">待审核计划 · {planned.result.plan.modules.length} 个模块</h4>
              <p className="text-xs text-zinc-400">首次执行至少 {planned.result.plan.modules.length*3} 次 Agent 启动；规划调用单独计费。接受后预算至少设为该数值，仍需确认运行。</p>
              <p className="mt-1 text-zinc-400 text-xs">{planned.result.plan.summary} · {(planned.result.durationMs/1000).toFixed(1)}s</p>
              {planned.result.plan.modules.map(m=><div className="bg-canvas p-2 rounded mt-2 text-xs" key={m.id}>
                <strong>{m.title}</strong><p>{m.objective}</p><p className="text-zinc-400">依赖：{m.dependsOn.join(", ")||"无"} · 文件：{m.fileIds.map(i=>planned.input.allowedFiles[i]).join(", ")}</p>
                <p className="text-zinc-400">测试：{planned.input.testCommands[m.testId]} · 验收：{m.acceptance}</p>
              </div>)}
              <button className="mag-button mag-button-primary mt-3" onClick={applyPlan}>接受计划并生成 DAG</button>
              <button className="mag-button ml-2" onClick={()=>setPlanned(null)}>拒绝计划</button>
            </div>}
          </div>
        </details>
      </section>
    </div>
  );
}
