import { useEffect, useState } from "react";
import { cancelDurableJob, enqueueDurableJob, listDurableJobs, reviewDurableJob, type DispatchPolicy, type DurableJob } from "@/api/backend";
import { useGraphStore } from "@/store/graphStore";
import { useKeyStore } from "@/store/keyStore";
import { useProviderStore } from "@/store/providerStore";

const label: Record<DurableJob["status"],string> = {
  queued:"排队",running:"正在运行",cancel_requested:"正在取消",awaiting_review:"测试通过 · 待人工验收",
  ready:"人工验收通过",failed:"失败",conflict:"集成冲突",cancelled:"已取消",interrupted:"已中断",
  paused:"待确认",rejected:"已拒绝",
};
const recoverable = new Set(["failed","conflict","cancelled","interrupted","paused","rejected"]);
export default function DurableQueuePanel({policy,canSubmit}:{policy:DispatchPolicy;canSubmit:boolean}) {
  const projectDir=useGraphStore(s=>s.projectDir);
  const [jobs,setJobs]=useState<DurableJob[]>([]);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [active,setActive]=useState<string|null>(null);
  const [reviewed,setReviewed]=useState<string|null>(null);
  useEffect(()=>{
    let stop=false;
    let timer:number|undefined;
    setJobs([]);setActive(null);setReviewed(null);setError("");
    if (!projectDir)return;
    const load=async()=>{
      try {const rows=await listDurableJobs(projectDir); if(!stop)setJobs(rows);}
      catch(e){if(!stop)setError(String(e));}
      finally {if(!stop)timer=window.setTimeout(()=>void load(),1800);}
    };
    void load();
    return ()=>{stop=true;if(timer!==undefined)window.clearTimeout(timer);};
  },[projectDir]);
  const update=async(operation:()=>Promise<DurableJob>)=>{
    if(!projectDir)return;
    setBusy(true);setError("");
    try {
      const r=await operation();
      if(useGraphStore.getState().projectDir===projectDir){setActive(r.id);setJobs(await listDurableJobs(projectDir));}
    } catch(e){setError(String(e));}finally{setBusy(false);}
  };
  const submit=(retryOf?:string)=>{
    const s=useGraphStore.getState();
    if(!s.projectDir||!policy.parallelWorkers)return;
    if(!window.confirm(`${retryOf?"从同一已提交基线重新执行整个任务（不是恢复已完成模块）":"快照当前已审核 DAG 并加入后台队列"}？仅执行已授权引擎 ${policy.engines.join(", ")}；预算 ${policy.maxAgentAttempts} 次启动，可能消耗额度。私有副本执行，不修改或推送源仓库。测试通过仍需人工确认才能输出补丁。`))return;
    const nodes=s.nodes.filter(n=>!n.metadata?.traceNode);
    const ids=new Set(nodes.map(n=>n.id));
    const provider=useProviderStore.getState().provider;
    const keys=useKeyStore.getState().keys;
    void update(()=>enqueueDurableJob({graph:{nodes,links:s.links.filter(e=>ids.has(e.source)&&ids.has(e.target))},
      projectDir:s.projectDir,provider,model:useProviderStore.getState().getModel(provider),providerKeys:keys,
      dispatchPolicy:policy,allowCode:true},retryOf));
  };
  const job=jobs.find(j=>j.id===active);
  return <div className="my-3 border border-zinc-700 rounded-lg p-3" aria-label="持久化运行队列">
    <h3 className="font-semibold">后台队列 · V0.6</h3>
    <p className="text-xs text-zinc-400 mt-1">关掉面板仍运行；同工程任务依次执行。仅保存状态、基线及工作区证据，不保存请求密钥或原始模型对话。后端退出后不自动启动，恢复须重新授权同一计划和基线。</p>
    <button className="mag-button mt-2" disabled={!policy.parallelWorkers||!projectDir||!canSubmit||busy}
      onClick={()=>submit()}>加入持久化队列（需并行工作区）</button>
    {error&&<p role="alert" className="text-xs text-red-300 mt-2 break-all">{error}</p>}
    <p className="text-xs mt-2 text-zinc-400">{jobs.length} 条本工程记录</p>
    <div className="max-h-40 overflow-y-auto">
      {jobs.map(j=><button key={j.id} className={`w-full text-left p-2 mt-1 rounded border ${active===j.id?"border-accent":"border-zinc-700"}`}
        onClick={()=>{setActive(j.id);setReviewed(null);}}>
        <strong>{label[j.status]}</strong> · {new Date(j.createdAt).toLocaleString()}
        <div className="text-xs text-zinc-400">{j.id.slice(0,8)} · {j.modulesCount} 模块 · {j.workspace?.agentAttempts??0}/{j.maxAgentAttempts} 次启动</div>
      </button>)}
    </div>
    {job&&<div className="border-t border-zinc-700 mt-2 pt-2 text-xs">
      <p>基线：{job.baseCommit}</p>
      {job.retryOf&&<p>重新执行自：{job.retryOf.slice(0,8)}</p>}
      {job.note&&<p className="text-zinc-400">{job.note}</p>}
      {job.workspace?.conflicts?.length ? <p className="text-red-300">冲突文件：{job.workspace.conflicts.join(", ")}。原审批提交与工作目录仍保留；不会自动选择任何冲突一侧。</p>:null}
      {job.workspace?.modules.map(m=><p key={m.id} className="mt-1 text-zinc-400 break-all">{m.title} · {m.status} · {m.commit?.slice(0,10)} · {m.workDir}</p>)}
      {([["集成目录",job.workspace?.integrationDir],["运行记录",job.workspace?.manifest],["验收补丁",job.workspace?.patch]] as const).map(([k,v])=>v&&<label key={k} className="block mt-1">{k}<input className="mag-input w-full" readOnly value={v} onFocus={e=>e.target.select()}/></label>)}
      {["queued","running"].includes(job.status)&&<button className="mag-button mt-2" disabled={busy} onClick={()=>void update(()=>cancelDurableJob(projectDir!,job.id))}>取消任务</button>}
      {recoverable.has(job.status)&&<button className="mag-button mt-2" disabled={busy||!policy.parallelWorkers||!canSubmit}
        onClick={()=>submit(job.id)}>重新授权并从基线执行</button>}
      {job.status==="awaiting_review"&&<div className="mt-2 border border-amber-700 rounded p-2">
        <p>最终独立测试已通过。请打开上方隔离集成目录，检查实际差异、构建结果和适用的界面/场景截图。此处不会把人工视觉验收误记为自动测试。</p>
        <label className="block mt-2"><input type="checkbox" checked={reviewed===job.id} onChange={e=>setReviewed(e.target.checked?job.id:null)}/> 我已检查当前测试提交，批准输出补丁（不会合并源仓库）</label>
        <button className="mag-button mt-2" disabled={busy||reviewed!==job.id} onClick={()=>void update(()=>reviewDurableJob(projectDir!,job.id,true))}>批准交付</button>
        <button className="mag-button ml-2" disabled={busy} onClick={()=>{if(window.confirm("拒绝交付？保留工作区，不生成补丁。"))void update(()=>reviewDurableJob(projectDir!,job.id,false));}}>拒绝交付</button>
      </div>}
    </div>}
  </div>;
}
