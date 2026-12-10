"""小智设备（ESP32-S3）→ 本仓库 Agent 的协议桥。

它只做一件事：**冒充小智后端，让已经刷好小智固件的板子连到我们这边**。

为什么是这个形状
----------------
小智固件的启动流程是写死的：上电 → 连 WiFi → `POST {OTA_URL}` → 读响应里的
`websocket.url` → 连那个地址。板子连谁，完全由这条响应决定，与固件里的
服务器地址无关。所以"换后端"不需要重新烧录，只需要**控制这条响应**——
固件甚至支持在配网页面「进阶」里直接改 OTA 地址（NVS 里持久化）。

于是这里同时是两个东西：

1. `POST /xiaozhi/ota/`：假的 OTA。回一个 websocket 地址，把板子引过来。
2. `WS /xiaozhi/v1/`：真的协议端。握手之后，设备是 **MCP 服务端**，
   我们是 **MCP 客户端**——可以直接调它的工具（音量、状态、拍照）。

没有 ASR/TTS 也能用
-------------------
语音要走 Opus 音频帧 + 识别 + 合成，这三样本仓库都没有。但 MCP 是**纯文本
JSON-RPC**，走的是同一条 websocket 的文本帧，不碰音频。所以"Agent 操作这块
板子"这件事今天就能成立：模型调 `self.audio_speaker.set_volume`，板子真的变。

三个必须守的协议细节（写错了板子就静默重连，不给任何错误）
--------------------------------------------------------
1. **响应里必须省略 `mqtt` 对象**。文档写得很直白：存在 `mqtt` 就优先选 MQTT，
   哪怕它是空对象。要 websocket，就一个字都不能出现。
2. **响应里不能带 `activation`**。带了板子会进入激活轮询（码 + challenge），
   每轮十次、失败重试翻倍，表现为"连上了但什么都不发"。
3. **`firmware.version` 必须回过板子自己报的版本**，且 `url` 留空字符串。
   版本号比板子低或带了非空 url，都会触发一次真的 OTA 下载 + 重启。

用法
----
::

    .venv/Scripts/python.exe scripts/xiaozhi_bridge.py --public-host 192.168.191.1

`--public-host` 是**板子能访问到的本机地址**，不是 127.0.0.1。板子连的是电脑
开的热点，所以这里是热点的网关地址（`ipconfig` 里那块 "本地连接*" 的 IPv4）。

启动后：
1. 板子进入配网模式（首次上电或长按复位），手机连 `Xiaozhi-XXXX` 热点，
   打开 `192.168.4.1`，在「进阶」里把 OTA 地址填成 `http://<public-host>:8000/xiaozhi/ota/`；
2. 保存重启，看本脚本的日志：应该依次出现 `OTA 查询` → `websocket 已连接` → `hello` → `tools/list`。

不经 Agent 就能先验一遍：浏览器打开 `http://<public-host>:8000/xiaozhi/ota/`，
返回 JSON 说明 OTA 端活着。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

MCP_PROTOCOL = "2024-11-05"
"""走旧版 MCP 流程。

理由：旧版是 `initialize → tools/list`，新版省掉 initialize 但要带一整套
`_meta` 元数据。固件两版都支持，而这条桥的目的是**先看见板子有什么工具**，
旧版链路短、出错时日志更好读。等真的要用新版能力再升。
"""


def log(tag: str, message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}][{tag}] {message}", flush=True)


def _pretty(raw: str, limit: int = 800) -> str:
    """日志里打消息：能格式化就格式化，超长截断。

    截断是必要的：`tools/list` 的响应带几条工具就有两三千字节，全文会淹掉
    握手那几行——而握手才是排错时第一眼要看的东西。
    """
    try:
        text = json.dumps(json.loads(raw), ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, ValueError):
        text = raw
    return text if len(text) <= limit else text[:limit] + f"\n…[{len(text) - limit} 字符省略]"


class Bridge:
    """一次运行内的共享状态：谁连上来了、发现了哪些工具。

    只用内存，不做持久化。理由：这块桥的用途是**观察**，不是部署。板子一断，
    它报的工具就不可信了，留着上一轮的目录只会误导下一次调用。
    """

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self.device: dict[str, Any] = {}
        self.tools: list[dict[str, Any]] = []
        self.socket: WebSocket | None = None
        self.session_id = ""
        self._rpc_id = 100

    def next_id(self) -> int:
        """MCP 请求 ID 用整数自增。

        文档提到旧固件会忽略**字符串** ID——用整数可以同时喂新旧两版，不必分叉。
        """
        self._rpc_id += 1
        return self._rpc_id


bridge: Bridge

app = FastAPI(title="xiaozhi-bridge")


# —— 假 OTA ——
#
# 板子上电第一件事就是打这里。它把板子的身份（MAC / 板型 / 固件版本 / 能力）
# 完整报上来，所以这一条日志基本等于"设备自报家门"，比任何配置文档都准。


@app.post("/xiaozhi/ota/")
async def ota(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 板子偶尔会发空体，不该让它 500
        body = {}

    board = body.get("board") or {}
    app_info = body.get("application") or {}
    protocol = (body.get("protocol") or {}).get("features") or {}
    bridge.device = {
        "mac": request.headers.get("device-id", ""),
        "client_id": request.headers.get("client-id", ""),
        "user_agent": request.headers.get("user-agent", ""),
        "board": board.get("type", ""),
        "board_name": board.get("name", ""),
        "chip": body.get("chip_model_name", ""),
        "firmware": app_info.get("version", ""),
        "ip": board.get("ip", ""),
        "features": protocol,
    }
    log("ota", f"板子上门：{json.dumps(bridge.device, ensure_ascii=False)}")

    if not protocol.get("mcp"):
        log(
            "ota",
            "警告：这个固件没上报 features.mcp=true，说明它不提供设备 MCP 工具。"
            "桥仍然能连上，但只能收 hello 和音频帧，没法把板子变成可控设备。",
        )

    # 三条纪律见文件头。这里刻意用 dict 字面量而不是模型，方便一眼看出
    #"哪些字段是必须出现的、哪些是必须不出现的"。
    return JSONResponse(
        {
            "websocket": {"url": bridge.ws_url, "token": ""},
            "server_time": {
                "timestamp": int(time.time() * 1000),
                "timezone_offset": 480,  # UTC+8，向东为正的分钟数
            },
            "firmware": {"version": app_info.get("version", "0.0.0"), "url": ""},
        }
    )


@app.get("/xiaozhi/ota/")
async def ota_health() -> dict[str, Any]:
    """健康检查。

    固件用 GET 探活，但**不读**这里的正文当配置。人能看懂就够了，所以回可读信息
    而不是空 200——排错时第一件事就是"我的 URL 到底通不通"。
    """
    return {
        "ok": True,
        "websocket": bridge.ws_url,
        "device": bridge.device or "（还没有设备来过）",
        "tools": len(bridge.tools),
    }


# —— 真协议端 ——


@app.websocket("/xiaozhi/v1/")
async def xiaozhi_ws(ws: WebSocket) -> None:
    await ws.accept()
    bridge.socket = ws
    log("ws", f"websocket 已连接：{ws.client}")
    hello_replied = False
    audio_frames = 0

    try:
        while True:
            message = await ws.receive()

            if message["type"] == "websocket.disconnect":
                break

            # 二进制 = Opus 音频帧，60ms 一帧。不解码，只计数。
            # 它出现意味着板子真的在拾音（VAD 触发了），是很强的"设备活着"信号。
            payload = message.get("bytes")
            if payload is not None:
                audio_frames += 1
                if audio_frames in {1, 10, 100} or audio_frames % 500 == 0:
                    log("音频", f"已收到 {audio_frames} 帧 Opus，{len(payload)} 字节/帧")
                continue

            raw = message.get("text") or ""
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                log("ws", f"非 JSON 文本帧，忽略：{raw[:120]}")
                continue

            kind = data.get("type", "")
            if kind == "hello":
                bridge.session_id = uuid.uuid4().hex[:8]
                bridge.device.setdefault("audio", data.get("audio_params", {}))
                bridge.device.setdefault("features_hello", data.get("features", {}))
                log("hello", f"会话 {bridge.session_id}，能力 {data.get('features')}")
                await ws.send_json(
                    {
                        "type": "hello",
                        "version": 1,
                        "transport": "websocket",
                        "session_id": bridge.session_id,
                        "audio_params": {
                            "format": "opus",
                            "sample_rate": 16000,
                            "channels": 1,
                            "frame_duration": 60,
                        },
                    }
                )
                hello_replied = True
                # 握手一完成就去问工具目录。文档说直连 websocket 的后端也是在
                # 传输 hello 后再做 MCP 预热，所以这个顺序是协议要求的，不是巧合。
                await _mcp_initialize(ws)
                continue

            if kind == "mcp":
                await _on_mcp(ws, data)
                continue

            if kind == "listen":
                # 没有 ASR，这里只能观察。state=detect 说明唤醒词命中了；
                # start 表示开始上传音频。两者都不回包——回不了，也没有意义。
                log("listen", f"state={data.get('state')} mode={data.get('mode')} text={data.get('text', '')}")
                continue

            if kind == "abort":
                log("abort", f"设备打断，reason={data.get('reason')}")
                continue

            log("ws", f"未识别类型 {kind}：{_pretty(raw, 300)}")

    except WebSocketDisconnect:
        log("ws", f"连接断开（共 {audio_frames} 帧音频）")
    finally:
        bridge.socket = None
        if not hello_replied:
            log("ws", "这个连接从没发过 hello——检查板子固件的协议版本是否与本桥一致")


async def _mcp_initialize(ws: WebSocket) -> None:
    await ws.send_json(
        {
            "type": "mcp",
            "payload": {
                "jsonrpc": "2.0",
                "id": bridge.next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "universal-agent", "version": "0.1"},
                },
            },
        }
    )


async def _on_mcp(ws: WebSocket, data: dict[str, Any]) -> None:
    payload = data.get("payload") or {}
    result = payload.get("result")
    error = payload.get("error")
    method_hint = payload.get("id")

    if error:
        log("mcp", f"id={method_hint} 返回错误：{json.dumps(error, ensure_ascii=False)}")
        return

    if isinstance(result, dict) and "tools" in result:
        tools = result.get("tools") or []
        bridge.tools = tools
        log("mcp", f"板子报了 {len(tools)} 个工具：")
        for tool in tools:
            schema = tool.get("inputSchema") or {}
            props = ", ".join((schema.get("properties") or {}).keys()) or "无参数"
            print(f"    · {tool.get('name')}({props}) — {tool.get('description', '')}", flush=True)
        return

    if isinstance(result, dict) and "protocolVersion" in result:
        log("mcp", f"initialize 成功，协议 {result.get('protocolVersion')}，接下来拉工具目录")
        await ws.send_json(
            {
                "type": "mcp",
                "payload": {
                    "jsonrpc": "2.0",
                    "id": bridge.next_id(),
                    "method": "tools/list",
                    "params": {},
                },
            }
        )
        return

    if isinstance(result, dict) and "content" in result:
        # tools/call 的返回。content 是 [{type:text, text:...}] 数组。
        texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
        flag = "失败" if result.get("isError") else "成功"
        log("mcp", f"工具调用{flag}：{' | '.join(texts) or json.dumps(result, ensure_ascii=False)}")
        return

    log("mcp", f"未归类响应：{_pretty(json.dumps(data, ensure_ascii=False))}")


def main() -> int:
    parser = argparse.ArgumentParser(description="让小智设备连到本仓库 Agent 的协议桥")
    parser.add_argument("--public-host", required=True, help="板子能访问到的本机地址，如 192.168.191.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="0.0.0.0", help="监听地址；必须是 0.0.0.0，127.0.0.1 板子连不上")
    args = parser.parse_args()

    if args.public_host in {"127.0.0.1", "localhost"}:
        print("--public-host 不能是回环地址：那是板子看不到的地址。", file=sys.stderr)
        return 2

    global bridge
    bridge = Bridge(ws_url=f"ws://{args.public_host}:{args.port}/xiaozhi/v1/")

    log("启动", f"OTA  http://{args.public_host}:{args.port}/xiaozhi/ota/")
    log("启动", f"WS   {bridge.ws_url}")
    log("启动", "把上面那个 OTA 地址填进板子配网页面的「进阶」，保存并重启。")

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
