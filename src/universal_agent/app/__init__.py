"""第三层：**装配与外部世界**。只有这一层知道"这是一个产品"。

`app/` 是树顶：它 import 下面所有层，下面所有层**永远不 import 它**。
这也是为什么 `worlds` 放在这里而不是第二层——一个 world 是一个"被操作的外部系统"，
它需要知道"怎么定义工具/怎么判权限/怎么落副作用"，但不需要知道 Agent 怎么跑。
把它和 `product` 并列放在树顶，等于声明：**世界是产品的一部分，不是 Agent 的一部分**。

    __init__.py
    worlds/          六类被操作的外部系统（mobile / home / computer / web / news / music）
    visual/          图表的渲染契约（往注册表里塞渲染器，不塞工具）
    product/         最终装配：Runtime.create()、profiles、CLI、HTTP API、桌面窗口

注意 `worlds` 一行占 13,315 行，是全项目最厚的一层。它的厚度不是架构问题——
六个世界各自独立、互不 import，是"领域本身的复杂度"，不是"耦合"。

见 `docs/MAP.md` 查"改 X 动哪里"。
"""
