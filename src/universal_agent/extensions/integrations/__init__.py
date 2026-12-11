"""外部系统集成：MCP、外部服务、协议适配。

依赖方向：`kernel` / `intelligence` / `security` / `capabilities`。

    mcp/        MCP 客户端（stdio 传输）
    providers/  把外部 HTTP 服务声明成工具包（Connector）
    plugins/    外部插件                —— 预留，当前无实现
    protocols/  MCP 之外的协议适配      —— 预留，当前无实现
"""
