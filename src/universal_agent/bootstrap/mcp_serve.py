"""MCP 服务端装配入口（bootstrap 层）。

`mcp.server.McpServer` 自身不依赖 Runtime；把它接上 Runtime 的工具注册表、执行器与
服务袋是组合根的职责。这里只做三件事：

1. 建一个专用会话（`mcp-serve`），让工具拿到 session_id 做审计与会话互访；
2. 用 `runtime._turn_deps(...)` 造执行器与服务袋——与 CLI/API 同一份装配，权限档位、
   审批缺省、结果预算等口径不分叉。`approver=None` 表示无交互审批宿主：任何 ASK
   决策由执行器 fail-closed 拒绝（`TOOL_DENIED`）；
3. 把 `ToolContext` 交给 `McpServer`，由它按行处理 stdio 上的 JSON-RPC。

CLI 的 `mcp-serve` 子命令调用 `serve_mcp(settings)`：创建 Runtime → 建服务端 →
读 stdin 直到 EOF → 关闭 Runtime。
"""

from __future__ import annotations

from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.mcp.server import McpServer
from universal_agent.tool.types import ToolContext

MCP_SESSION_TITLE = "mcp-serve"


async def build_mcp_server(runtime: Runtime, *, profile: str = "default") -> McpServer:
    """用单个会话把 Runtime 的工具集装成 MCP 服务端（不启动 IO 循环）。"""
    log = await runtime.new_session(title=MCP_SESSION_TITLE)
    executor, services, _cfg = runtime._turn_deps(
        log,
        approver=None,
        permission=None,
        bus=None,
        profile=profile,
        tools=None,
        allow_subagents=True,
        max_steps=None,
        config=None,
        subject="mcp",
    )
    context = ToolContext(
        session_id=str(log.session_id),
        turn=0,
        step=0,
        services=services,
        meta={"source": "mcp"},
    )
    return McpServer(executor, context=context)


async def serve_mcp(settings: Settings) -> int:
    """stdin/stdout 上跑一轮 MCP 服务，直到客户端关闭输入。"""
    runtime = await Runtime.create(settings)
    try:
        server = await build_mcp_server(runtime)
        await server.serve_stdio()
        return 0
    finally:
        await runtime.close()


__all__ = ["MCP_SESSION_TITLE", "build_mcp_server", "serve_mcp"]
