"""HTTP 服务层的持续任务驱动：服务在线时用户不用发请求，active 目标也会被继续推进。

这层测的是**产品行为**而不是纯判定：

- 用户离开界面（全程只读 GET）后，后台驱动自动完成目标并写通知；
- 后台轮次与用户消息共用同一条串行通道：跑的时候 `/messages`、`DELETE` 都是 409，
  `/cancel` 能真正停下后台轮次并把目标落成 paused；
- 服务重启（退出再起一个新进程/新 Runtime）后，上一轮 disposed 中止的目标仍为
  active，从下一轮继续执行，不重复已完成的轮次计数；
- 后台轮次走服务进程的审批通道：等审批时不动手，批准后执行，拒绝则落成等待授权的阻塞。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.agent.kernel.types.goal import Goal, GoalPhase
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
SESSION = "s_persist_0001"


def _admin_client(app: Any) -> TestClient:
    """FIX-02：管理/审批接口要求本机回环 + 管理凭据；测试从装配注入的值读取。"""
    client = TestClient(app, client=("127.0.0.1", 50000))
    client.headers.update({"x-ua-control-token": app.state.admin_token})
    return client


def _settings(
    tmp_path: Path,
    *,
    permission: PermissionMode = PermissionMode.ALLOW,
    poll: float = 0.02,
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        task_driver=True,
        task_driver_poll_s=poll,
        task_driver_max_concurrent=1,
    )


async def _seed_goal(settings: Settings, session_id: str, *, max_rounds: int = 3) -> None:
    store = JsonlStore(settings.session_dir)
    log = await SessionLog.create(
        store,
        SystemClock(),
        session_id=SessionId(session_id),
        title="background",
        cwd=str(settings.workspace),
    )
    log.goal_change(
        Goal(id="g1", objective="把报告写完", phase=GoalPhase.ACTIVE, max_rounds=max_rounds),
        operation="create",
        turn=0,
        step=0,
    )
    await log.flush(durable=True)


def _runtime(
    settings: Settings, script: list[object], *, delay: float = 0.0
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script, delay=delay)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    return asyncio.run(Runtime.create(settings, llm=registry)), fake


def _wait_for[T](predicate: Callable[[], T | None], *, what: str, timeout: float = 8.0) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _session(client: TestClient) -> dict[str, Any]:
    return client.get(f"/sessions/{SESSION}").json()


def _wait_goal(client: TestClient, phase: str) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        body = _session(client)
        goal = body.get("goal")
        if isinstance(goal, dict) and goal.get("phase") == phase:
            return body
        return None

    return _wait_for(check, what=f"goal phase={phase}")


def _wait_running(client: TestClient) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        body = client.get(f"/sessions/{SESSION}/status").json()
        return body if body.get("status") == "running" else None

    return _wait_for(check, what="background round running")


def test_driver_settings_default_on_and_tunable_from_env(tmp_path: Path) -> None:
    """默认随服务启动；可用 `UA_TASK_DRIVER=0` 关掉，轮询间隔与并发数可调。"""
    default = Settings.load(workspace=tmp_path, env={})
    assert default.task_driver is True
    assert default.task_driver_poll_s == 1.0
    assert default.task_driver_max_concurrent == 1

    custom = Settings.load(
        workspace=tmp_path,
        env={
            "UA_TASK_DRIVER": "off",
            "UA_TASK_DRIVER_POLL_S": "0.5",
            "UA_TASK_DRIVER_MAX_CONCURRENT": "2",
        },
    )
    assert custom.task_driver is False
    assert custom.task_driver_poll_s == 0.5
    assert custom.task_driver_max_concurrent == 2


def test_service_keeps_working_after_user_leaves(tmp_path: Path) -> None:
    """全程没有任何 POST：用户离开界面后，服务里的驱动把目标推进到完成。"""
    settings = _settings(tmp_path)
    asyncio.run(_seed_goal(settings, SESSION))
    runtime, fake = _runtime(
        settings,
        [
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("报告写完了"),
        ],
    )

    with _admin_client(create_app(settings, runtime=runtime)) as client:
        body = _wait_goal(client, "complete")

    goal = body["goal"]
    assert goal["rounds_started"] == 1
    events = body["events"]
    devs = [
        e
        for e in events
        if e["type"] == str(SessionEventType.DEVELOPER_MESSAGE)
        and e["data"].get("source") == "driver"
    ]
    assert len(devs) == 1, "续跑指令以 developer+driver 留痕"
    assert fake.calls == 2


def test_cancel_endpoint_stops_background_round_and_pauses_goal(tmp_path: Path) -> None:
    """后台轮次在跑时：用户消息与删除都被 409 挡住；`/cancel` 停下它并落成 paused。"""
    settings = _settings(tmp_path)
    asyncio.run(_seed_goal(settings, SESSION))
    runtime, _ = _runtime(
        settings,
        [text_stream("慢" * 600, chunk_size=1)],
        delay=0.05,
    )

    with _admin_client(create_app(settings, runtime=runtime)) as client:
        _wait_running(client)
        # 同一条串行通道：后台轮次持有锁时用户发消息/删会话都被明确拒绝。
        assert (
            client.post(f"/sessions/{SESSION}/messages", json={"text": "我也说一句"}).status_code
            == 409
        )
        assert client.delete(f"/sessions/{SESSION}").status_code == 409
        assert client.post(f"/sessions/{SESSION}/cancel").json() == {"cancelled": True}
        body = _wait_goal(client, "paused")

    ends = [e for e in body["events"] if e["type"] == str(SessionEventType.TURN_END)]
    assert ends[-1]["data"]["reason"] == "aborted"
    assert ends[-1]["data"]["cancel_cause"] == "user"


def test_restart_resumes_goal_after_service_stops(tmp_path: Path) -> None:
    """服务退出时中止后台轮次：目标保留 active 且轮次计数保留；重启后从下一轮继续。"""
    settings = _settings(tmp_path)
    asyncio.run(_seed_goal(settings, SESSION))
    runtime1, _ = _runtime(
        settings,
        [text_stream("慢" * 600, chunk_size=1)],
        delay=0.05,
    )
    with _admin_client(create_app(settings, runtime=runtime1)) as client:
        _wait_running(client)
    # 退出 with 块即服务停机（driver.stop → disposed 中止 → 目标保持 active）。

    runtime2, _ = _runtime(
        settings,
        [
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 3})]),
            text_stream("这次完成了"),
        ],
    )
    with _admin_client(create_app(settings, runtime=runtime2)) as client:
        body = _wait_goal(client, "complete")

    goal = body["goal"]
    assert goal["rounds_started"] == 2, "停机已开始的轮次不能丢，续跑从第 2 轮开始"
    ends = [
        (e["data"].get("reason"), e["data"].get("cancel_cause"))
        for e in body["events"]
        if e["type"] == str(SessionEventType.TURN_END)
    ]
    assert ("aborted", "disposed") in ends
    assert ("completed", None) in ends


def test_background_round_waits_for_http_approval_then_writes(tmp_path: Path) -> None:
    """ASK 档位下后台轮次不绕过审批：批准之前不写文件，批准后才执行。"""
    settings = _settings(tmp_path, permission=PermissionMode.ASK)
    asyncio.run(_seed_goal(settings, SESSION))
    runtime, _ = _runtime(
        settings,
        [
            tool_stream([("c1", "write_file", {"path": "out.txt", "content": "approved"})]),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("写完了"),
        ],
    )

    with _admin_client(create_app(settings, runtime=runtime)) as client:
        pending = _wait_for(
            lambda: client.get(f"/sessions/{SESSION}/approvals").json() or None,
            what="pending approval",
        )
        assert pending[0]["tool"] == "write_file"
        assert not (tmp_path / "out.txt").exists(), "批准前不许有副作用"

        response = client.post(
            f"/sessions/{SESSION}/approvals/{pending[0]['tool_call_id']}",
            json={"approved": True},
        )
        assert response.status_code == 200
        _wait_goal(client, "complete")

    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "approved"


def test_background_round_blocks_safely_when_approval_denied(tmp_path: Path) -> None:
    """审批被拒：不执行、不重试，目标落成带授权原因的阻塞。"""
    settings = _settings(tmp_path, permission=PermissionMode.ASK)
    asyncio.run(_seed_goal(settings, SESSION))
    runtime, _ = _runtime(
        settings,
        [
            tool_stream([("c1", "write_file", {"path": "out.txt", "content": "nope"})]),
            text_stream("被拒了"),
            text_stream("那算了"),
        ],
    )

    with _admin_client(create_app(settings, runtime=runtime)) as client:
        pending = _wait_for(
            lambda: client.get(f"/sessions/{SESSION}/approvals").json() or None,
            what="pending approval",
        )
        response = client.post(
            f"/sessions/{SESSION}/approvals/{pending[0]['tool_call_id']}",
            json={"approved": False},
        )
        assert response.status_code == 200
        body = _wait_goal(client, "blocked")

    assert not (tmp_path / "out.txt").exists()
    blocker = body["goal"].get("blocker") or ""
    assert "授权" in blocker or "权限" in blocker
