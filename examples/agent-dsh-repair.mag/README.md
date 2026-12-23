# DeepSeek Harness 修复 + 独立审核案例

1. 安装官方 DeepSeek Harness CLI，确保 `dsh --version` 和 `dsh --profile headless --help` 可运行。
2. 配置真实可用的 headless 模型路由/凭据（可用 MAG 设置中的 DeepSeek API Key 或本机环境；如使用自定义模型服务，按 dsh 文档配置 headless profile，不是只设置 GUI）。
3. 将 `examples/fixtures/agent-repair-python` 复制到**新的可丢弃目录**。先用 `python -m pytest` 检查故意保留的故障（9 失败，1 通过）。不要在源例子或正式工程直接运行。
4. 打开本 .mag 图，选择这个副本作为 Project Dir。只读分析 → DeepSeek Harness 执行 → pytest → 独立只读 DeepSeek Harness 审核；最大 2 次返工。执行者和审核者使用独立 Session，返工续跑原执行 Session。
5. 预期成功后 10 项测试通过、测试源文件保持不变、Review 通过。若真实模型未能修复或启动失败，流程必须报告真实失败。
6. 若想跨模型审查，将审核引擎切回文本 Provider，并选择有授权的其他模型；本示例默认不额外调用 Codex。

这是可复现的工作流示例，不代表付费模型实测已经完成。
