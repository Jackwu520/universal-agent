"""语音交互路由（HTTP + WebSocket）契约测试。

路由只做协议翻译：用桩服务替代真实引擎，覆盖 400/503/500 映射、WS 鉴权拒绝
（TestClient 下可见 4403 关闭码；真实 uvicorn 在 accept 前关闭表现为握手 HTTP 403）、
ready → partial → final 流程、累计音频上限与断开释放。
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.interfaces.voice.routes import register_voice_routes
from universal_agent.voice.errors import VoiceEngineError
from universal_agent.voice.service import VOICE_DISABLED_REASON, VoiceService

ADMIN_TOKEN = "voice-test-admin-token"
LOOPBACK = ("127.0.0.1", 50000)


class _FakeStream:
    def __init__(self) -> None:
        self.fed: list[bytes] = []
        self.partial_text = "你好"
        self.final_text = "你好世界"
        self.reset_calls = 0
        self.closed = False
        # 关闭发生在服务端清理线程里，用事件等待而不是固定时长轮询（CI 负载下会误判）。
        self.closed_event = threading.Event()

    def feed_pcm16(self, pcm: bytes) -> None:
        self.fed.append(pcm)

    def partial(self) -> str:
        return self.partial_text

    def finalize(self) -> str:
        return self.final_text

    def reset(self) -> None:
        self.reset_calls += 1
        self.partial_text = ""

    def close(self) -> None:
        self.closed = True
        self.closed_event.set()


class _StubService:
    """满足路由所需的最小服务接口（status / synthesize / open_asr_stream）。"""

    def __init__(
        self,
        stream: _FakeStream | None = None,
        *,
        synthesize_result: bytes = b"",
        synthesize_error: Exception | None = None,
        settings: Any = None,
    ) -> None:
        self.stream = stream if stream is not None else _FakeStream()
        self.synthesize_result = synthesize_result
        self.synthesize_error = synthesize_error
        self.settings = settings
        self.opened = 0
        self.synthesize_calls: list[str] = []

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "available": True,
            "reason": "ok",
            "asr": "asr",
            "tts": "tts",
            "sample_rate": 16000,
            "tts_sample_rate": 8000,
            "speakers": 174,
            "missing": [],
        }

    def open_asr_stream(self) -> _FakeStream:
        self.opened += 1
        return self.stream

    def synthesize(self, text: str) -> bytes:
        self.synthesize_calls.append(text)
        if self.synthesize_error is not None:
            raise self.synthesize_error
        return self.synthesize_result


def _build_app(service: Any, *, admin_token: str = ADMIN_TOKEN) -> FastAPI:
    state = SimpleNamespace(admin_token=admin_token, voice=service)
    deps = ApiDeps(state=state, get_runtime=lambda: None, resident=None, open_session=None)
    app = FastAPI()
    register_voice_routes(app, deps, [])
    return app


def _disabled_settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
    )


# g) /voice/tts 空文本与超长文本 400


def test_voice_tts_rejects_empty_and_oversized_text() -> None:
    service = _StubService(synthesize_result=b"RIFFfake")
    app = _build_app(service)
    with TestClient(app, client=LOOPBACK) as client:
        assert client.post("/voice/tts", json={"text": ""}).status_code == 400
        assert client.post("/voice/tts", json={"text": "   "}).status_code == 400
        assert client.post("/voice/tts", json={"text": "字" * 1001}).status_code == 400
        assert client.post("/voice/tts", json={}).status_code == 400
        assert service.synthesize_calls == []
        # 1000 字是合法上界。
        ok = client.post("/voice/tts", json={"text": "字" * 1000})
        assert ok.status_code == 200


# g2) /voice/tts 配置的 speaker_id 越界 400 VOICE_BAD_REQUEST（不泄露内部堆栈）


def test_voice_tts_rejects_out_of_range_speaker_id() -> None:
    service = _StubService(
        synthesize_result=b"RIFFfake",
        settings=SimpleNamespace(voice_tts_speaker_id=174),
    )
    with TestClient(_build_app(service), client=LOOPBACK) as client:
        over = client.post("/voice/tts", json={"text": "你好"})
        assert over.status_code == 400
        detail = over.json()["detail"]
        assert detail["code"] == "VOICE_BAD_REQUEST"
        assert "说话人编号越界" in detail["message"] and "174" in detail["message"]
        assert "Traceback" not in over.text

        # 负数同样越界（Settings 正常加载会拒绝负数，这里覆盖绕过配置校验的路径）。
        service.settings = SimpleNamespace(voice_tts_speaker_id=-1)
        negative = client.post("/voice/tts", json={"text": "你好"})
        assert negative.status_code == 400
        assert negative.json()["detail"]["code"] == "VOICE_BAD_REQUEST"

        # 上界内（speakers - 1 = 173）放行。
        service.settings = SimpleNamespace(voice_tts_speaker_id=173)
        ok = client.post("/voice/tts", json={"text": "你好"})
        assert ok.status_code == 200
    assert service.synthesize_calls == ["你好"]

    # 服务层直接抛 ValueError（合成参数越界）时也映射为 400 VOICE_BAD_REQUEST。
    failing = _StubService(synthesize_error=ValueError("合成说话人编号越界"))
    with TestClient(_build_app(failing), client=LOOPBACK) as client:
        resp = client.post("/voice/tts", json={"text": "你好"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "VOICE_BAD_REQUEST"
    assert "Traceback" not in resp.text


# h) /voice/tts 未启用 503 + code VOICE_UNAVAILABLE；/voice/status 同步反映


def test_voice_tts_unavailable_when_disabled(tmp_path: Path) -> None:
    app = _build_app(VoiceService(_disabled_settings(tmp_path)))
    with TestClient(app, client=LOOPBACK) as client:
        resp = client.post("/voice/tts", json={"text": "你好"})
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["code"] == "VOICE_UNAVAILABLE"
        assert detail["message"] == VOICE_DISABLED_REASON

        status = client.get("/voice/status")
        assert status.status_code == 200
        body = status.json()
        assert body["enabled"] is False
        assert body["available"] is False
        assert body["reason"] == VOICE_DISABLED_REASON
        assert body["sample_rate"] == 16000
        assert body["missing"] == []


def test_voice_tts_maps_engine_error_to_500_and_success_to_wav() -> None:
    failing = _StubService(synthesize_error=VoiceEngineError("引擎炸了"))
    with TestClient(_build_app(failing), client=LOOPBACK) as client:
        resp = client.post("/voice/tts", json={"text": "你好"})
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert detail["code"] == "VOICE_ENGINE_ERROR"
    assert "引擎炸了" in detail["message"]

    payload = b"RIFF\x00\x00\x00\x00WAVEfmt "
    ok_service = _StubService(synthesize_result=payload)
    with TestClient(_build_app(ok_service), client=LOOPBACK) as client:
        ok = client.post("/voice/tts", json={"text": "你好"})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("audio/wav")
    assert ok.content == payload
    assert ok_service.synthesize_calls == ["你好"]


# i) WS 无凭证 / 错凭证被拒（TestClient 可见 4403；真实 uvicorn 下为握手 403），且不得加载引擎


def test_voice_stream_rejects_missing_or_wrong_credentials() -> None:
    service = _StubService()
    app = _build_app(service)
    with TestClient(app, client=LOOPBACK) as client:
        with pytest.raises(WebSocketDisconnect) as no_token:
            with client.websocket_connect("/voice/stream"):
                pass
        assert no_token.value.code == 4403

        with pytest.raises(WebSocketDisconnect) as wrong:
            with client.websocket_connect("/voice/stream?token=wrong-token"):
                pass
        assert wrong.value.code == 4403

        with pytest.raises(WebSocketDisconnect) as wrong_header:
            with client.websocket_connect(
                "/voice/stream", headers={"x-ua-control-token": "wrong-token"}
            ):
                pass
        assert wrong_header.value.code == 4403
    assert service.opened == 0


# i2) WS 非回环来源：即使带对管理凭据也拒（与 /terminal/stream 同一口径），且不得加载引擎


def test_voice_stream_rejects_non_loopback_even_with_valid_token() -> None:
    service = _StubService()
    app = _build_app(service)
    remote_client = ("203.0.113.9", 50000)
    with TestClient(app, client=remote_client) as remote:
        with pytest.raises(WebSocketDisconnect) as query_token:
            with remote.websocket_connect(f"/voice/stream?token={ADMIN_TOKEN}"):
                pass
        assert query_token.value.code == 4403

        with pytest.raises(WebSocketDisconnect) as header_token:
            with remote.websocket_connect(
                "/voice/stream", headers={"x-ua-control-token": ADMIN_TOKEN}
            ):
                pass
        assert header_token.value.code == 4403
    assert service.opened == 0
    assert service.stream.closed is False


# j) WS 有凭证：ready → PCM partial → commit final → reset；断开释放流


def test_voice_stream_ready_partial_commit_final() -> None:
    stream = _FakeStream()
    service = _StubService(stream)
    app = _build_app(service)
    pcm = b"\x00\x00" * 160
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(f"/voice/stream?token={ADMIN_TOKEN}") as ws:
            assert ws.receive_json() == {"type": "ready", "sample_rate": 16000}

            # 任意分片推流：partial 只在文本变化时推一次。
            ws.send_bytes(pcm[:100])
            ws.send_bytes(pcm[100:])
            assert ws.receive_json() == {"type": "partial", "text": "你好"}
            ws.send_bytes(pcm)  # 文本不变：不推 partial

            ws.send_json({"type": "commit"})
            assert ws.receive_json() == {"type": "final", "text": "你好世界"}
            assert b"".join(stream.fed) == pcm[:100] + pcm[100:] + pcm

            # final 后自动回到 listening，下一句无需重连。
            stream.partial_text = "第二句"
            ws.send_bytes(pcm)
            assert ws.receive_json() == {"type": "partial", "text": "第二句"}

            # reset 丢弃当前状态；随后的 commit 仍在同一连接上回 final。
            ws.send_json({"type": "reset"})
            ws.send_json({"type": "commit"})
            assert ws.receive_json() == {"type": "final", "text": "你好世界"}
            assert stream.reset_calls == 1

        # header 凭据同样可用。
        with client.websocket_connect(
            "/voice/stream", headers={"x-ua-control-token": ADMIN_TOKEN}
        ) as ws:
            assert ws.receive_json()["type"] == "ready"
    assert service.opened == 2

    assert stream.closed_event.wait(10.0) is True, "断开后应释放识别流"
    assert stream.closed is True


# j2) 单连接累计音频字节上限：超限发 BAD_AUDIO「音频过长」、直接断开并释放流


def test_voice_stream_rejects_oversized_session_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import universal_agent.interfaces.voice.routes as routes_module

    monkeypatch.setattr(routes_module, "MAX_SESSION_AUDIO_BYTES", 8)
    stream = _FakeStream()
    service = _StubService(stream)
    with TestClient(_build_app(service), client=LOOPBACK) as client:
        with client.websocket_connect(f"/voice/stream?token={ADMIN_TOKEN}") as ws:
            assert ws.receive_json() == {"type": "ready", "sample_rate": 16000}
            ws.send_bytes(b"\x01\x00" * 2)  # 4 字节，累计未超限
            assert ws.receive_json() == {"type": "partial", "text": "你好"}
            ws.send_bytes(b"\x02\x00" * 3)  # 累计 10 字节 > 8：该帧不再送入引擎
            assert ws.receive_json() == {
                "type": "error",
                "code": "BAD_AUDIO",
                "message": "音频过长",
            }
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    assert stream.closed_event.wait(10.0) is True, "超限断开后应释放识别流"
    assert stream.closed is True
    assert len(stream.fed) == 1


# 主应用接线：create_app 注册 /voice/* 并挂 state.voice（/voice/status 走 _ADMIN）


def test_create_app_wires_voice_routes_and_admin_auth(tmp_path: Path) -> None:
    from universal_agent.interfaces.api.app import create_app

    app = create_app(_disabled_settings(tmp_path))
    client = TestClient(app, client=LOOPBACK)

    assert client.get("/voice/status").status_code == 403
    denied = client.post("/voice/tts", json={"text": "你好"})
    assert denied.status_code == 403

    headers = {"x-ua-control-token": app.state.admin_token}
    resp = client.get("/voice/status", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False
    assert body["available"] is False
    assert body["reason"] == VOICE_DISABLED_REASON

    tts = client.post("/voice/tts", json={"text": "你好"}, headers=headers)
    assert tts.status_code == 503
    assert tts.json()["detail"]["code"] == "VOICE_UNAVAILABLE"
