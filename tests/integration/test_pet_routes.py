"""桌宠轨迹 SSE 集成测试：轨迹总线 → `trajectory_stream` 帧、会话过滤、心跳、断开退出，
以及 `/pet/trajectory` 路由挂载与管理凭据守卫。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import Depends, FastAPI, Header, HTTPException

from universal_agent.interfaces.api import routes_pet
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.interfaces.api.routes_pet import register_pet_routes, trajectory_stream
from universal_agent.kernel.trajectory import TrajectoryBus


class _FakeRequest:
    """只实现 `is_disconnected`：调用到第 N+1 次时报断开。"""

    def __init__(self, *, disconnected_after: int) -> None:
        self.calls = 0
        self.disconnected_after = disconnected_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self.calls > self.disconnected_after


def _events(chunks: list[bytes]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in chunks:
        text = raw.decode("utf-8").strip()
        assert text.startswith("data: ")
        frame = json.loads(text[len("data: ") :])
        assert frame["type"] == "pet/trajectory"
        out.append(frame["data"])
    return out


async def test_trajectory_stream_yields_events_after_since_then_ping_and_stops() -> None:
    bus = TrajectoryBus()
    first = bus.publish("click", {"x": 10, "y": 20}, session_id="s1")
    second = bus.publish("type", {"text": "hi"}, session_id="s1")

    request = _FakeRequest(disconnected_after=2)
    chunks = [
        raw
        async for raw in trajectory_stream(
            request,  # type: ignore[arg-type]
            bus=bus,
            since=first.seq - 1,
            poll_s=0.001,
            heartbeat_s=0.0005,
        )
    ]
    events = _events([raw for raw in chunks if raw.startswith(b"data: ")])
    assert [event["seq"] for event in events] == [first.seq, second.seq]
    assert events[0]["payload"] == {"x": 10, "y": 20}
    assert b": ping\n\n" in chunks
    assert request.calls == 3


async def test_trajectory_stream_filters_by_session_id() -> None:
    bus = TrajectoryBus()
    bus.publish("click", {"n": 1}, session_id="s1")
    bus.publish("click", {"n": 2}, session_id="s2")
    bus.publish("click", {"n": 3}, session_id="s1")

    request = _FakeRequest(disconnected_after=1)
    chunks = [
        raw
        async for raw in trajectory_stream(
            request,  # type: ignore[arg-type]
            session_id="s1",
            bus=bus,
            poll_s=0.001,
            heartbeat_s=60.0,
        )
    ]
    events = _events(chunks)
    assert [event["payload"]["n"] for event in events] == [1, 3]
    assert all(event["session_id"] == "s1" for event in events)


async def test_trajectory_stream_already_disconnected_yields_nothing() -> None:
    bus = TrajectoryBus()
    bus.publish("click", {})
    request = _FakeRequest(disconnected_after=0)
    chunks = [
        raw
        async for raw in trajectory_stream(request, bus=bus, poll_s=0.001)  # type: ignore[arg-type]
    ]
    assert chunks == []


def _guard(token: str | None = Header(default=None, alias="x-ua-control-token")) -> None:
    if token != "secret":
        raise HTTPException(status_code=403, detail="forbidden")


@pytest.fixture()
def pet_app() -> FastAPI:
    api = FastAPI()
    deps = ApiDeps(
        state=None,
        get_runtime=lambda: None,
        resident=None,  # type: ignore[arg-type]
        open_session=None,  # type: ignore[arg-type]
    )
    register_pet_routes(api, deps, [Depends(_guard)])
    return api


def test_route_is_registered_as_get_path(pet_app: FastAPI) -> None:
    paths = pet_app.openapi()["paths"]
    assert "/pet/trajectory" in paths
    assert "get" in paths["/pet/trajectory"]


async def test_route_requires_admin_token(pet_app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=pet_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/pet/trajectory")
        assert response.status_code == 403
        denied = await client.get(
            "/pet/trajectory", headers={"x-ua-control-token": "wrong"}
        )
        assert denied.status_code == 403


async def test_route_streams_frames_when_authorized(
    pet_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_stream(
        request: Any, *, session_id: str = "", since: int = 0
    ) -> AsyncIterator[bytes]:
        yield routes_pet.sse_frame("pet/trajectory", {"seq": 1, "kind": "click"}).encode()

    monkeypatch.setattr(routes_pet, "trajectory_stream", fake_stream)
    transport = httpx.ASGITransport(app=pet_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/pet/trajectory", params={"since": 0}, headers={"x-ua-control-token": "secret"}
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    frame = json.loads(response.text.strip()[len("data: ") :])
    assert frame == {"type": "pet/trajectory", "data": {"seq": 1, "kind": "click"}}
