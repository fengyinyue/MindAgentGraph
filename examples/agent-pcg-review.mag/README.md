# Agent PCG review：路网算法最小工作流

这是一个**故意存在错误**的纯 Python 地形寻路算法原型，只测试网格“平地 / 高坡 / 水域 / 不可达”的约束，不运行 UE、不声称引擎集成完成。

按 agent-repair.mag 相同的操作方式，在新目录复制 `examples/fixtures/agent-pcg-python/`，确保本机 Codex CLI 已登录、Python 已安装 pytest。先运行 `python -m pytest`，应见 5 失败 / 1 通过的初始缺陷。打开本图，将 Project Dir 指向副本，独立审核节点可换用另一已配置模型。

依次执行：静态需求 → 只读分析 → Codex 修复 terrain_route.py → 真实 pytest → 审核；测试失败或者审核不通过时最多返工两次，归档节点必须等通过后才启动。禁止改测试与验收条件，最终手工验证全部 6 项通过。此后才考虑将类似 DAG 扩展到 UE 命令行、PCG 运行和图像审核；这些引擎环节不在本例中。
