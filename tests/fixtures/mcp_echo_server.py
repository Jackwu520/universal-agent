"""测试用的最小 MCP server（stdio / 行分隔 JSON-RPC）。

故意**不用官方 SDK**：客户端必须能对接"任何按协议说话的进程"，
用 SDK 写 fixture 会把 SDK 的行为当成协议本身。
"""

from __future__ import annotations

import json
import sys


def reply(request_id: object, result: object) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        method = message.get("method")
        if method == "notifications/initialized":
            continue
        if method == "initialize":
            reply(
                message.get("id"),
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "echo", "version": "0.1"},
                },
            )
        elif method == "tools/list":
            reply(
                message.get("id"),
                {
                    "tools": [
                        {
                            "name": "echo",
                            "description": "echo text back",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"],
                            },
                        },
                        {
                            "name": "fail",
                            "description": "always fails",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                    ]
                },
            )
        elif method == "tools/call":
            params = message.get("params") or {}
            arguments = params.get("arguments") or {}
            if params.get("name") == "echo":
                reply(
                    message.get("id"),
                    {
                        "content": [{"type": "text", "text": f"echo:{arguments.get('text', '')}"}],
                        "isError": False,
                    },
                )
            else:
                reply(
                    message.get("id"),
                    {"content": [{"type": "text", "text": "boom"}], "isError": True},
                )
        else:
            sys.stdout.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32601, "message": "method not found"},
                    }
                )
                + "\n"
            )
            sys.stdout.flush()


if __name__ == "__main__":
    main()
