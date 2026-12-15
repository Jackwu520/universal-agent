"""测试用的最小 MCP server（stdio / 行分隔 JSON-RPC）。

故意**不用官方 SDK**：客户端必须能对接"任何按协议说话的进程"，
用 SDK 写 fixture 会把 SDK 的行为当成协议本身。

四个工具覆盖客户端的四条分支：

- `echo` —— 纯文本往返；
- `fail` —— `isError=true`；
- `picture` —— `content` 里放一个 `image` 块（base64）。这是最容易写错的一条：
  客户端如果只捞 `type == "text"`，图就被静默丢掉了；
- `mixed` —— 文本 + 图片混排，用来验证"任何块都不许变成空"。

`--paginate` 让 `tools/list` 分两页返回（第二页靠 `nextCursor`），
用来验证客户端会跟随 cursor——只看第一页的实现会少装一半工具。

`--record PATH` 把收到的每条 JSON-RPC 请求追加写进文件：要断言"非法参数没有发出
`tools/call`"只能看真实线上消息，光看错误文案分不清"被拦住"和"发出去又报错"。

`--bad-schemas` 追加一批 `inputSchema` 各不相同的工具（合法的嵌套/引用/方言，以及
缺失、非对象、根类型错、未知方言、非法语法、远程引用、文件引用等坏 Schema），
用来验证工具级故障隔离与 Schema 安全边界。默认不加这个参数时工具集保持不变。
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import zlib


def reply(request_id: object, result: object) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def tiny_png() -> bytes:
    """现造一张 2x2 的红图，而不是藏一段 base64 常量。

    常量一旦抄错，症状是"客户端说图解码失败"——而人第一反应会去怀疑客户端。
    自己算出来的字节至少保证 fixture 这边是对的。
    """
    width = height = 2
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _tools_page_one() -> list[dict[str, object]]:
    return [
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


def _tools_page_two() -> list[dict[str, object]]:
    return [
        {
            "name": "picture",
            "description": "returns one image block",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "mixed",
            "description": "returns text and an image",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "slow",
            "description": "replies after a long pause (timeout attribution)",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]


def _schema_variant_tools() -> list[dict[str, object]]:
    """`--bad-schemas` 追加的工具：覆盖合法 Schema 形态与多种坏 Schema。"""
    return [
        {
            "name": "reflect",
            "description": "echo arguments back as JSON",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "count": {"type": "integer", "minimum": 1},
                    "mode": {"type": "string", "enum": ["fast", "slow"]},
                    "nested": {
                        "type": "object",
                        "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                        "required": ["tags"],
                        "additionalProperties": False,
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "local_ref",
            "description": "uses a local $defs reference",
            "inputSchema": {
                "type": "object",
                "properties": {"mode": {"$ref": "#/$defs/mode"}},
                "required": ["mode"],
                "$defs": {"mode": {"type": "string", "enum": ["a", "b"]}},
            },
        },
        {
            "name": "draft7_tool",
            "description": "declares draft-07 explicitly",
            "inputSchema": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
                "properties": {"value": {"type": "string", "minLength": 2}},
                "required": ["value"],
            },
        },
        {
            "name": "nested_id",
            "description": "contains a nested $id resource that references itself",
            "inputSchema": {
                "type": "object",
                "$defs": {
                    "sub": {
                        "$id": "https://example.test/sub",
                        "$defs": {"inner": {"type": "string", "minLength": 2}},
                        "type": "object",
                        "properties": {"x": {"$ref": "#/$defs/inner"}},
                        "required": ["x"],
                    }
                },
                "properties": {"wrapped": {"$ref": "#/$defs/sub"}},
                "required": ["wrapped"],
            },
        },
        {
            "name": "nullable_field",
            "description": "nullable is a non-standard annotation here",
            "inputSchema": {
                "type": "object",
                "properties": {"token": {"type": "string", "nullable": True}},
            },
        },
        {
            "name": "no_type",
            "description": "object schema without an explicit root type",
            "inputSchema": {"properties": {"value": {"type": "string"}}},
        },
        {"name": "bad_missing", "description": "missing inputSchema"},
        {
            "name": "bad_not_object",
            "description": "inputSchema is not an object",
            "inputSchema": "not-an-object",
        },
        {
            "name": "bad_root_type",
            "description": "root type is string",
            "inputSchema": {"type": "string"},
        },
        {
            "name": "bad_dialect",
            "description": "unsupported dialect",
            "inputSchema": {"$schema": "https://example.test/unknown", "type": "object"},
        },
        {
            "name": "bad_syntax",
            "description": "invalid keyword type",
            "inputSchema": {"type": "object", "properties": {"x": {"type": 123}}},
        },
        {
            "name": "bad_remote_ref",
            "description": "references another document",
            "inputSchema": {
                "type": "object",
                "properties": {"x": {"$ref": "https://example.test/schema.json"}},
            },
        },
        {
            "name": "bad_file_ref",
            "description": "references a local file",
            "inputSchema": {
                "type": "object",
                "properties": {"x": {"$ref": "file:///C:/Windows/win.ini"}},
            },
        },
    ]


def main(argv: list[str]) -> None:
    paginate = "--paginate" in argv
    extra = _schema_variant_tools() if "--bad-schemas" in argv else []
    record_path = argv[argv.index("--record") + 1] if "--record" in argv else None
    image_block = {
        "type": "image",
        "data": base64.b64encode(tiny_png()).decode("ascii"),
        "mimeType": "image/png",
    }

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if record_path is not None:
            with open(record_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(message, ensure_ascii=False) + "\n")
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
            params = message.get("params") or {}
            if not paginate:
                reply(
                    message.get("id"),
                    {"tools": _tools_page_one() + _tools_page_two() + extra},
                )
            elif params.get("cursor") is None:
                reply(
                    message.get("id"),
                    {"tools": _tools_page_one(), "nextCursor": "page-2"},
                )
            else:
                reply(message.get("id"), {"tools": _tools_page_two() + extra})
        elif method == "tools/call":
            params = message.get("params") or {}
            arguments = params.get("arguments") or {}
            name = params.get("name")
            if name == "echo":
                reply(
                    message.get("id"),
                    {
                        "content": [{"type": "text", "text": f"echo:{arguments.get('text', '')}"}],
                        "isError": False,
                    },
                )
            elif name == "picture":
                reply(message.get("id"), {"content": [image_block], "isError": False})
            elif name == "mixed":
                reply(
                    message.get("id"),
                    {
                        "content": [
                            {"type": "text", "text": "截图已生成"},
                            image_block,
                            {"type": "resource", "resource": {"uri": "file:///x", "text": "R"}},
                        ],
                        "isError": False,
                    },
                )
            elif name == "slow":
                import time

                time.sleep(5)
                reply(
                    message.get("id"),
                    {"content": [{"type": "text", "text": "finally"}], "isError": False},
                )
            elif name == "reflect":
                reply(
                    message.get("id"),
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(arguments, ensure_ascii=False, sort_keys=True),
                            }
                        ],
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
    main(sys.argv[1:])
