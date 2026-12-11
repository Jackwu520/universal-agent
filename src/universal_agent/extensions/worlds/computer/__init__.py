"""Computer World：本机/容器/远端机器的能力（文件、shell、桌面自动化）。

**现在还是空的，这是刻意的。** 目前这一类的工具在 `extensions/capabilities/tools/definitions/`（files / shell）和
`platform/infrastructure/execution/`（Workspace 监狱、进程组）里，而它们已经被 209 个测试覆盖、被真实链路验证过。
在没有任何行为需要改变之前搬动它们，只是把风险从"未知的将来"换成"已知的回归"。

什么时候往这里搬：出现**第二个 computer 后端**（容器 / SSH / 远端桌面）时。
那时 `files`/`shell` 需要按后端参数化，搬动才有收益（对应 ARCHITECTURE_PROPOSAL §14 Phase 2）。
"""
