"""MCP 公共协议能力的行为对照测试（UA-CLEAN-01A）。

只收敛已证明相同的常量与盘符路径处理；客户端/服务端的 File URI **接受范围不同**
（客户端按 urlparse 严格校验 scheme/netloc 并拒绝 UNC，服务端只按前缀宽松解析），
本测试把两侧修前语义逐项冻结，确保公共模块不放大任何一侧的安全边界。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from universal_agent.mcp import client, server

# —— 修前参考实现：逐字来自 main 72b61b8 ——


def _ref_client_file_uri_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    raw = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:[/\\]", raw):
        raw = raw[1:]
    return Path(raw)


def _ref_server_file_uri_to_path(value: str) -> Path:
    if value.startswith("file://"):
        raw = value[len("file://") :]
        if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
            raw = raw[1:]
        return Path(unquote(raw))
    return Path(value)


URI_INPUTS = [
    "file:///tmp/a.txt",
    "file:///tmp/a%20b.txt",
    "file:///C:/work/a.txt",
    "file:///c:/work/a%20b.txt",
    "file:///C:\\work\\a.txt",
    "file://localhost/tmp/a.txt",
    "file://localhost/C:/work/a.txt",
    "file://remote-host/tmp/a.txt",
    "file://C:/work/a.txt",
    "file:///C:",
    "file://",
    "file:///",
    "https://example.com/a.txt",
    "data:text/plain,hi",
    "\\\\server\\share\\a.txt",
    "/tmp/a.txt",
    "C:/work/a.txt",
    "relative/a.txt",
    "",
]


def test_protocol_constants_match_frozen_values() -> None:
    assert client.PROTOCOL_VERSION == "2024-11-05"
    assert server.PROTOCOL_VERSION == "2024-11-05"


def test_client_and_server_file_uri_semantics_are_frozen() -> None:
    for value in URI_INPUTS:
        assert client._file_uri_path(value) == _ref_client_file_uri_path(value)
        assert server._file_uri_to_path(value) == _ref_server_file_uri_to_path(value)


def test_acceptance_range_difference_is_preserved_not_widened() -> None:
    """客户端拒绝而服务端宽松接受的差异必须原样保留。"""
    for value in (
        "file://remote-host/tmp/a.txt",
        "file://C:/work/a.txt",
        "https://example.com/a.txt",
        "\\\\server\\share\\a.txt",
    ):
        assert client._file_uri_path(value) is None
    assert server._file_uri_to_path("file://remote-host/tmp/a.txt") == _ref_server_file_uri_to_path(
        "file://remote-host/tmp/a.txt"
    )
    assert server._file_uri_to_path("C:/work/a.txt") == Path("C:/work/a.txt")
    assert client._file_uri_path("file:///tmp/a.txt") == Path("/tmp/a.txt")
    assert client._file_uri_path("file:///C:/work/a.txt") == Path("C:/work/a.txt")
