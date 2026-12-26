"""MCP 服务端真 stdio 子进程 + 外部客户端 roundtrip（13-14）。

入口核查：
- `src/universal_agent/bootstrap/mcp_serve.py` 只有 `serve_mcp(settings)`，没有
  `if __name__ == "__main__"`；因此 `python -m universal_agent.bootstrap.mcp_serve`
  是空操作，不能作为 stdio 服务端启动。
- 真实可启动入口是 `python -m universal_agent mcp-serve`
  （`src/universal_agent/__main__.py` → `interfaces/cli/cli.py:mcp_serve` →
  `bootstrap/mcp_serve.py:serve_mcp`），本测试起该真子进程。

帧格式说明：生产 `McpServer.serve_stdio()` 与 `McpClient._write()` 均按逐行
NDJSON JSON-RPC（`mcp/server.py:193`、`mcp/client.py:514`），不解析
`Content-Length` 头。故外部客户端按真实协议写帧；`Content-Length` 封装变体
记 NOT_RUN（阻塞点：生产服务端为行协议，且本任务禁止改生产源码）。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from universal_agent.mcp.protocol import PROTOCOL_VERSION

_TIMEOUT = 20.0


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    """把子进程全部状态钉在 tmp_path 内，并给一个永不联网的占位 LLM 配置。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("UA_") and key != "PYTHONPATH"
    }
    src = Path(__file__).resolve().parents[2] / "src"
    data = tmp_path / "data"
    env.update(
        {
            "PYTHONPATH": str(src),
            "UA_DATA_DIR": str(data),
            "UA_SKILLS_DIR": str(data / "skills"),
            "UA_MEMORY_FILE": str(data / "memory.jsonl"),
            "UA_MCP_SERVERS_FILE": str(data / "mcp.json"),
            "UA_LLM_BASE_URL": "http://127.0.0.1:1/v1",
            "UA_LLM_API_KEY": "mcp-subprocess-test-only",
            "UA_LLM_MODEL": "mcp-subprocess-test-only",
            "UA_LOG_LEVEL": "ERROR",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


class _StdioClient:
    """外部客户端：用真实 stdin/stdout 管道驱动 MCP 子进程，读帧带硬超时。"""

    def __init__(self, tmp_path: Path) -> None:
        self.frames: queue.Queue[str] = queue.Queue()
        self.stderr: list[str] = []
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "universal_agent", "mcp-serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tmp_path,
            env=_isolated_env(tmp_path),
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        stream = self.proc.stdout
        if stream is None:
            return
        for line in iter(stream.readline, ""):
            self.frames.put(line.rstrip("\r\n"))

    def _read_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        for line in iter(stream.readline, ""):
            self.stderr.append(line.rstrip("\r\n"))

    def _send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def request(
        self, request_id: int, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        try:
            frame = self.frames.get(timeout=_TIMEOUT)
        except queue.Empty as exc:
            raise AssertionError(
                f"MCP 子进程未在 {_TIMEOUT}s 内返回 {method}；stderr={self.stderr[-8:]}"
            ) from exc
        data = json.loads(frame)
        assert isinstance(data, dict), f"stdout 非 JSON 对象帧: {frame!r}"
        assert data.get("jsonrpc") == "2.0", f"stdout 非协议帧: {frame!r}"
        assert data.get("id") == request_id, f"响应 id 不匹配: {data!r}"
        return data

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def close_stdin(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()

    def wait(self, timeout: float = _TIMEOUT) -> int:
        return self.proc.wait(timeout=timeout)

    def assert_no_more_stdout(self) -> None:
        try:
            extra = self.frames.get(timeout=0.2)
        except queue.Empty:
            return
        raise AssertionError(f"stdout 出现额外非预期帧: {extra!r}")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def test_stdio_subprocess_read_file_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("hello mcp stdio\n", encoding="utf-8")
    client = _StdioClient(tmp_path)
    try:
        init = client.request(1, "initialize", {"protocolVersion": PROTOCOL_VERSION})
        assert init["result"] == {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "universal-agent", "version": "0.1.0"},
        }
        client.notify("notifications/initialized")

        listed = client.request(2, "tools/list")
        tools = listed["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert {"read_file", "list_dir", "shell"} <= names

        called = client.request(
            3, "tools/call", {"name": "read_file", "arguments": {"path": "sample.txt"}}
        )
        result = called["result"]
        assert result["isError"] is False
        assert result["content"][0]["type"] == "text"
        assert "hello mcp stdio" in result["content"][0]["text"]

        # 服务端未实现 shutdown：契约是明确的 METHOD_NOT_FOUND（-32601），
        # 随后由 exit 通知 + stdin EOF 结束进程。
        shutdown = client.request(4, "shutdown")
        assert shutdown["error"] == {"code": -32601, "message": "Method not found: shutdown"}
        client.notify("exit")
        client.close_stdin()
        assert client.wait() == 0
        client.assert_no_more_stdout()
    finally:
        client.close()


def test_stdio_subprocess_list_dir_roundtrip_and_eof_exit(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("x", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    client = _StdioClient(tmp_path)
    try:
        assert client.request(1, "initialize", {"protocolVersion": PROTOCOL_VERSION})["result"][
            "capabilities"
        ] == {"tools": {}}
        ping = client.request(2, "ping")
        assert ping["result"] == {}

        called = client.request(3, "tools/call", {"name": "list_dir", "arguments": {"path": "."}})
        result = called["result"]
        assert result["isError"] is False
        text = result["content"][0]["text"]
        assert "hello.txt" in text
        assert "sub/" in text

        # 不发送 exit，仅关闭 stdin（EOF）也应正常收尾。
        client.close_stdin()
        assert client.wait() == 0
        client.assert_no_more_stdout()
    finally:
        client.close()
