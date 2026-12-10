"""装配层：把各层实例拼成一个能对话的 Agent，并提供三个入口。

这是**唯一**知道"这是一个产品"的包：它读配置、装世界、选 profile、起 CLI / HTTP
/ 桌面窗口。下面任何一层都不 import 它。

    runtime.py      Runtime.create()：装配的总入口（全项目最厚的单文件）
    profiles.py     Profile 是**数据**，Agent 从不知道它存在
    config.py       Settings.load()：env + .env + 默认值
    cli.py          命令行入口（最薄的一个）
    api.py          HTTP API + SSE 流式对话
    desktop.py      桌面窗口：一个进程里同时跑后端和 WebView
    export.py       会话导出（markdown 给人读 / json 归档）
    summary.py      把一次工具调用压成一行人能读的摘要
"""
