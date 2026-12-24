# PCG 算法同任务双 Agent 基准

使用相同故障代码、提交、任务图、预算和独立验收脚本，分别运行 DeepSeek Harness、Codex CLI。该示例为纯 Python 网格寻路，不声称验证 Unreal Engine。源仓库不会被任何工作区覆盖。

1. 将 `examples/fixtures/agent-pcg-python` 复制到独立目录（不要直接选当前 MindAgentGraph/UE 工程），执行 `git init`、`git add .` 和 `git commit -m "benchmark baseline"`。确认源目录干净并安装 pytest。
2. 安装与认证两种官方 CLI；确认 `dsh --profile headless --help`、`codex --version` 均正常。DeepSeek 使用本机 headless 配置/环境；不要把 API Key 放进图或报告。实际调用可能计费。
3. 在 backend 已安装依赖的 Python 环境执行（请替换绝对路径）：

```bash
python -m app.services.benchmark --project /absolute/clean-pcg-fixture \
  --graph /absolute/MindAgentGraph/examples/agent-pcg-benchmark.mag/graphs/main.json \
  --holdout /absolute/MindAgentGraph/examples/agent-pcg-review.mag/holdout.py \
  --engine deepseek-harness --engine codex-code --rounds 3 \
  --budget 12 --report /absolute/pcg-benchmark.json --execute-live
```

PowerShell 使用一行命令或反引号换行。报告必须位于源目录之外且不存在。留一份独立 holdout，正常 DAG 不传给执行 Agent。官方 CLI 路径和凭据由操作者管理；`--fixture` 仅用于协议替身测试，不能驱动真实模型基准排序。

4. 打开智能调度，授权候选，引擎策略选择「同任务基准排序」，导入报告。完整有效的至少三组对照才影响优先顺序，缺数据则人工优先级。

本机 CLI 模式只是操作者声明，不独立鉴别服务端模型或账单。不要拿 fixture 报告当作真实模型成绩。
