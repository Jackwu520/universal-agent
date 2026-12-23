"""用户与设备入口。

依赖方向：可以向下依赖任何分区，并调用 `bootstrap` 的 `Runtime.create()`
（这条逆流边登记在 `tests/test_layering.py` 的 `BACK_EDGES` 里）。
它只做翻译与转发，不放业务逻辑。

    cli/            命令行入口——最薄的一个
    api/            HTTP API + SSE 流式对话
    desktop/        桌面窗口：一个进程里同时跑后端和 WebView
    voice/          语音交互路由  —— /voice/status、WS /voice/stream、POST /voice/tts（薄适配层）
    device_gateway/ 终端设备通信  —— 预留，当前无实现
    notifications/  通知推送      —— 预留，当前无实现
"""
