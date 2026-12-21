"""MCP 外部工具资源边界薄适配的定向测试。"""

from __future__ import annotations

from pathlib import Path

from universal_agent.mcp.client import (
    _file_uri_path,
    _guard_mcp_payload,
)


def test_file_uri_inside_allowed_root(tmp_path: Path) -> None:
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF-1.4 test")
    denied = _guard_mcp_payload(
        {"uri": doc.as_uri()},
        allowed_uri_roots=[str(tmp_path)],
        allow_remote_uris=False,
    )
    assert denied is None


def test_file_uri_outside_allowed_root_is_denied(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.pdf"
    denied = _guard_mcp_payload(
        {"uri": outside.as_uri()},
        allowed_uri_roots=[str(tmp_path)],
        allow_remote_uris=False,
    )
    assert denied is not None
    assert denied.is_error is True


def test_remote_uri_denied_until_explicitly_allowed() -> None:
    payload = {"uri": "https://example.com/report.pdf"}
    denied = _guard_mcp_payload(
        payload,
        allowed_uri_roots=[],
        allow_remote_uris=False,
    )
    assert denied is not None
    assert (
        _guard_mcp_payload(
            payload,
            allowed_uri_roots=[],
            allow_remote_uris=True,
        )
        is None
    )


def test_file_uri_path_handles_windows_drive_letter() -> None:
    path = _file_uri_path("file:///E:/ua-extras/doc.pdf")
    assert path is not None
    assert str(path).lower().startswith("e:")
