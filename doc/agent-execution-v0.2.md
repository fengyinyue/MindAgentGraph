# MindAgentGraph V0.2 预览 — 成熟 Agent 协作执行

## 目标

不重新发明 Codex。MindAgentGraph 负责定义任务、节点间数据流、调度、测试与验收；成熟工具代理承担复杂工程执行。

### 核心变化

- Execution 可以选择 **Codex Code**、Claude Code、Native Tools。Codex 通过本机已经安装、登录的 `codex exec --json` 实际运行，不是把 Codex 的文字回答当作代码执行。支持工具轨迹、变更文件、diff、用量、会话 ID、取消与超时。
- Analysis 可选择 Codex 只读或 Native Tools 只读。成熟 Code 引擎使用自己的权限机制；MAG 对文件作用域的检查不能替代操作系统级隔离，尤其是 Claude Code。
- 节点级 Provider 和 Model 优先于全局默认。Code Engine 对应固定 provider（Codex→local-codex，Claude→local-claude，Native→DeepSeek）；全局 API key 不写进 `.mag`。API 调用和 CLI 登录不互相兑换额度。
- 整图执行通过与单节点相同的执行适配器，不再让 Code 和 Test 退化为文本生成。Test 运行白名单中的确切本地测试命令，并记录真实退出码/stdout/stderr。
- 独立 Review Gate（Prompt 或 Task 节点）绑定上游 Execution，可通过 Test 连接；审核必须返回 JSON `{"passed":true,"feedback":"实际通过依据"}`。拒绝后重新执行目标节点与其至审核间的非写入节点，重新测试，再独立审核。Codex 会使用原执行 session ID 续跑；审核选 Local Codex 时新建独立只读 Codex turn，其他模型根据修改记录、diff 和测试结果独立判断。失败测试不能被审核文本覆盖。
- 审核有 0–3 次返工上限；失败后未批准的下游消费者不能继续。不会无限循环；不支持在一个返工区域嵌套其他写入 Execution/Subgraph 或 Review Gate。
- 无依赖、无共享记忆的纯文本节点最多并行 2 个（后端 API maxConcurrency 1–4）；同一工作目录的 Code/Analysis/Test 在一轮 DAG 串行执行。多 Git worktree/多机器并行写入是后续功能，当前不要假设允许多个代理同时写同一套 UE 资产。
- 按 Attempt 保存运行历史。DAG 禁止 Provider 失败回退离线 demo。生成的历史 tool 子节点不参与工作流执行。

## 使用

1. 安装项目依赖（根目录运行 `npm run dev` 启动）。测试依赖：在 backend 中运行 `uv sync --extra dev`，frontend 中 `npm ci`。
2. 本机安装并用自己的账号登录 Codex CLI（`codex --version` 验证可用）；Claude Code 需要另行登录。无需给 MAG 复制账号密码或认证文件。
3. 打开 `examples/agent-repair.mag`，将测试用的工作目录复制到独立目录（不要拿正式 UE 工程做首次试验）。按示例 README 安装 pytest、设置 Project Dir。
4. 节点属性中检查 Execution Engine、Provider/Model、File Scope。Codex 默认使用 CLI 当前配置；本机不存在或启动失败会显示真实错误。
5. 在审核节点选目标 Execution，配置最大返工次数，确认 Test 命令。点击运行 DAG，确认工作目录。看底部监控、运行历史和 Tool Trace；通过审核后下游才继续。
6. 如需复现自动回归，运行 `cd backend && uv run --extra dev pytest -q`；前端 `cd frontend && npm run lint && npm run build`。

## 安全与边界

- 操作发生在用户选择的工作目录；先复制项目或使用单独 Git worktree。DAG 同目录只允许一个真实执行链；不是 OS 沙箱替代品。Native Tools 有工具层文件范围限制；Codex 以 workspace-write/read-only 与 never-approve 运行，检查实际变更、拒绝观察到的越权写入/意外 Git HEAD 变化；不自动回滚用户工作。Claude Code 默认不再跳过权限，acceptEdits 允许常见编辑，未授权操作会受 CLI 本身的权限策略限制。命令覆盖由本机用户管理，不能当作通用沙箱。
- 真实测试运行项目中的代码，仅在可信项目运行。Provider API 可能将输入、差异、日志发送至该模型提供商，敏感工程优先本地/批准的服务。
- 具体 Codex/Claude 模型能力、账号额度、CLI 登录状态，以实际设备为准。测试中的假 CLI 只模拟 JSONL 协议和执行结果，与真正推理能力不同。
- 目前未实现长任务持久化断点恢复、分布式资源调度、并行写入跨 worktree 自动合并、完整 AIGC DCC 工作器。后续再增加。

## 本轮验证

以本仓库 backend 测试和 frontend 构建检查为准。自动回归通过真实 FastAPI SSE、临时工作区和确定性测试，付费外部模型使用测试替身。云端实际 Codex CLI 启动被只读文件系统阻止，未完成真实模型推理；Windows 本机的真实 CLI 联调需要在具备授权的环境执行。

CLI 参考：[Codex JSONL eval](https://developers.openai.com/blog/eval-skills)、[Codex iterative repair loops](https://developers.openai.com/cookbook/examples/codex/build_iterative_repair_loops_with_codex)、[Claude Code CLI options](https://code.claude.com/docs/en/cli-reference)。

### 2026-12-23 实测记录

| 场景 | 验证结果 |
|---|---|
| 后端全量回归 | 57 项通过 |
| Codex JSONL/子进程适配 | 子进程替身验证真实 argv、工具轨迹、错误退出、取消、会话恢复及文件范围审查 |
| Python 修复样例 | 独立副本真实 pytest 初始 9 失败 / 1 通过，参考修复后 10 / 10 通过 |
| PCG 地形路径样例 | 独立副本真实 pytest 初始 5 失败 / 1 通过，参考修复后 6 / 6 通过 |
| 完整 API 返工流程 | 实际 FastAPI SSE + 实际 Codex adapter 启动确定性替身进程，第一次代码错误、pytest exit 1、独立只读审核拒绝、同执行会话续跑、pytest exit 0、独立审核通过 |
| 独立文本节点 | 两个无依赖节点并行，汇合节点等待两者；历史 trace 节点不会重跑 |
| TypeScript 检查及 Vite 生产构建 | 通过 |

说明：测试替身是确定性参考实现，不代表真实 Codex 模型已经通过两个任务。样例故意保留未修的源文件，测试时复制到一次性工作目录。

Chromium 前端烟雾测试也已通过：实际 Vite 页面选 Codex 引擎、节点模型、审核目标和 2 次返工；验证请求分离 providerKeys 与 graph，模拟 SSE 首轮失败/次轮通过后节点状态、attempt 运行记录、工具轨迹与文件变更正确显示；非正常 SSE 断开被标记为错误，页面无异常。此 UI 测试的后端响应为测试桩，不代表真实模型调用。

## DeepSeek Harness（新增执行器）

`DeepSeek Harness (dsh CLI)` 是第四个 Execution engine，可用于开发、只读分析以及独立 Review Gate。它不是 Native Tools 或 DeepSeek API 对话的别名，而是启动官方 headless agent 进程：

```bash
dsh --profile headless --permission-mode workspace-write --approval-policy never --json -
```

审核/Analysis 使用 `read-only`，不会在同一 Session 中混用实施和审核。审核退回时续跑相同工作目录的原 `--session-id`；CLI 失败或 final reason 非 completed 不会标为成功。工具调用、结果、Session ID、可用用量及实际文件 diff 仍进入 MAG RunRecord。不会开启 full-access/auto 模式或额外授予 Git 元数据目录。

配置注意：

- 官方安装与 CLI 文档：[DeepSeek Harness CLI](https://github.com/deepseek-ai/deepseek-harness/tree/master/apps/cli)；headless 流协议、权限、Session 与凭据：[Headless 文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.md)。
- 安装 CLI 后先确认 `dsh --profile headless --help` 可用。执行引擎默认沿用你实际的 headless profile 模型路由；当前不支持通过 MAG 模型文本框随意覆盖路由，显式不受支持的模型字段会报错。
- 如果在 MAG 设置中配置 DeepSeek API Key，仅作为子进程环境变量传给 DSH；未配置则使用本机环境及 DSH 已配置的 headless 凭据链。不要把 Key 放到 graph、命令行或测试用例。Headless 默认不读取 GUI 已保存的账号凭据；CC Switch 若只修改 GUI/web profile，需要另确认 headless profile 的路由配置。
- 遵循既有 DSH sandbox 安全政策；FileScope 仍会在执行后检查观察到的越权写入，不是额外的 OS 级文件读取隔离。

专用用例：[agent-dsh-repair.mag](../examples/agent-dsh-repair.mag/README.md)，复用故障 Python 项目，完整验证 Harness 实施→实际 pytest→独立只读审核→同 Session 返工。测试环境必须是独立工作副本。

DSH 新增验证：16 项 adapter 测试 + 3 项 API/DAG 集成测试（总计 76 项），含真实测试替身 CLI 子进程、首次失败 → 审核拒绝 → 原 Session 续跑 → pytest 通过 → 新只读审核 Session 通过。另通过真实 Chromium/Vite 交互烟测（mock SSE 响应），确认三个入口、Key 不存入图、模型继承不干扰 headless profile；前端类型检查和生产构建通过。

补充真实 CLI 验证（Linux，官方 npm `@deepseek-ai/dsh@0.3.0-rc.4`，隔离 DSH_HOME）：实际安装并启动 dsh headless，通过本地确定性 OpenAI-compatible 测试服务返回工具调用，官方 Harness workspace-write sandbox 真正执行 write 工具，令独立测试文件内容从 before 变为指定内容；MAG 收到 tool_call/result、实际 files/diff、真实 Session ID、step usage 和 completed final，进程退出码为 0。随后以原 Session ID、read-only 再次启动并成功续跑，返回完成结果，未修改文件，进程退出码为 0。保留 Harness 工具集（23 项声明），不使用空工具开关、不绕过权限。测试模型响应为确定性替身，未进行付费或真实 DeepSeek 模型推理，也未验证 Windows 沙箱。

### 真实模型端到端验证（2026-12-23，Linux）

使用官方 `dsh 0.3.0-rc.4`、默认 headless `deepseek-official/deepseek-flash` 模型以及官方 Messages API（`https://api.deepseek.com/anthropic`）。以独立 Git 工作副本运行现有 `agent-dsh-repair.mag` 的真实 DAG，返工上限 1 次；没有使用模型替身。

| 检查 | 实际结果 |
|---|---|
| 基线 pytest | 9 failed, 1 passed |
| 需求 / 只读分析 / 实施 / 确定性测试 / 独立审核 | 5 个节点全部通过，首次执行即通过 |
| 工具调用与结果 | 21 对真实事件；分析读取、实施编辑并运行命令、审核读取及检验 |
| 文件范围 | 仅 `calculator.py` 修改；原测试 SHA-256 不变 |
| 独立复检 | 10 passed，退出码 0 |
| 完整 DAG 耗时 | 37.5 秒（不含安装和预检） |
| 用量统计 | 12 个实际模型 step usage 事件 |

实现采用整数分、向下取整折扣及非法参数验证。审核节点完成，DAG 无失败或暂停；这次不需要返工。官方 Messages 路由的 base URL 含 `/anthropic`，不应将 OpenAI 兼容根地址直接覆盖为官方 Messages 根地址，否则可能返回 404。

本次真实验证针对小型合成 Python 用例，不等于 Windows 客户端、生产 UE 项目或多模型 Agent 能力对比已经验收。真实模型触发的返工仍未验证（确定性返工回归与实际 CLI Session 续跑另见上文）。凭据仅用于临时进程，不进入图、仓库或测试报告；隔离会话目录已清理。

### 第二轮真实模型验证：山地 PCG 网格路由（2026-12-23，Linux）

沿用原 `agent-pcg-review.mag` 的需求、分析、实施、测试和审核五节点，在独立副本中将分析/实施/审核引擎切换为官方 DeepSeek Harness（`dsh 0.3.0-rc.4`，默认 `deepseek-flash`），省略额外模型总结节点。真实模型实现了堆优先队列 Dijkstra、四邻域约束、最大单步高差、禁行水面、最小代价和确定性排序。

| 验证 | 原算法 | Agent 修复后 |
|---|---:|---:|
| 原有 pytest | 1/6 | 6/6 |
| 240 个固定种子随机格网（独立 Bellman-Ford 最优代价复核） | 24/240 | 240/240 |
| 3 个大型分析解格网（平地、海岸单通道、台地） | 2/3 | 3/3 |

随机格网包含 53 个可达、187 个不可达案例；模型没有收到额外验收脚本。验收逐一检查端点、四邻接、高差、水面、重复运行确定性和最优代价。三个大型格网各含 10,000 至 14,400 个格点。五节点首次通过，完整 DAG 59.2 秒，25 对真实工具调用/结果，15 个用量事件。独立审核通过，未触发返工；原测试哈希不变，仅 `terrain_route.py` 修改。独立验证在模型执行结束后单独运行。

复现：先复制故障 fixture 并让 Agent 修复，再运行 `python examples/agent-pcg-review.mag/holdout.py <独立工作副本路径>`。验收脚本不可提前交给待测 Agent。本次仅验证二维算法原型；不代表已验证 UE PCG 样条、网格、真实香港高程、道路纵断面或复杂城市生成，也尚无同用例的真实 Codex 模型对照。
