"""Worlds：每一类可被作用的外部系统，各自一个包。

**这不是一层运行时，也不是一套接口。** 它是目录约定：

```text
extensions/worlds/<name>/   一个世界里的一切——资源、能做的事、怎么送达
extensions/capabilities/    与世界无关的通用工具运行时（read_file / shell / task / todo）
agent/kernel/  security/    真正跨 World 的基础设施，不许下沉到某个 world 里
```

三条规则（前两条由 `tests/architecture/test_layering.py` 机器检查）：

1. `worlds` 只能向下依赖 `agent/kernel`、`extensions/capabilities`、
   `agent/intelligence`、`security`；**不能** import `agent/runtime` / `agent/context` /
   `platform/bootstrap`——世界不该知道 Agent 怎么跑。
2. 各 world 之间**不允许互相 import**。`home` 的状态机被 `mobile` 直接引用，
   就再也说不清"改这个字段会影响到谁"。
3. 新增一个 world 只改装配处一处（`platform/bootstrap/application.py`），其余包不动。
   这是 World Phase 0 验证过的结论（D-034）。

现有六个世界：

    mobile/    安卓手机：adb / 控件树 / 动作验证 / 视觉定位 / 敏感判定（20 工具）
    home/      住宅设备：mock / MQTT / Home Assistant 三种后端（7 工具）
    music/     酷狗：读当前曲目 / 搜歌 / 送到可播页面（3 工具）
    news/      RSS 聚合：多源同题置顶，每源配额（1 工具）
    web/       匿名 HTTP 抓取，不执行 JS、不带登录态（1 工具）
    computer/  空壳：等第一个真实后端（看屏幕 / 动鼠标都还没有）

一个非世界的预留位（不进架构图的 world 列表）：
`contracts/` 放 World 统一契约，它只有 `__init__.py`，目前没有人 import。

为什么不是 `extensions/capabilities/tools/definitions/home.py`：那里是"内置工具"的平铺目录，
它回答"这个工具是不是内置的"；而一个 world 要回答的是"它操作的是什么系统、
状态归谁管、默认风险多大"。两件事混在一起之后，平铺目录会在接第三个世界时变成杂物间。
"""

__all__: list[str] = []
