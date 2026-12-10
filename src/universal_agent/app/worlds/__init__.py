"""Worlds：每一类可被作用的外部系统，各自一个包。

**这不是一层运行时，也不是一套接口。** 它是目录约定：

```text
worlds/<name>/     一个世界里的一切——状态持有者、capability、连接、该世界特有的策略默认值
tools/             与世界无关的通用工具运行时（read_file / shell / task / todo）
policy/ kernel/    真正跨 World 的基础设施，不许下沉到某个 world 里
```

三条规则（前两条由 `tests/test_layering.py` 机器检查）：

1. `worlds` 只能向下依赖 `kernel / llm / policy / execution / tools`，
   **不能** import `runtime` / `session` / `product`——世界不该知道 Agent 怎么跑。
2. 各 world 之间**不允许互相 import**。`home` 的状态机被 `mobile` 直接引用，
   就再也说不清"改这个字段会影响到谁"。
3. 新增一个 world 只改装配处一行（`product/runtime.py`），Core 不动。
   这是 World Phase 0 验证过的结论（D-034）。

为什么不是 `tools/builtin/home.py`：`builtin/` 是"内置工具"的平铺目录，它回答"这个工具
是不是内置的"；而一个 world 要回答的是"它操作的是什么系统、状态归谁管、默认风险多大"。
两件事混在一起之后，`builtin/` 会在接第三个世界时变成杂物间。
"""

__all__: list[str] = []
