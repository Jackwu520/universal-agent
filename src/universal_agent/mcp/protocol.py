"""MCP 客户端与服务端共享的协议常量与无状态纯函数（UA-CLEAN-01A）。

只收敛已证明相同的部分：协议版本、JSON-RPC 版本字段、Windows 盘符 URI 的前导斜杠处理。
**不统一 File URI 的接受范围**：客户端按 `urlparse` 严格校验 scheme/netloc 并拒绝 UNC，
服务端按 `file://` 前缀宽松解析本地图片路径；两侧接受范围与安全边界保持原样。
"""

from __future__ import annotations

__all__ = ["JSONRPC_VERSION", "PROTOCOL_VERSION", "strip_drive_leading_slash"]

PROTOCOL_VERSION = "2024-11-05"
JSONRPC_VERSION = "2.0"


def strip_drive_leading_slash(raw: str) -> str:
    """`file:///C:/x` 解出的 `/C:/x` 去掉多余前导斜杠，得到 `C:/x`。

    两侧共用的仅是这段盘符规范化；调用方各自的 URI 语法校验（scheme/netloc/前缀）
    与本地路径授权检查保持独立，不得借本函数放宽接受范围。
    """
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        return raw[1:]
    return raw
