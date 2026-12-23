# Agent repair：完整协作工作流手工验收

这是一个**故意包含缺陷**的本地 Python 示例。不要在生产工程里直接试跑，更不要修改产品代码。

1. 安装并登录本机 Codex CLI；保证桌面应用启动环境的 PATH 可找到 `codex` 和 Python，在 Python 中安装 pytest（`python -m pip install pytest`）。
2. 将同仓库 `examples/fixtures/agent-repair-python/` 复制到新的、可丢弃的工作目录，再在该副本运行 `python -m pytest`，初始预期 9 失败、1 通过（有意）。
3. 可选：在副本 `git init`，添加原文件并提交一个本地基线。这样便于审查真实差异，不需要远程仓库。不要在源码仓库原位置直接执行例子。
4. 在 MindAgentGraph 打开 `examples/agent-repair.mag`，将 Project Dir 指向第2步的副本。检查 Provider 及 Execution 节点引擎/文件范围。
5. 默认配置以 Local Codex 运行分析/实现/审核/总结，无需 API key 储存于图；审核节点可改为另一个已配置的模型（例如 DeepSeek / OpenAI / Anthropic），获得独立模型审核。
6. 执行整张图：需求 → 只读分析 → Codex 真正执行 → 确定性的 pytest → 独立审核 → 通过后报告。
7. 观察事件、真实 diff/文件列表、测试退出码、审核 JSON。若测试失败或审核拒绝，工作流把反馈送回原执行节点并重跑测试和审核（最多2次），通过前不会归档。若首次就正确，不要求为了演示而人为失败。
8. 图成功后在副本手工重跑 `python -m pytest`，应全部通过。核查只有 calculator.py 和可能的 Python 缓存变化，测试文件没被改动。

对需要严肃审计的真实项目，应另用隔离工作副本，MAG 的文件范围检查不是文件系统级沙箱。任何 CLI 未安装、未登录或 API 出错，都不是成功验收。
