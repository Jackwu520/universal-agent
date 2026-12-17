"""FE-03 联调用的本地观测代理：转发真实 LLM 请求并记录每次调用的模型名。

用途只有一个：在不修改后端源码、不伪造模型的前提下，给「真实模型调用」留下
可核对的证据（尤其是 E2E-04 模型切换后新一轮请求到底发给了哪个 model）。

- 本代理**不做任何缓存、不生成任何回复、不改写请求体**：原样转发到上游并原样
  流式回传；上游失败时如实返回上游状态码与响应体。
- 每次请求追加一行 JSON 到 --log：{ts, method, path, model, stream, tools,
  messages, upstream_status, duration_ms, bytes}。不记录 Authorization 与正文。

独立运行：
    python frontend/e2e/fe03_llm_proxy.py --port 57899 \
        --upstream https://opencode.ai/inference/go/openai/v1 \
        --log frontend/e2e/out/fe03-run1/llm-proxy.jsonl
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

HOP_BY_HOP = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-authenticate",
    "proxy-authorization",
}


class ProxyState:
    def __init__(self, upstream: str, log_path: Path) -> None:
        self.upstream = upstream.rstrip("/")
        self.log_path = log_path
        self.lock = threading.Lock()
        self.client = httpx.Client(timeout=httpx.Timeout(300.0, connect=15.0), trust_env=True)

    def record(self, entry: dict) -> None:
        with self.lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def make_handler(state: ProxyState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _forward(self) -> None:
            started = time.monotonic()
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else None
            model = None
            stream = False
            tools = 0
            messages = 0
            if body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                    if isinstance(payload, dict):
                        model = payload.get("model")
                        stream = bool(payload.get("stream"))
                        tools = len(payload.get("tools") or [])
                        messages = len(payload.get("messages") or [])
                except Exception:  # noqa: BLE001
                    pass

            rel = self.path[len("/v1") :] if self.path.startswith("/v1") else self.path
            url = state.upstream + rel
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in HOP_BY_HOP and key.lower() != "authorization"
            }
            # 认证头不落日志，但要原样转发给上游。
            if "authorization" in {key.lower() for key in self.headers.keys()}:
                headers["Authorization"] = self.headers.get("authorization", "")

            entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
                "method": self.command,
                "path": self.path,
                "model": model,
                "stream": stream,
                "tools": tools,
                "messages": messages,
            }
            try:
                with state.client.stream(self.command, url, content=body, headers=headers) as response:
                    entry["upstream_status"] = response.status_code
                    self.send_response(response.status_code)
                    for key, value in response.headers.items():
                        low = key.lower()
                        if low in {"content-length", "transfer-encoding", "connection"}:
                            continue
                        self.send_header(key, value)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    total = 0
                    try:
                        for chunk in response.iter_raw():
                            if not chunk:
                                continue
                            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                            self.wfile.flush()
                            total += len(chunk)
                    finally:
                        try:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        except Exception:  # noqa: BLE001
                            pass
                    entry["bytes"] = total
            except Exception as exc:  # noqa: BLE001
                entry["error"] = f"{type(exc).__name__}: {exc}"
                try:
                    payload = json.dumps({"error": {"message": entry["error"]}}).encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception:  # noqa: BLE001
                    pass
            entry["duration_ms"] = int((time.monotonic() - started) * 1000)
            state.record(entry)

        do_POST = _forward
        do_GET = _forward

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=57899)
    parser.add_argument("--upstream", default="https://opencode.ai/inference/go/openai/v1")
    parser.add_argument("--log", default="frontend/e2e/out/fe03-run1/llm-proxy.jsonl")
    args = parser.parse_args()
    state = ProxyState(args.upstream, Path(args.log))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print(f"llm proxy listening on http://127.0.0.1:{args.port}/v1 -> {args.upstream}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
