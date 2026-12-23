"""语音交互路由：`GET /voice/status`、`POST /voice/tts`、`WS /voice/stream`。

薄适配层：鉴权、参数校验与协议帧转换在这里，引擎加载 / 模型探测 / 会话状态机
在 `universal_agent.voice` 域内。录音与播放由浏览器负责，后端不访问音频设备。

协议契约（前后端共同遵守）：

- `GET /voice/status`（admin）：`enabled/available/reason/asr/tts/sample_rate/
  tts_sample_rate/speakers/missing`；不加载模型。
- `WS /voice/stream`：鉴权复用 admin 会话 cookie、query `token=` 或 header
  `x-ua-control-token`，无效时在 accept 之前 `close(4403)` 且不加载引擎；
  真实 uvicorn 会把它表现为握手阶段 HTTP 403（只有 TestClient 能看到 4403
  关闭码），安全语义一致：一律拒绝且不加载引擎。
  客户端 binary 帧 = 16kHz 单声道 PCM s16le（任意分片）；text 帧 JSON
  `{"type":"commit"}` / `{"type":"reset"}`。单连接累计音频上限 5 分钟
  （`MAX_SESSION_AUDIO_BYTES`），超限发 `BAD_AUDIO` 后直接断开。
  服务端 text JSON：`ready` / `partial`（仅文本变化时推）/ `final`（commit 后，
  空串也回）/ `error`（`UNAVAILABLE` | `ENGINE` | `BAD_AUDIO`）。
- `POST /voice/tts`（admin）body `{"text": str}`：200 `audio/wav`；空或 >1000 字
  400 `VOICE_BAD_TEXT`；配置的 `speaker_id` 越界 400 `VOICE_BAD_REQUEST`；
  未启用/不可用 503；引擎异常 500。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import threading
from typing import Any, cast

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel

from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.voice.errors import (
    VoiceBadAudioError,
    VoiceEngineError,
    VoiceUnavailableError,
)
from universal_agent.voice.models import ASR_SAMPLE_RATE
from universal_agent.voice.service import MAX_TTS_CHARS
from universal_agent.voice.session import VoiceSession, VoiceState

# 单帧音频上限（s16le 16kHz 单声道 32KB/s；1 MiB ≈ 32 秒）：防误传把内存打满。
MAX_AUDIO_FRAME_BYTES = 1_048_576
# 单连接累计音频上限：5 分钟 16kHz 单声道 s16le PCM（32KB/s × 300s ≈ 9.2 MiB）。
MAX_SESSION_AUDIO_BYTES = 5 * 60 * ASR_SAMPLE_RATE * 2
# 未授权时在 accept 前以该码关闭；Starlette/uvicorn 实际表现为握手 HTTP 403，
# TestClient 才能看到 4403 关闭码。
WS_BAD_AUTH_CODE = 4403

logger = logging.getLogger(__name__)


class TtsRequest(BaseModel):
    text: str = ""


def _service_of(deps: ApiDeps) -> Any:
    state = deps.state
    return getattr(state, "voice", None) if state is not None else None


def _service_or_503(deps: ApiDeps) -> Any:
    service = _service_of(deps)
    if service is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "VOICE_UNAVAILABLE", "message": "语音服务未装配"},
        )
    return service


def _reject_out_of_range_speaker(service: Any) -> None:
    """按模型 speakers.txt 的音色数校验配置里的 `speaker_id`，越界直接 400。

    真实 sherpa VITS 引擎遇到越界 `sid` 只会打印警告并静默回退到 sid=0，
    不会抛错；`status()` 只做文件探测（不加载引擎），其 `speakers` 与引擎
    `num_speakers` 一致（当前 aishell3 模型为 174）。探测不到时跳过交给引擎。
    """
    settings = getattr(service, "settings", None)
    speaker_id = getattr(settings, "voice_tts_speaker_id", None)
    status_fn = getattr(service, "status", None)
    if not isinstance(speaker_id, int) or isinstance(speaker_id, bool) or not callable(status_fn):
        return
    status = status_fn()
    speakers = status.get("speakers") if isinstance(status, dict) else None
    if not isinstance(speakers, int) or isinstance(speakers, bool) or speakers <= 0:
        return
    if 0 <= speaker_id < speakers:
        return
    raise HTTPException(
        status_code=400,
        detail={
            "code": "VOICE_BAD_REQUEST",
            "message": f"合成说话人编号越界：{speaker_id}（有效范围 0..{speakers - 1}）",
        },
    )


def _presented_ws_token(websocket: WebSocket) -> str:
    """WS 凭据三个来源：query `token=`、header `x-ua-control-token`、admin cookie。"""
    for candidate in (
        websocket.query_params.get("token"),
        websocket.headers.get("x-ua-control-token"),
        websocket.cookies.get("ua_admin"),
    ):
        if candidate:
            return str(candidate)
    return ""


def _ws_authorized(websocket: WebSocket, state: Any) -> bool:
    """与 `_require_admin` 同一管理凭据的常量时间比较；空凭据一律拒绝。"""
    expected = str(getattr(state, "admin_token", "") or "")
    presented = _presented_ws_token(websocket)
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented, expected)


def _parse_command(raw: str) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    await websocket.send_json({"type": "error", "code": code, "message": message})


def register_voice_routes(api: Any, deps: ApiDeps, admin_dependencies: list[Any]) -> None:
    """把语音路由挂到 FastAPI 应用；服务实例来自 `deps.state.voice`。"""
    router = APIRouter()

    @router.get("/voice/status", dependencies=admin_dependencies)
    async def voice_status() -> dict[str, Any]:
        return cast(dict[str, Any], _service_or_503(deps).status())

    @router.post("/voice/tts", dependencies=admin_dependencies)
    async def voice_tts(payload: TtsRequest) -> Response:
        text = payload.text
        if not text.strip():
            raise HTTPException(
                status_code=400,
                detail={"code": "VOICE_BAD_TEXT", "message": "合成文本不能为空"},
            )
        if len(text) > MAX_TTS_CHARS:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "VOICE_BAD_TEXT",
                    "message": f"合成文本不能超过 {MAX_TTS_CHARS} 字",
                },
            )
        service = _service_or_503(deps)
        _reject_out_of_range_speaker(service)
        try:
            # 合成是 CPU 密集同步调用（生成 + WAV 打包），放到线程里避免堵事件循环。
            audio: bytes = await asyncio.to_thread(service.synthesize, text)
        except VoiceUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "VOICE_UNAVAILABLE", "message": str(exc)},
            ) from exc
        except VoiceEngineError as exc:
            raise HTTPException(
                status_code=500,
                detail={"code": "VOICE_ENGINE_ERROR", "message": str(exc)},
            ) from exc
        except ValueError as exc:
            # 空 / 超长文本已在上面先行校验；走到这里的是合成参数越界等坏请求。
            raise HTTPException(
                status_code=400,
                detail={"code": "VOICE_BAD_REQUEST", "message": f"语音请求参数无效：{exc}"},
            ) from exc
        except Exception as exc:  # 引擎内部未预期异常同样按 500 处理
            raise HTTPException(
                status_code=500,
                detail={"code": "VOICE_ENGINE_ERROR", "message": f"语音合成失败：{exc}"},
            ) from exc
        return Response(content=audio, media_type="audio/wav")

    @router.websocket("/voice/stream")
    async def voice_stream(websocket: WebSocket) -> None:
        state = deps.state
        if state is None or not _ws_authorized(websocket, state):
            # 未鉴权：不 accept 业务帧、不加载引擎。在 accept 前 close(4403) 在真实
            # uvicorn 下表现为握手 HTTP 403（TestClient 才看到 4403），语义不变。
            await websocket.close(code=WS_BAD_AUTH_CODE)
            return
        await websocket.accept()
        service = getattr(state, "voice", None)
        if service is None:
            await _send_error(websocket, "UNAVAILABLE", "语音服务未装配")
            await websocket.close(code=1011)
            return
        # 引擎懒加载放到线程：加载 ~0.8s，不得阻塞事件循环。
        try:
            stream = await asyncio.to_thread(service.open_asr_stream)
        except VoiceUnavailableError as exc:
            await _send_error(websocket, "UNAVAILABLE", str(exc))
            await websocket.close(code=1011)
            return
        except Exception as exc:
            await _send_error(websocket, "UNAVAILABLE", f"语音识别引擎加载失败：{exc}")
            await websocket.close(code=1011)
            return

        session = VoiceSession()
        session.begin()
        last_partial = ""
        received_bytes = 0
        try:
            await websocket.send_json({"type": "ready", "sample_rate": ASR_SAMPLE_RATE})
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                audio = message.get("bytes")
                if audio is not None:
                    received_bytes += len(audio)
                    if received_bytes > MAX_SESSION_AUDIO_BYTES:
                        # 累计超限：直接发 error 并断开（不尝试出 final），由 finally 释放流。
                        await _send_error(websocket, "BAD_AUDIO", "音频过长")
                        await websocket.close(code=1000)
                        break
                    text = await _feed_audio(websocket, audio, session, stream)
                    if text is not None and text != last_partial:
                        last_partial = text
                        await websocket.send_json({"type": "partial", "text": text})
                    continue
                raw = message.get("text")
                if raw is None:
                    continue
                command = _parse_command(raw)
                if command is None:
                    await _send_error(websocket, "BAD_AUDIO", "控制帧不是合法 JSON")
                    continue
                kind = command.get("type")
                if kind == "commit":
                    final = ""
                    if session.state is VoiceState.LISTENING:
                        try:
                            final = await asyncio.to_thread(session.commit, stream)
                        except Exception as exc:
                            session.begin()
                            await _send_error(websocket, "ENGINE", f"语音识别失败：{exc}")
                            continue
                    # 出 final 后自动回到 listening：下一句音频无需重新握手。
                    session.begin()
                    last_partial = ""
                    # 观测：只记字节数与文本长度，不落音频与转写原文。
                    logger.info(
                        "voice ws commit: audio_bytes=%d final_chars=%d",
                        received_bytes,
                        len(final),
                    )
                    await websocket.send_json({"type": "final", "text": final})
                elif kind == "reset":
                    session.interrupt()
                    try:
                        await asyncio.to_thread(stream.reset)
                    except Exception as exc:
                        await _send_error(websocket, "ENGINE", f"重置识别流失败：{exc}")
                    session.begin()
                    last_partial = ""
        except WebSocketDisconnect:
            # 客户端断开：统一走 finally 释放流资源。
            pass
        finally:
            session.close()
            await _close_stream(stream)

    api.include_router(router)


async def _feed_audio(
    websocket: WebSocket, audio: bytes, session: VoiceSession, stream: Any
) -> str | None:
    """在线程里喂一帧音频，返回当前 partial（None = 被忽略或已发 error 帧）。"""
    if len(audio) > MAX_AUDIO_FRAME_BYTES:
        await _send_error(websocket, "BAD_AUDIO", "单帧音频过大")
        return None
    if not audio:
        return None
    try:
        return await asyncio.to_thread(session.feed, audio, stream)
    except VoiceBadAudioError as exc:
        await _send_error(websocket, "BAD_AUDIO", str(exc))
    except Exception as exc:
        await _send_error(websocket, "ENGINE", f"语音识别失败：{exc}")
    return None


async def _close_stream(stream: Any) -> None:
    """断开时释放引擎流，且保证 close 一定会被调用。

    不直接写 `await asyncio.to_thread(stream.close)`：处理协程在 await 挂起时若被
    取消（TestClient 退出 ws 上下文会先发 disconnect 再立刻取消；服务端关停同理），
    取消会在 `to_thread` 提交任务之前抢先抛出，close 就从未执行、引擎流泄漏。
    这里先同步起一条关闭线程（不依赖事件循环存活），再等待它完成；等不到/被取消
    也只是提前返回，线程本身照常把 close 跑完。
    """
    done = threading.Event()

    def _run() -> None:
        try:
            with contextlib.suppress(Exception):
                stream.close()
        finally:
            done.set()

    threading.Thread(target=_run, name="ua-voice-stream-close", daemon=True).start()
    with contextlib.suppress(Exception):
        await asyncio.to_thread(done.wait, 5.0)


__all__ = [
    "MAX_AUDIO_FRAME_BYTES",
    "MAX_SESSION_AUDIO_BYTES",
    "WS_BAD_AUTH_CODE",
    "TtsRequest",
    "register_voice_routes",
]
