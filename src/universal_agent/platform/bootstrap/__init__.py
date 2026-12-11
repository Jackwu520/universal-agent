"""组合根：把各层实例拼成一个能对话的 Agent。

这是**唯一**知道"这是一个产品"的包：它读配置、装世界、选 profile。
下面任何一层都不 import 它——唯一的例外是 `interfaces/` 的 `main()`
要调用 `Runtime.create()`，这条逆流边登记在 `tests/test_layering.py` 的 `BACK_EDGES` 里。

    application.py  Runtime.create()：装配的总入口（全项目最厚的单文件）
    profiles.py     Profile 是**数据**，Agent 从不知道它存在

其余入口按人怎么进来分，不在这个包里：
- 命令行 → `interfaces/cli/cli.py`
- HTTP   → `interfaces/api/app.py`
- 桌面   → `interfaces/desktop/desktop.py`
"""
