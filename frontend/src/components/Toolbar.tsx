import { useState } from "react";
import { useGraphStore } from "@/store/graphStore";
import { usePanelStore } from "@/store/panelStore";
import { openProjectDialog, saveProjectAt, saveProjectDialog } from "@/api/project";
import { useRunNode } from "@/hooks/useRunNode";
import { autoLayoutGraph } from "@/utils/layout";
import { allowedNodeTypes, type NodeBase, type ProjectMeta } from "@shared/types";
import SettingsPanel from "./SettingsPanel";
import DispatchPanel from "./DispatchPanel";

const buttonNeutral = "mag-button";
const buttonPrimary = "mag-button mag-button-primary";
const iconButton = "mag-button mag-button-icon";

function nodeTypeTitle(type: NodeBase["type"]): string {
  if (type === "prompt") return "Requirement";
  if (type === "planning") return "Design";
  if (type === "code") return "Execution";
  return type.charAt(0).toUpperCase() + type.slice(1);
}

export default function Toolbar() {
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [dispatchOpen, setDispatchOpen] = useState(false);
  const setGraph = useGraphStore((s) => s.setGraph);
  const setProjectPath = useGraphStore((s) => s.setProjectPath);
  const projectMeta = useGraphStore((s) => s.projectMeta);
  const setProjectMeta = useGraphStore((s) => s.setProjectMeta);
  const clearGraph = useGraphStore((s) => s.clear);
  const projectPath = useGraphStore((s) => s.projectPath);
  const projectDir = useGraphStore((s) => s.projectDir);
  const setProjectDir = useGraphStore((s) => s.setProjectDir);
  const nodes = useGraphStore((s) => s.nodes);
  const links = useGraphStore((s) => s.links);
  const { runDag, cancel, runningId } = useRunNode();
  const toggleLeftPanel = usePanelStore((s) => s.toggleLeft);
  const toggleBottomPanel = usePanelStore((s) => s.toggleBottom);
  const toggleRightPanel = usePanelStore((s) => s.toggleRight);
  const leftOpen = usePanelStore((s) => s.leftOpen);
  const bottomOpen = usePanelStore((s) => s.bottomOpen);
  const rightOpen = usePanelStore((s) => s.rightOpen);

  const buildProjectMeta = (path: string): ProjectMeta => {
    const now = new Date().toISOString();
    const name = path.split(/[/\\]/).filter(Boolean).pop()?.replace(/\.mag$/i, "") ?? "untitled";
    return {
      name,
      version: "0.1.0",
      rootGraph: "graphs/main.json",
      createdAt: now,
      updatedAt: now,
    };
  };

  const onNew = () => {
    const hasWork = nodes.length > 0 || links.length > 0 || projectPath !== null;
    if (hasWork && !confirm("Create a new untitled graph? Unsaved changes will be discarded.")) {
      return;
    }
    clearGraph();
    setProjectPath(null);
  };

  const onOpen = async () => {
    try {
      const payload = await openProjectDialog();
      if (!payload) return;
      setGraph(payload.graph);
      setProjectPath(payload.path ?? null);
      setProjectMeta(payload.meta ?? null);
    } catch (e) {
      alert(e instanceof Error ? e.message : String(e));
    }
  };

  const onSaveAs = async () => {
    try {
      const suggestedName = projectPath?.split(/[/\\]/).filter(Boolean).pop() ?? "untitled.mag";
      const path = await saveProjectDialog({ nodes, links }, suggestedName);
      if (path) {
        setProjectPath(path);
        setProjectMeta(buildProjectMeta(path));
      }
    } catch (e) {
      alert(e instanceof Error ? e.message : String(e));
    }
  };

  const onSave = async () => {
    if (!projectPath) {
      await onSaveAs();
      return;
    }
    try {
      await saveProjectAt(projectPath, projectMeta ?? buildProjectMeta(projectPath), { nodes, links });
    } catch (e) {
      alert(e instanceof Error ? e.message : String(e));
    }
  };

  const onSelectProjectDir = async () => {
    try {
      const isTauri = "__TAURI_INTERNALS__" in window;
      if (isTauri) {
        const { open } = await import("@tauri-apps/plugin-dialog");
        const dir = await open({ directory: true, multiple: false, title: "Select project directory for code generation" });
        if (dir && typeof dir === "string") setProjectDir(dir);
        return;
      }
      // Browser mode: no native dialog with full path → prompt.
      const path = prompt("请输入工程目录的完整路径（代码将生成到此目录下）：", projectDir ?? "E:/projects/my-game");
      if (path && path.trim()) setProjectDir(path.trim());
    } catch (e) {
      if ((e as Error).name === "AbortError") return;
      alert(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <>
      <div className="mag-toolbar flex gap-2 items-center px-3 py-1.5 border-b text-xs">
        <span className="font-semibold text-accent drop-shadow-[0_0_8px_rgba(108,142,239,0.22)]">MindAgentGraph</span>
        <span className="mx-1 h-4 w-px bg-zinc-800/80" />
        <button className={buttonNeutral} onClick={onNew} disabled={runningId !== null}>New</button>
        <button className={buttonNeutral} onClick={onOpen} disabled={runningId !== null}>Open</button>
        <button className={buttonNeutral} onClick={onSave}>Save</button>
        <button className={buttonNeutral} onClick={onSaveAs}>Save As</button>
        <span className="mx-1 h-4 w-px bg-zinc-800/80" />
        <button
          className={buttonPrimary}
          title="Add Node"
          onClick={() => {
            const state = useGraphStore.getState();
            const parent = state.activeParentId ? state.nodes.find((n) => n.id === state.activeParentId) : null;
            const type = allowedNodeTypes(parent?.type)[0];
            state.addNode({
              id: crypto.randomUUID(),
              type,
              title: nodeTypeTitle(type),
              position: { x: 250, y: 250 },
              contextMode: "inherit",
              fileScope: { allow: [], deny: [] },
              toolPolicy: { tools: [], deny: [] },
              parentId: state.activeParentId ?? undefined,
              data: {},
              runHistory: [],
              resourceRefs: [],
              metadata: {},
            } as NodeBase);
          }}
        >
          Add Node
        </button>
        <button
          className={buttonPrimary}
          onClick={() => {
            const positions = autoLayoutGraph(nodes, links);
            if (positions.size === 0) return;
            // setNodePositions preserves the current subgraph view (setGraph would exit it).
            useGraphStore.getState().setNodePositions(positions);
          }}
          disabled={runningId !== null || nodes.length === 0}
          title="按拓扑顺序自动排版（每个 Subgraph 内部独立排版）"
        >
          Layout
        </button>
        <button
          className={buttonPrimary}
          onClick={() => {
            void runDag().catch((e) => alert(e instanceof Error ? e.message : String(e)));
          }}
          disabled={runningId !== null || nodes.length === 0}
          title="执行整张 DAG（包括真实代码代理、测试和审核返工）"
        >
          Run DAG
        </button>
        <button className={buttonPrimary} disabled={runningId !== null} onClick={()=>setDispatchOpen(true)} title="Agent capability registry, prioritized routing and retry budget">智能调度</button>
        {runningId?.startsWith("dag:") ? (
          <button className={buttonNeutral + " text-red-300"} onClick={cancel}>■ Cancel DAG</button>
        ) : null}
        <span className="mx-1 h-4 w-px bg-zinc-800/80" />
        <button
          className={buttonNeutral}
          onClick={onSelectProjectDir}
          disabled={runningId !== null}
          title="Project directory for code generation"
        >
          📁 {projectDir ? projectDir.split(/[/\\]/).pop() : "Project Dir"}
        </button>
        <span className="ml-auto max-w-[28vw] truncate text-zinc-500" title={projectPath ?? "untitled"}>
          {projectPath ?? "untitled"}
        </span>
        <span className="mx-1 h-4 w-px bg-zinc-800/80" />
        <button
          className={`${iconButton} ${leftOpen ? "border-accent/60 text-accent" : "text-zinc-500"}`}
          onClick={toggleLeftPanel}
          title={leftOpen ? "折叠左侧面板" : "展开左侧面板"}
        >
          ☰
        </button>
        <button
          className={`${iconButton} ${bottomOpen ? "border-accent/60 text-accent" : "text-zinc-500"}`}
          onClick={toggleBottomPanel}
          title={bottomOpen ? "折叠底部面板" : "展开底部面板"}
        >
          ⬡
        </button>
        <button
          className={`${iconButton} ${rightOpen ? "border-accent/60 text-accent" : "text-zinc-500"}`}
          onClick={toggleRightPanel}
          title={rightOpen ? "折叠 AI 助手" : "展开 AI 助手"}
        >
          💬
        </button>
        <button
          className={`${iconButton} ml-1 text-base`}
          onClick={() => setSettingsOpen(true)}
          title="Settings"
          aria-label="Settings"
        >
          ⚙
        </button>
      </div>
      {dispatchOpen && <DispatchPanel onClose={()=>setDispatchOpen(false)} onRun={policy=>{
        setDispatchOpen(false);
        void runDag(undefined, policy).catch(e=>alert(e instanceof Error ? e.message : String(e)));
      }}/>}
      <SettingsPanel open={settingsOpen} onClose={() => setSettingsOpen(false)} />
    </>
  );
}
