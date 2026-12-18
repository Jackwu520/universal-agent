"""FE-04 联调用的脚本化 OpenAI 兼容模型服务（真实后端 + 模拟模型）。

用途：为 FE-04 产品接口层的前端端到端验收提供**确定性**的模型行为（审批强制确认、
任务暂停/取消、完成声明被核验拒绝等）。它不伪造后端：后端仍是真实源码启动的隔离
服务，模型调用仍然走真实的 OpenAI 兼容 HTTP 链路，只是把"模型"换成按脚本响应的
本地服务。

脚本选择：请求消息里最后一条含 `[[mock:<name>]]` 标记的 user 消息决定脚本；
步号 = 该标记消息之后的 assistant 消息数（同一轮内第几次调用模型）。
每次请求追加一行 JSON 到 --log（含 model/script/step/kind），供 E2E 核对。

独立运行：
    python frontend/e2e/fe04_mock_llm.py --port 57901 --log frontend/e2e/out/fe04/mock-llm.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MARKER_RE = re.compile(r"\[\[mock:([a-z0-9_]+)\]\]")

# 每个脚本是一串步骤：
#   {"text": str} / {"slow_text": str, "chunks": int, "delay": float}
#   {"tool": name, "arguments": {...}}
SCRIPTS: dict[str, list[dict[str, Any]]] = {
    "chat": [{"text": "FE-04 模拟模型回复：已收到你的消息。"}],
    "chat_a": [{"text": "FE-04 会话 A 的模拟回复。"}],
    "chat_b": [{"text": "FE-04 会话 B 的模拟回复。"}],
    "approval": [
        {"tool": "experience_confirm", "arguments": {"id": "exp_missing_id"}},
        {"tool": "experience_confirm", "arguments": {"id": "exp_missing_id"}},
        {"text": "两次经验确认调用均已结束。"},
    ],
    "slow": [{"slow_text": "慢速思考中……" * 40, "chunks": 70, "delay": 0.45}],
    "shell": [
        {"tool": "shell", "arguments": {"command": "ping -n 25 127.0.0.1", "timeout_s": 0}},
        {"text": "已在后台启动一个命令作业。"},
    ],
    "wrongfile": [
        {"tool": "write_file", "arguments": {"path": "result.txt", "content": "WRONG"}},
        {"tool": "get_goal", "arguments": {}},
        {"tool": "update_goal", "arguments": {"action": "complete"}},
        {"text": "已完成：result.txt 已写入。"},
    ],
    "writeok": [
        {"tool": "write_file", "arguments": {"path": "result.txt", "content": "OK"}},
        {"text": "已写入 result.txt。"},
    ],
    "complete": [
        {"tool": "get_goal", "arguments": {}},
        {"tool": "update_goal", "arguments": {"action": "complete"}},
        {"text": "已完成目标。"},
    ],
    "step1": [
        {"tool": "write_file", "arguments": {"path": "result.txt", "content": "OK"}},
        {"text": "第一步完成：已写入 result.txt。"},
    ],
    "step2": [
        {"tool": "get_goal", "arguments": {}},
        {"tool": "update_goal", "arguments": {"action": "complete"}},
        {"text": "第二步完成：已声明目标完成。"},
    ],
}

REVISION_RE = re.compile(r"修订\s*(\d+)")


def resolve_revision(messages: list[dict[str, Any]]) -> int:
    """从最近一次 get_goal 的工具结果里读回 revision（update_goal 的 CAS 必须带它）。"""
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        match = REVISION_RE.search(message_text(message))
        if match:
            return int(match.group(1))
    return 1


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def pick_script(model: str, messages: list[dict[str, Any]]) -> tuple[str, int]:
    last_index = -1
    name = ""
    for index, message in enumerate(messages):
        if message.get("role") != "user":
            continue
        match = MARKER_RE.search(message_text(message))
        if match:
            last_index = index
            name = match.group(1)
    if last_index < 0:
        # 无标记（如后台驱动轮次）：按模型名前缀选择脚本，步号 = 全局 assistant 消息数。
        for candidate in sorted(SCRIPTS, key=len, reverse=True):
            if model.startswith(candidate):
                step = sum(1 for message in messages if message.get("role") == "assistant")
                return candidate, step
        return "chat", 0
    if name not in SCRIPTS:
        return "chat", 0
    step = sum(
        1 for message in messages[last_index + 1 :] if message.get("role") == "assistant"
    )
    return name, step


class MockState:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.lock = threading.Lock()

    def record(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
    choice: dict[str, Any] = {"index": 0, "delta": delta}
    if finish is not None:
        choice["finish_reason"] = finish
    return f"data: {json.dumps({'choices': [choice]}, ensure_ascii=False)}\n\n".encode()


def make_handler(state: MockState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _write(self, payload: bytes) -> bool:
            try:
                self.wfile.write(payload)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                body = {}
            model = body.get("model") or ""
            messages = body.get("messages") or []
            script, step = pick_script(str(model), messages)
            steps = SCRIPTS[script]
            entry: dict[str, Any] = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
                "model": model,
                "script": script,
                "step": step,
                "path": self.path,
            }

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            if step >= len(steps):
                entry["kind"] = "fallback"
                ok = self._write(_chunk({"role": "assistant", "content": ""}))
                ok = ok and self._write(_chunk({"content": "（脚本已结束）"}))
                ok = ok and self._write(_chunk({}, "stop"))
                ok = ok and self._write(b"data: [DONE]\n\n")
                state.record(entry)
                return

            item = steps[step]
            if "slow_text" in item:
                entry["kind"] = "slow_text"
                text = str(item["slow_text"])
                chunks = int(item.get("chunks", 40))
                delay = float(item.get("delay", 0.4))
                size = max(1, len(text) // chunks)
                self._write(_chunk({"role": "assistant", "content": ""}))
                for start in range(0, len(text), size):
                    if not self._write(_chunk({"content": text[start : start + size]})):
                        entry["aborted"] = True
                        state.record(entry)
                        return
                    time.sleep(delay)
                self._write(_chunk({}, "stop"))
                self._write(b"data: [DONE]\n\n")
                state.record(entry)
                return

            if "tool" in item:
                entry["kind"] = "tool"
                entry["tool"] = item["tool"]
                call_id = f"call_{script}_{step}"
                name = str(item["tool"])
                tool_args = dict(item.get("arguments") or {})
                if name == "update_goal" and "revision" not in tool_args:
                    tool_args["revision"] = resolve_revision(messages)
                arguments = json.dumps(tool_args, ensure_ascii=False)
                self._write(
                    _chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": ""},
                                }
                            ],
                        }
                    )
                )
                for start in range(0, len(arguments), 8):
                    self._write(
                        _chunk(
                            {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": arguments[start : start + 8]},
                                    }
                                ]
                            }
                        )
                    )
                self._write(_chunk({}, "tool_calls"))
                self._write(b"data: [DONE]\n\n")
                state.record(entry)
                return

            entry["kind"] = "text"
            text = str(item.get("text", ""))
            self._write(_chunk({"role": "assistant", "content": ""}))
            for start in range(0, len(text), 6):
                self._write(_chunk({"content": text[start : start + 6]}))
            self._write(_chunk({}, "stop"))
            self._write(b"data: [DONE]\n\n")
            state.record(entry)

        def do_GET(self) -> None:  # noqa: N802
            payload = json.dumps({"object": "list", "data": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=57901)
    parser.add_argument("--log", default="frontend/e2e/out/fe04/mock-llm.jsonl")
    args = parser.parse_args()
    state = MockState(Path(args.log))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print(f"fe04 mock llm listening on http://127.0.0.1:{args.port}/v1", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
