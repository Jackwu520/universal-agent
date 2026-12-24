"""真实进程下的常驻服务生命周期验证（UA-2 TASK-02 验收 T02-01..08）。

这里的后端/客户端/CLI 都是**真的子进程**（不是 TestClient 或 mock）：
- 独立后端进程由 `python -m universal_agent.interfaces.api.server --desktop` 启动；
- 桌面客户端用 `desktop.main()` 驱动，只把 GUI 窗口替换成测试替身（无桌面 CI
  没法真的弹 Edge/WebView），后端拉起、等待就绪、复用判断、客户端退出后后端存活
  全部走真实进程；
- 恢复与持久化通过真实进程停止再启动验证。

所有子进程都指向临时 `UA_HOME`，并剥掉宿主的 `UA_*` 环境变量，避免污染真实数据。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from universal_agent.config.settings import Settings
from universal_agent.event.contracts import (
    ExternalEvent,
    RuleStatus,
    TriggerRule,
    build_event_trigger_record,
    event_content_hash,
)
from universal_agent.event.store import (
    EventLifecycleStatus,
    StoredEvent,
)
from universal_agent.interfaces.api import server
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.goal import (
    Goal,
    GoalPhase,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.scheduler.contracts import (
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    build_trigger_record,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"

_CLIENT_SCRIPT = """
import sys
from universal_agent.interfaces.desktop import desktop

# 只替换 GUI 窗口（无桌面环境无法真的弹窗）；其余生命周期全部走真实代码。
desktop.run_edge_app = lambda url, *, home: True
raise SystemExit(desktop.main(["--home", sys.argv[1]]))
"""

_CLIENT_NO_SPAWN_SCRIPT = """
import sys
from universal_agent.interfaces.desktop import desktop

def _must_not_spawn(**kwargs):
    raise AssertionError("已有健康后端时不得再拉起第二个后端")

desktop.run_edge_app = lambda url, *, home: True
desktop.spawn_backend = _must_not_spawn
raise SystemExit(desktop.main(["--home", sys.argv[1]]))
"""


def _clean_env(home: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in [key for key in env if key.startswith("UA_")]:
        env.pop(key)
    env["UA_HOME"] = str(home)
    env["UA_LLM_BASE_URL"] = "http://127.0.0.1:9/v1"
    env["UA_LLM_API_KEY"] = "test-key"
    env["UA_LLM_MODEL"] = "test-model"
    # 测试起的真实后端默认会注册桌面渠道，种下的到期提醒会真的弹系统 Toast；
    # 这里与 create_app(desktop_notify=False) 的测试默认保持一致，只保留应用内通知。
    env["UA_OS_NOTIFY"] = "0"
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + previous if previous else "")
    env.update({key: str(value) for key, value in extra.items()})
    return env


@dataclass
class Backend:
    proc: subprocess.Popen[str]
    url: str
    data_dir: Path


def _wait_until(predicate, *, what: str, timeout: float = 12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _start_backend(home: Path, *, extra_env: dict[str, str] | None = None) -> Backend:
    data_dir = home / "data"
    env = _clean_env(home, **(extra_env or {}))
    cmd = [
        sys.executable,
        "-m",
        "universal_agent.interfaces.api.server",
        "--desktop",
        "--home",
        str(home),
        "--port",
        "0",
        "--log-level",
        "WARNING",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        url = _wait_until(
            lambda: server.running_instance(data_dir),
            what="backend /healthz",
            timeout=25.0,
        )
    except BaseException:
        _kill(proc)
        raise
    return Backend(proc=proc, url=url, data_dir=data_dir)


def _kill(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况
        pass


def _stop_backend(backend: Backend) -> None:
    try:
        assert backend.proc.poll() is None, "backend should still be running before explicit stop"
        ok, detail = server.request_backend_stop(backend.data_dir)
        assert ok, f"stop request rejected: {detail}"
        assert server.wait_backend_stopped(backend.data_dir, timeout=15.0)
        returncode = backend.proc.wait(timeout=15.0)
        out, err = backend.proc.communicate(timeout=5.0)
        assert returncode == 0, f"backend exit={returncode}\nstdout={out}\nstderr={err}"
        assert not (backend.data_dir / "ui-port").exists(), "port file should be cleaned on stop"
        assert not (backend.data_dir / "backend.json").exists(), "control file should be cleaned"
    finally:
        _kill(backend.proc)


def _reminder_json(
    reminder_id: str,
    text: str,
    due_at: datetime,
    *,
    kind: str = "once",
    interval_s: float | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "id": reminder_id,
        "text": text,
        "kind": kind,
        "due_at": due_at.isoformat(),
        "created_at": now.isoformat(),
        "interval": interval_s,
        "done": False,
        "last_fired_at": None,
        "fire_count": 0,
    }


def _seed_reminders(data_dir: Path, reminders: list[dict[str, Any]]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "reminders.json").write_text(
        json.dumps(reminders, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _read_reminders(data_dir: Path) -> list[dict[str, Any]]:
    raw = json.loads((data_dir / "reminders.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    return raw


def _run_client(script: str, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script, str(home)],
        cwd=str(REPO_ROOT),
        env=_clean_env(home),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=40,
    )


def _run_cli(
    ws: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from universal_agent.interfaces.cli.cli import main; main()",
            *args,
        ],
        cwd=str(ws),
        env=_clean_env(ws / "cli-home", **(extra_env or {})),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=40,
    )


def test_t02_01_independent_backend_starts_and_serves_existing_api(tmp_path: Path) -> None:
    home = tmp_path / "home"
    backend = _start_backend(home)
    try:
        assert httpx.get(f"{backend.url}/healthz", timeout=5).json() == {"status": "ok"}
        created = httpx.post(f"{backend.url}/sessions", json={"title": "t02"}, timeout=5)
        assert created.status_code == 200
        session_id = created.json()["session_id"]
        detail = httpx.get(f"{backend.url}/sessions/{session_id}", timeout=5)
        assert detail.status_code == 200
        assert detail.json()["meta"]["session_id"] == session_id
        assert backend.proc.poll() is None, "backend must stay alive while serving"
    finally:
        _stop_backend(backend)


def test_t02_02_due_reminder_fires_without_active_session_or_model_call(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_dir = home / "data"
    now = datetime.now(UTC)
    _seed_reminders(
        data_dir, [_reminder_json("rem_0202_0001", "该喝水了", now - timedelta(seconds=5))]
    )

    backend = _start_backend(home)
    try:
        _wait_until(
            lambda: _read_reminders(data_dir)[0]["done"] is True,
            what="reminder fired",
        )
        fired = _read_reminders(data_dir)[0]
        assert fired["fire_count"] == 1
        assert fired["last_fired_at"] is not None
        # 没有活跃会话，也没有发生模型请求（dummy 网关不可达仍照常触发）。
        assert httpx.get(f"{backend.url}/sessions", timeout=5).json() == []
    finally:
        _stop_backend(backend)


def test_t02_03_and_04_client_exit_keeps_backend_and_reopen_reuses_it(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_dir = home / "data"
    now = datetime.now(UTC)
    _seed_reminders(
        data_dir,
        [_reminder_json("rem_0304_0001", "客户端走后也要提醒", now - timedelta(seconds=5))],
    )

    first = _run_client(_CLIENT_SCRIPT, home)
    assert first.returncode == 0, f"client failed: stdout={first.stdout}\nstderr={first.stderr}"

    # 客户端进程已退出：独立后端仍在，并且常驻调度继续工作（提醒到点触发）。
    url = server.running_instance(data_dir)
    assert url is not None, "backend must survive desktop client exit"
    assert httpx.get(f"{url}/healthz", timeout=5).json() == {"status": "ok"}
    control_before = server.read_control(data_dir)
    assert control_before is not None
    _wait_until(
        lambda: _read_reminders(data_dir)[0]["done"] is True,
        what="reminder fired after client exit",
    )

    # 再次打开客户端：必须复用已有后端，不拉起第二个实例（脚本里 spawn_backend 会直接断言失败）。
    second = _run_client(_CLIENT_NO_SPAWN_SCRIPT, home)
    assert second.returncode == 0, f"reopen failed: stdout={second.stdout}\nstderr={second.stderr}"
    control_after = server.read_control(data_dir)
    assert control_after == control_before
    assert server.running_instance(data_dir) == url
    log_text = (home / "logs" / "app.log").read_text(encoding="utf-8", errors="replace")
    assert "已有后端在运行" in log_text

    # 收尾：通过控制端点显式停止这个由客户端拉起的独立后端。
    ok, detail = server.request_backend_stop(data_dir)
    assert ok, detail
    assert server.wait_backend_stopped(data_dir, timeout=15.0)


def test_t02_05_explicit_stop_releases_scheduler_and_resources(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_dir = home / "data"
    now = datetime.now(UTC)
    _seed_reminders(
        data_dir,
        [
            _reminder_json(
                "rem_0505_0001",
                "周期提醒",
                now - timedelta(seconds=1),
                kind="recurring",
                interval_s=1.0,
            )
        ],
    )

    backend = _start_backend(home)
    try:
        _wait_until(
            lambda: _read_reminders(data_dir)[0]["fire_count"] >= 1,
            what="recurring reminder fired",
        )
        _stop_backend(backend)
    finally:
        _kill(backend.proc)

    before = _read_reminders(data_dir)[0]["fire_count"]
    time.sleep(2.2)  # 若调度还活着，1s 周期会继续增加 fire_count
    after = _read_reminders(data_dir)[0]["fire_count"]
    assert after == before, f"scheduler still firing after stop: {before} -> {after}"
    assert server.running_instance(data_dir) is None
    assert not (data_dir / "ui-port").exists()
    assert not (data_dir / "backend.json").exists()


def test_t02_06_abnormal_startup_cleans_up_port_and_control_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_dir = home / "data"
    env = _clean_env(home)
    for key in ("UA_LLM_BASE_URL", "UA_LLM_API_KEY", "UA_LLM_MODEL"):
        env.pop(key, None)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "universal_agent.interfaces.api.server",
            "--desktop",
            "--home",
            str(home),
            "--port",
            "0",
            "--log-level",
            "WARNING",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    assert proc.returncode == 1, (
        f"expected startup failure: stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert server.running_instance(data_dir) is None
    assert not (data_dir / "ui-port").exists()
    assert not (data_dir / "backend.json").exists()
    log_text = (home / "logs" / "app.log").read_text(encoding="utf-8", errors="replace")
    assert "missing llm env" in log_text or "Application startup failed" in log_text


def _seed_goal_session(settings: Settings, session_id: str) -> None:
    async def seed() -> None:
        store = JsonlStore(settings.session_dir)
        log = await SessionLog.create(
            store,
            SystemClock(),
            session_id=SessionId(session_id),
            title="persist",
            cwd=str(settings.workspace),
        )
        log.goal_change(
            Goal(id="g_persist", objective="继续写报告", phase=GoalPhase.ACTIVE, max_rounds=3),
            operation="create",
            turn=0,
            step=0,
        )
        await log.flush(durable=True)

    asyncio.run(seed())


def test_t02_07_real_process_restart_preserves_reminders_and_recoverable_goal(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    data_dir = home / "data"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    settings = Settings(
        workspace=workspace,
        env_file=home / ".env",
        data_dir=data_dir,
        skills_dir=home / "skills",
        memory_file=data_dir / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )
    _seed_goal_session(settings, "s_persist_0001")

    now = datetime.now(UTC)
    _seed_reminders(
        data_dir,
        [
            _reminder_json("rem_0707_due", "已触发的一次性提醒", now - timedelta(seconds=5)),
            _reminder_json("rem_0707_future", "重启后仍在的提醒", now + timedelta(hours=1)),
        ],
    )

    backend1 = _start_backend(home, extra_env={"UA_TASK_DRIVER": "0"})
    try:
        _wait_until(
            lambda: {r["id"]: r for r in _read_reminders(data_dir)}["rem_0707_due"]["done"] is True,
            what="due reminder fired before restart",
        )
        detail = httpx.get(f"{backend1.url}/sessions/s_persist_0001", timeout=5)
        assert detail.status_code == 200
        assert detail.json()["goal"]["objective"] == "继续写报告"
        assert detail.json()["goal"]["phase"] == "active"
        _stop_backend(backend1)
    finally:
        _kill(backend1.proc)

    backend2 = _start_backend(home, extra_env={"UA_TASK_DRIVER": "0"})
    try:
        reminders = {r["id"]: r for r in _read_reminders(data_dir)}
        assert reminders["rem_0707_due"]["done"] is True
        assert reminders["rem_0707_due"]["fire_count"] == 1, (
            "fired reminder must not re-fire after restart"
        )
        assert reminders["rem_0707_future"]["done"] is False
        assert reminders["rem_0707_future"]["fire_count"] == 0
        assert reminders["rem_0707_future"]["text"] == "重启后仍在的提醒"

        detail2 = httpx.get(f"{backend2.url}/sessions/s_persist_0001", timeout=5)
        assert detail2.status_code == 200
        body = detail2.json()
        assert body["goal"]["objective"] == "继续写报告"
        assert body["goal"]["phase"] == "active"
    finally:
        _stop_backend(backend2)


def test_t02_08_cli_usage_and_single_writer_on_shared_data_dir(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)

    help_result = _run_cli(ws, ["--help"])
    assert help_result.returncode == 0
    assert "status" in help_result.stdout and "stop" in help_result.stdout
    assert "sessions" in help_result.stdout

    # 原有只读命令照常工作，且不启动常驻组件、不写端口/控制文件。
    sessions_result = _run_cli(ws, ["sessions"])
    assert sessions_result.returncode == 0, sessions_result.stderr
    assert "还没有会话" in sessions_result.stdout
    assert not (ws / ".ua" / "ui-port").exists()
    assert not (ws / ".ua" / "backend.json").exists()

    status_off = _run_cli(ws, ["status"])
    assert status_off.returncode == 1
    assert "未运行" in status_off.stdout

    # 同一 workspace/data_dir 起一个独立后端（非桌面入口）。
    env = _clean_env(ws / "cli-home")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "universal_agent.interfaces.api.server",
            "--port",
            "0",
            "--log-level",
            "WARNING",
        ],
        cwd=str(ws),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    data_dir = ws / ".ua"
    try:
        url = _wait_until(
            lambda: server.running_instance(data_dir),
            what="backend in workspace data_dir",
            timeout=25.0,
        )
        control = server.read_control(data_dir)
        assert control is not None

        status_on = _run_cli(ws, ["status"])
        assert status_on.returncode == 0
        assert "运行中：" in status_on.stdout

        # 只读命令在后端运行时仍可用，且不产生写者。
        sessions_while_running = _run_cli(ws, ["sessions"])
        assert sessions_while_running.returncode == 0, sessions_while_running.stderr
        assert "还没有会话" in sessions_while_running.stdout

        # 写入口（chat / run）在同一 data_dir 检测到健康后端：明确拒绝，不产生第二个写者。
        chat = _run_cli(ws, ["chat"], stdin_text="/exit\n")
        assert chat.returncode == 1
        assert "拒绝执行 chat" in chat.stderr
        assert "已有独立后端在运行" in chat.stderr
        assert "UA_DATA_DIR" in chat.stderr
        run_once = _run_cli(ws, ["run", "写点东西", "--yes"])
        assert run_once.returncode == 1
        assert "拒绝执行 run" in run_once.stderr
        assert "已有独立后端在运行" in run_once.stderr
        assert _run_cli(ws, ["sessions"]).stdout.strip() == "（还没有会话）"
        assert server.read_control(data_dir) == control
        assert server.running_instance(data_dir) == url
        assert proc.poll() is None

        # 不同 data_dir 可以正常独立使用，不影响共享 data_dir 的写者状态。
        isolated = ws / "isolated-data"
        isolated_chat = _run_cli(
            ws,
            ["chat"],
            stdin_text="/exit\n",
            extra_env={"UA_DATA_DIR": str(isolated)},
        )
        assert isolated_chat.returncode == 0, isolated_chat.stderr
        assert any((isolated / "sessions").glob("*/session.jsonl"))
        assert server.read_control(data_dir) == control
        assert server.running_instance(data_dir) == url
        assert proc.poll() is None

        # 显式停止命令作用于同一 data_dir 的后端，后端正常退出并清理文件。
        stop_result = _run_cli(ws, ["stop"])
        assert stop_result.returncode == 0, stop_result.stderr
        assert "后端已停止" in stop_result.stdout
        returncode = proc.wait(timeout=15.0)
        assert returncode == 0
        assert server.running_instance(data_dir) is None
        assert not (data_dir / "ui-port").exists()
        assert not (data_dir / "backend.json").exists()

        # 后端正常停止后 CLI 恢复原有独立执行能力（仍不产生端口/控制文件）。
        resumed = _run_cli(ws, ["chat"], stdin_text="/exit\n")
        assert resumed.returncode == 0, resumed.stderr
        assert any((data_dir / "sessions").glob("*/session.jsonl"))
        assert not (data_dir / "ui-port").exists()
        assert not (data_dir / "backend.json").exists()
    finally:
        _kill(proc)


def test_t02_09_force_new_refuses_shared_data_dir_and_isolated_dir_works(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    backend = _start_backend(home)
    try:
        data_dir = backend.data_dir
        control = server.read_control(data_dir)
        assert control is not None

        # 同一数据目录 + --force-new：明确拒绝，不启动第二个写入后端。
        env = _clean_env(home)
        second = subprocess.run(
            [
                sys.executable,
                "-m",
                "universal_agent.interfaces.api.server",
                "--desktop",
                "--home",
                str(home),
                "--force-new",
                "--port",
                "0",
                "--log-level",
                "WARNING",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert second.returncode == 1, (
            f"force-new on shared data_dir must be refused: "
            f"stdout={second.stdout}\nstderr={second.stderr}"
        )
        assert "拒绝启动" in second.stderr
        assert "--force-new" in second.stderr
        assert server.read_control(data_dir) == control
        assert server.running_instance(data_dir) == backend.url
        assert backend.proc.poll() is None

        # 桌面窗口客户端带 --force-new 同样拒绝（不会拉起第二个后端）。
        script = """
import sys
from universal_agent.interfaces.desktop import desktop

def _must_not_open(**kwargs):
    raise AssertionError("refused client must not open window")

def _must_not_spawn(**kwargs):
    raise AssertionError("force-new on shared data_dir must not spawn a backend")

desktop.run_edge_app = _must_not_open
desktop.spawn_backend = _must_not_spawn
raise SystemExit(desktop.main(["--home", sys.argv[1], "--force-new"]))
"""
        refused_client = _run_client(script, home)
        assert refused_client.returncode == 1, (
            f"stdout={refused_client.stdout}\nstderr={refused_client.stderr}"
        )
        assert "拒绝启动" in refused_client.stderr
        assert server.read_control(data_dir) == control
        assert server.running_instance(data_dir) == backend.url
        assert backend.proc.poll() is None

        # 不同数据目录（隔离 home）可正常独立运行，不与原后端冲突。
        home2 = tmp_path / "home2"
        backend2 = _start_backend(home2)
        try:
            assert backend2.url != backend.url
            assert backend2.data_dir != data_dir
            assert httpx.get(f"{backend.url}/healthz", timeout=5).json() == {"status": "ok"}
            assert httpx.get(f"{backend2.url}/healthz", timeout=5).json() == {"status": "ok"}
            assert server.read_control(data_dir) == control
        finally:
            _stop_backend(backend2)
    finally:
        _stop_backend(backend)


def _sse_data(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _sse_tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> str:
    """标准 OpenAI SSE 工具调用流（首包 name，参数分片，finish_reason=tool_calls）。"""
    raw = json.dumps(arguments, ensure_ascii=False)
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": ""},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": raw[:5]}}]},
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": raw[5:]}}]},
                    "finish_reason": None,
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    return "".join(_sse_data(chunk) for chunk in chunks) + "data: [DONE]\n\n"


def _sse_text(text: str) -> str:
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    return "".join(_sse_data(chunk) for chunk in chunks) + "data: [DONE]\n\n"


class _DeterministicOpenAiServer:
    """本地回环的 OpenAI-compatible SSE 假模型服务。

    这是**真实 HTTP 服务**：后端进程通过正常的 `LlmRegistry.from_env` → OpenAI 兼容
    适配器发请求、解析 SSE。脚本只控制模型输出（确定性），不 mock 任何恢复/执行环节。
    """

    def __init__(
        self,
        responses: list[str] | Callable[[dict[str, Any], int], str],
    ) -> None:
        self._responses = responses if callable(responses) else list(responses)
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                if not self.path.endswith("/chat/completions"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with owner._lock:
                    owner.requests.append(payload)
                    index = len(owner.requests) - 1
                    if callable(owner._responses):
                        # 响应工厂：按请求内容（消息历史）决定确定性输出。
                        body = owner._responses(payload, index)
                    elif index < len(owner._responses):
                        body = owner._responses[index]
                    else:
                        # 脚本外的额外调用：返回普通文本，让断言能从请求计数发现问题，
                        # 而不是让测试超时挂住。
                        body = _sse_text("unexpected extra model call")
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                self.close_connection = True

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._http.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(
            target=self._http.serve_forever, name="fake-openai-sse", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()
        self._thread.join(timeout=5.0)


def test_t02_11_real_backend_restart_resumes_persistent_task_driver(tmp_path: Path) -> None:
    """FIX-02 端到端：真实后端进程 + 真实 TaskDriver + 确定性模型服务，重启后自动恢复执行。

    流程：后端1（TaskDriver 启用，长轮询间隔保证任务保持 active）里通过 API 建立带权威
    验收条件的 active 任务 → 停止后端1 → 后端2（TaskDriver 启用，短轮询间隔）启动后
    **不发送任何用户消息**，驱动自动发现并完成目标：写产物、声明完成、程序核验通过、
    持久化 verified；且没有重复建任务或重复写副作用；再次重启后端3也不会重复执行已完成任务。
    """
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    data_dir = home / "data"

    model = _DeterministicOpenAiServer(
        [
            _sse_tool_call("call_write", "write_file", {"path": "result.txt", "content": "OK"}),
            _sse_tool_call("call_complete", "update_goal", {"action": "complete", "revision": 2}),
            _sse_text("已完成，result.txt 内容为 OK。"),
        ]
    )
    llm_env = {
        "UA_LLM_BASE_URL": model.base_url,
        "UA_LLM_API_KEY": "test-key",
        "UA_LLM_MODEL": "deterministic-model",
        "UA_PERMISSION": "allow",
        "UA_TASK_DRIVER": "1",
        "UA_TASK_DRIVER_MAX_CONCURRENT": "1",
    }
    try:
        backend1 = _start_backend(
            home,
            extra_env={**llm_env, "UA_TASK_DRIVER_POLL_S": "60"},
        )
        try:
            created = httpx.post(
                f"{backend1.url}/sessions", json={"title": "resume-after-restart"}, timeout=5
            )
            assert created.status_code == 200
            session_id = created.json()["session_id"]

            goal_response = httpx.post(
                f"{backend1.url}/sessions/{session_id}/goal",
                json={
                    "objective": "把结果写入 result.txt（内容 OK）",
                    "max_rounds": 3,
                    "conditions": [{"kind": "file_equals", "path": "result.txt", "value": "OK"}],
                    "source": "test:user",
                },
                timeout=5,
            )
            assert goal_response.status_code == 200, goal_response.text
            created_goal = goal_response.json()["goal"]
            assert created_goal["phase"] == "active"
            assert created_goal["revision"] == 1
            assert created_goal["acceptance"]["conditions"][0]["kind"] == "file_equals"

            # 停止前：任务保持可恢复的 active 状态，未产生任何模型调用/副作用。
            detail_before = httpx.get(f"{backend1.url}/sessions/{session_id}", timeout=5).json()
            assert detail_before["goal"]["phase"] == "active"
            assert detail_before["goal"]["rounds_started"] == 0
            assert detail_before["task"]["drivable"] is True
            assert model.requests == []
            assert not (workspace / "result.txt").exists()
            _stop_backend(backend1)
        finally:
            _kill(backend1.proc)

        assert server.running_instance(data_dir) is None
        assert not (data_dir / "ui-port").exists()
        assert not (data_dir / "backend.json").exists()

        # 新后端进程：同样 TaskDriver 启用；不发送任何用户消息。
        backend2 = _start_backend(
            home,
            extra_env={**llm_env, "UA_TASK_DRIVER_POLL_S": "0.05"},
        )
        try:

            def verified_body() -> dict[str, Any] | None:
                body = httpx.get(f"{backend2.url}/sessions/{session_id}", timeout=5).json()
                goal = body.get("goal") or {}
                verification = goal.get("verification") or {}
                if goal.get("phase") == "complete" and verification.get("state") == "verified":
                    return body
                return None

            body = _wait_until(verified_body, what="goal complete+verified", timeout=30.0)
            goal = body["goal"]
            assert goal["objective"] == "把结果写入 result.txt（内容 OK）"
            assert goal["phase"] == "complete"
            assert goal["rounds_started"] == 1
            assert goal["verification"]["state"] == "verified"
            assert goal["verification"]["source"] == "program"
            assert "acceptance:file_equals:result.txt" in goal["verification"]["evidence"]
            assert body["task"]["status"] == "complete"
            assert body["task"]["completion_verified"] is True

            # 产物确实由后台轮次写出并经程序核验。
            assert (workspace / "result.txt").read_text(encoding="utf-8") == "OK"

            # 续跑指令由驱动以 developer(source=driver) 落盘，不是伪造的用户消息。
            events = body["events"]
            driver_msgs = [
                e
                for e in events
                if e["type"] == str(SessionEventType.DEVELOPER_MESSAGE)
                and e["data"].get("source") == "driver"
            ]
            assert len(driver_msgs) == 1
            driver_turns = [
                e
                for e in events
                if e["type"] == str(SessionEventType.TURN_START)
                and e["data"].get("task_id") == goal["id"]
            ]
            assert len(driver_turns) == 1, "后台轮次必须绑定到目标任务"
            create_events = [
                e
                for e in events
                if e["type"] == str(SessionEventType.GOAL_CHANGE)
                and e["data"].get("operation") == "create"
            ]
            assert len(create_events) == 1, "重启恢复不得重复创建任务"
            write_calls = [
                e
                for e in events
                if e["type"] == str(SessionEventType.TOOL_CALL)
                and e["data"].get("name") == "write_file"
            ]
            assert len(write_calls) == 1, "重启恢复不得重复执行已完成的写入副作用"
            # 模型请求恰为 write_file / update_goal / 文本收尾三次，没有额外轮询调用。
            assert len(model.requests) == 3
            assert len(httpx.get(f"{backend2.url}/sessions", timeout=5).json()) == 1
            assert model.requests[0].get("tools"), "模型请求确实携带了后端注册的工具集"
            _stop_backend(backend2)
        finally:
            _kill(backend2.proc)

        # 已核验完成的目标跨重启保持 complete：新后端不会重复执行已完成的副作用。
        backend3 = _start_backend(
            home,
            extra_env={**llm_env, "UA_TASK_DRIVER_POLL_S": "0.05"},
        )
        try:
            time.sleep(0.8)
            assert len(model.requests) == 3, "已完成任务不应被再次驱动"
            after = httpx.get(f"{backend3.url}/sessions/{session_id}", timeout=5).json()
            assert after["goal"]["phase"] == "complete"
            assert after["goal"]["verification"]["state"] == "verified"
            assert after["goal"]["rounds_started"] == 1
            assert (workspace / "result.txt").read_text(encoding="utf-8") == "OK"
            assert len(httpx.get(f"{backend3.url}/sessions", timeout=5).json()) == 1
            _stop_backend(backend3)
        finally:
            _kill(backend3.proc)
    finally:
        model.close()


def test_t02_10_cli_and_backend_handle_stale_or_unreachable_control_state(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    data_dir = ws / ".ua"
    data_dir.mkdir(parents=True)

    # 1) 损坏的端口/控制文件：写入口拒绝，status 提示异常，不创建会话。
    (data_dir / "ui-port").write_text("not-a-port", encoding="utf-8")
    (data_dir / "backend.json").write_text("{broken", encoding="utf-8")
    stale_chat = _run_cli(ws, ["chat"], stdin_text="/exit\n")
    assert stale_chat.returncode == 1
    assert "拒绝执行 chat" in stale_chat.stderr
    assert "内容无效" in stale_chat.stderr
    assert not (data_dir / "sessions").exists()
    status_stale = _run_cli(ws, ["status"])
    assert status_stale.returncode == 1
    assert "未运行" in status_stale.stdout
    assert "内容无效" in status_stale.stdout

    # 2) 控制文件合法但后端不可达：写入口与普通启动都拒绝，不静默绕过。
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        dead_port = probe_sock.getsockname()[1]
    data_dir_reset = data_dir
    (data_dir_reset / "ui-port").write_text(str(dead_port), encoding="utf-8")
    (data_dir_reset / "backend.json").write_text(
        json.dumps({"port": dead_port, "token": "dead-token", "pid": 999999}),
        encoding="utf-8",
    )
    unreachable_chat = _run_cli(ws, ["chat"], stdin_text="/exit\n")
    assert unreachable_chat.returncode == 1
    assert "拒绝执行 chat" in unreachable_chat.stderr
    assert "不可达" in unreachable_chat.stderr
    status_dead = _run_cli(ws, ["status"])
    assert status_dead.returncode == 1
    assert "不可达" in status_dead.stdout

    refused_start = subprocess.run(
        [
            sys.executable,
            "-m",
            "universal_agent.interfaces.api.server",
            "--port",
            "0",
            "--log-level",
            "WARNING",
        ],
        cwd=str(ws),
        env=_clean_env(ws / "cli-home"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert refused_start.returncode == 1, (
        f"startup with unreachable control must be refused: "
        f"stdout={refused_start.stdout}\nstderr={refused_start.stderr}"
    )
    assert "拒绝启动" in refused_start.stderr
    assert "不可达" in refused_start.stderr

    # 3) 确认无后端在跑后，--force-new 可清理残留并恢复（隔离/排障路径）。
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "universal_agent.interfaces.api.server",
            "--force-new",
            "--port",
            "0",
            "--log-level",
            "WARNING",
        ],
        cwd=str(ws),
        env=_clean_env(ws / "cli-home"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        _wait_until(
            lambda: server.running_instance(data_dir),
            what="backend after force-new cleanup",
            timeout=25.0,
        )
        assert server.read_control(data_dir) is not None
        # 管理凭据必须复用残留里的旧 token：桌面窗口的管理会话 cookie 跨后端
        # 重启仍然有效；换新 token 会让旧窗口管理面全部 403（操作台"数据没了"）。
        control_after = server.read_control(data_dir)
        assert control_after is not None
        assert control_after["token"] == "dead-token"
        stop_result = _run_cli(ws, ["stop"])
        assert stop_result.returncode == 0, stop_result.stderr
        assert proc.wait(timeout=15.0) == 0
        assert server.running_instance(data_dir) is None
        assert not (data_dir / "ui-port").exists()
        assert not (data_dir / "backend.json").exists()
    finally:
        _kill(proc)


# ---------------------------------------------------------------- TASK-03 (T03-07)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _read_json_list(path: Path) -> list[dict[str, Any]]:
    # Windows 上后端原子替换 events.json 的瞬间，外部读取方可能短暂拿到
    # PermissionError；轮询断言前做有界重试，避免瞬时读写竞争造成假失败。
    raw: Any = None
    for attempt in range(10):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.02 * (attempt + 1))
    assert isinstance(raw, list)
    return raw


def _write_scheduler_state(
    data_dir: Path,
    schedules: list[dict[str, Any]],
    triggers: list[dict[str, Any]],
) -> None:
    base = data_dir / "scheduler"
    base.mkdir(parents=True, exist_ok=True)
    (base / "schedules.json").write_text(
        json.dumps(schedules, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (base / "triggers.json").write_text(
        json.dumps(triggers, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _task_schedule(
    schedule_id: str, due_at: datetime, *, payload: dict[str, Any]
) -> dict[str, Any]:
    now = datetime.now(UTC)
    return ScheduleDefinition(
        id=schedule_id,
        kind=ScheduleKind.TASK,
        scope="local",
        timezone="UTC",
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=due_at),
        status=ScheduleStatus.ACTIVE,
        next_fire_at=due_at,
        payload=payload,
        created_at=now,
        updated_at=now,
    ).model_dump(mode="json")


def test_t03_07_real_backend_restart_recovers_schedules_and_pending_triggers(
    tmp_path: Path,
) -> None:
    """真实独立后端进程重启：恢复未来调度与未处理触发记录（T03-07 / T03-08 / T03-10 / T03-12）。

    场景覆盖：
    1. 旧 `reminders.json` 兼容迁移：到期一次性 + 周期触发，已完成历史原样保留且不重发；
    2. 停机期间写入：未来 TASK 调度、停机错过的 TASK 调度（COALESCE）、
       以及"触发记录已落盘但调度状态未推进"的崩溃边界状态（T03-09 的真实进程版）；
    3. 后端重启后：未来调度到点触发、错过调度按策略补偿一次、崩溃边界只补完推进不重复生成、
       已处理/已完成的提醒不重放；TASK 触发记录保持 PENDING，不执行模型/外部动作；
    4. 再次重启：证据不重复（无新触发记录）。
    """
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    data_dir = home / "data"
    now = datetime.now(UTC)
    legacy_items: list[dict[str, Any]] = [
        _reminder_json("rem_t03_due", "重启前到期的提醒", now - timedelta(seconds=5)),
        _reminder_json("rem_t03_future", "重启后仍在的提醒", now + timedelta(hours=1)),
        {
            "id": "rem_t03_done",
            "text": "已完成的历史提醒",
            "kind": "once",
            "due_at": (now - timedelta(hours=1)).isoformat(),
            "created_at": (now - timedelta(hours=2)).isoformat(),
            "interval": None,
            "done": True,
            "last_fired_at": (now - timedelta(hours=1)).isoformat(),
            "fire_count": 2,
        },
        _reminder_json(
            "rem_t03_recurring",
            "周期提醒",
            now - timedelta(seconds=10),
            kind="recurring",
            interval_s=3600.0,
        ),
    ]
    _seed_reminders(data_dir, legacy_items)
    # TASK-05 起默认启用 Proactive Engine 消费 TASK 触发并产生决策记录；本用例只回归
    # TASK-03 的调度/触发恢复契约（TASK 触发保持 PENDING），故显式关闭 proactive。
    # 启用状态下 TASK/HEARTBEAT 触发的消费与决策落盘由 T05 用例覆盖。
    env_off = {"UA_TASK_DRIVER": "0", "UA_PROACTIVE_ENABLED": "0"}

    backend1 = _start_backend(home, extra_env=env_off)
    try:

        def legacy_fired() -> bool:
            items = {r["id"]: r for r in _read_reminders(data_dir)}
            return bool(
                items["rem_t03_due"]["done"] is True
                and items["rem_t03_recurring"]["fire_count"] >= 1
            )

        _wait_until(legacy_fired, what="legacy due and recurring reminders fired")
        reminders = {r["id"]: r for r in _read_reminders(data_dir)}
        assert reminders["rem_t03_due"]["fire_count"] == 1
        assert reminders["rem_t03_done"]["done"] is True
        assert reminders["rem_t03_done"]["fire_count"] == 2, "历史已完成提醒不得重发"
        assert reminders["rem_t03_future"]["done"] is False
        assert reminders["rem_t03_future"]["fire_count"] == 0
        assert reminders["rem_t03_recurring"]["fire_count"] == 1

        schedules1 = {
            s["id"]: s for s in _read_json_list(data_dir / "scheduler" / "schedules.json")
        }
        assert set(schedules1) == {
            "rem_t03_due",
            "rem_t03_future",
            "rem_t03_done",
            "rem_t03_recurring",
        }
        assert schedules1["rem_t03_done"]["status"] == "completed"
        assert schedules1["rem_t03_done"]["next_fire_at"] is None
        assert schedules1["rem_t03_future"]["status"] == "active"
        future_reminder_next = schedules1["rem_t03_future"]["next_fire_at"]

        # 触发记录先以 pending 落盘、消费后才推进为 processed：状态写回与提醒
        # 落盘不是同一事务，重启后立刻读会偶发读到中间态。轮询到稳定终态再断言。
        def legacy_triggers_processed() -> list[dict[str, Any]] | None:
            items = _read_json_list(data_dir / "scheduler" / "triggers.json")
            ids = {t["schedule_id"] for t in items}
            if (
                len(items) == 2
                and ids == {"rem_t03_due", "rem_t03_recurring"}
                and all(t["status"] == "processed" for t in items)
            ):
                return items
            return None

        _wait_until(legacy_triggers_processed, what="legacy triggers all processed")
        # 普通提醒不产生会话，也不调用模型（dummy 网关不可达仍照常触发）。
        assert httpx.get(f"{backend1.url}/sessions", timeout=5).json() == []
        _stop_backend(backend1)
    finally:
        _kill(backend1.proc)

    # —— 停机期间准备：未来 TASK、错过的 TASK（COALESCE）、崩溃边界（触发已落盘未推进）——
    schedules_before = _read_json_list(data_dir / "scheduler" / "schedules.json")
    triggers_before = _read_json_list(data_dir / "scheduler" / "triggers.json")
    now2 = datetime.now(UTC)
    missed_due = now2 - timedelta(seconds=120)
    crash_due = now2 - timedelta(seconds=30)
    future_due = now2 + timedelta(seconds=8)
    missed_schedule = _task_schedule(
        "sch_t03_missed", missed_due, payload={"objective": "停机期间错过的任务"}
    )
    crash_schedule = _task_schedule(
        "sch_t03_crash", crash_due, payload={"objective": "崩溃边界任务"}
    )
    future_schedule = _task_schedule(
        "sch_t03_future", future_due, payload={"objective": "重启后到期的任务"}
    )
    crash_record = build_trigger_record(
        ScheduleDefinition.model_validate(crash_schedule),
        scheduled_for=crash_due,
        fired_at=crash_due,
        reason=TriggerReason.SCHEDULED,
        fire_count=1,
    ).model_dump(mode="json")
    assert crash_record["status"] == "pending"
    _write_scheduler_state(
        data_dir,
        [*schedules_before, missed_schedule, crash_schedule, future_schedule],
        [*triggers_before, crash_record],
    )

    backend2 = _start_backend(home, extra_env=env_off)
    try:

        def recovered() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None:
            sched = {s["id"]: s for s in _read_json_list(data_dir / "scheduler" / "schedules.json")}
            trigs = _read_json_list(data_dir / "scheduler" / "triggers.json")
            ids = {t["schedule_id"] for t in trigs}
            needed = {"sch_t03_missed", "sch_t03_crash", "sch_t03_future"}
            if (
                needed <= ids
                and sched["sch_t03_missed"]["status"] == "completed"
                and sched["sch_t03_crash"]["status"] == "completed"
                and sched["sch_t03_future"]["status"] == "completed"
            ):
                return sched, trigs
            return None

        sched2, trigs2 = _wait_until(
            recovered, what="restart recovered schedules and pending triggers", timeout=30.0
        )

        # 未来调度重启后到点触发（一次性完成）。
        assert sched2["sch_t03_future"]["fire_count"] == 1
        assert sched2["sch_t03_future"]["next_fire_at"] is None
        assert sched2["sch_t03_missed"]["fire_count"] == 1
        assert sched2["sch_t03_missed"]["status"] == "completed"

        # 崩溃边界：恢复只补完调度推进（fire_count=1, completed），不重复生成触发记录。
        assert sched2["sch_t03_crash"]["fire_count"] == 1
        assert sched2["sch_t03_crash"]["status"] == "completed"
        assert sched2["sch_t03_crash"]["next_fire_at"] is None

        by_schedule: dict[str, list[dict[str, Any]]] = {}
        for trig in trigs2:
            by_schedule.setdefault(trig["schedule_id"], []).append(trig)

        crash_triggers = by_schedule["sch_t03_crash"]
        assert len(crash_triggers) == 1, "崩溃边界恢复不得重复生成触发记录"
        assert crash_triggers[0]["status"] == "pending"
        assert _dt(crash_triggers[0]["scheduled_for"]) == crash_due

        missed_triggers = by_schedule["sch_t03_missed"]
        assert len(missed_triggers) == 1, "停机错过多次/一次只按 COALESCE 补偿一次"
        assert missed_triggers[0]["status"] == "pending"
        assert missed_triggers[0]["trigger_reason"] == "missed_coalesce"
        assert _dt(missed_triggers[0]["scheduled_for"]) == missed_due

        future_triggers = by_schedule["sch_t03_future"]
        assert len(future_triggers) == 1
        assert future_triggers[0]["status"] == "pending"
        assert _dt(future_triggers[0]["scheduled_for"]) == future_due

        # 已处理/已完成的旧提醒不重放；未来提醒定义与待触发时刻原样恢复。
        assert len(by_schedule["rem_t03_due"]) == 1
        assert by_schedule["rem_t03_due"][0]["status"] == "processed"
        assert len(by_schedule["rem_t03_recurring"]) == 1
        assert by_schedule["rem_t03_recurring"][0]["status"] == "processed"
        assert "rem_t03_done" not in by_schedule
        assert "rem_t03_future" not in by_schedule
        assert sched2["rem_t03_future"]["next_fire_at"] == future_reminder_next
        assert sched2["rem_t03_future"]["fire_count"] == 0

        # TASK 触发只是持久化触发记录供给未来统一任务消费：不建会话、不调模型、不写工作区。
        assert httpx.get(f"{backend2.url}/sessions", timeout=5).json() == []
        assert list(workspace.iterdir()) == []
        total_triggers = len(trigs2)
        _stop_backend(backend2)
    finally:
        _kill(backend2.proc)

    # 再重启：已处理/待处理触发都不被重复生成或重放。
    backend3 = _start_backend(home, extra_env=env_off)
    try:
        time.sleep(2.5)  # 超过 1s 轮询间隔
        trigs3 = _read_json_list(data_dir / "scheduler" / "triggers.json")
        assert len(trigs3) == total_triggers, "重启后不得重复生成触发记录"
        assert sorted(t["schedule_id"] for t in trigs3) == sorted(t["schedule_id"] for t in trigs2)
        assert all(t["status"] == "pending" for t in trigs3 if t["schedule_kind"] == "task")
        assert {
            t["status"] for t in trigs3 if t["schedule_id"] in ("rem_t03_due", "rem_t03_recurring")
        } == {"processed"}
        reminders3 = {r["id"]: r for r in _read_reminders(data_dir)}
        assert reminders3["rem_t03_done"]["fire_count"] == 2
        assert reminders3["rem_t03_due"]["fire_count"] == 1
        assert reminders3["rem_t03_recurring"]["fire_count"] == 1
        assert httpx.get(f"{backend3.url}/healthz", timeout=5).json() == {"status": "ok"}
        _stop_backend(backend3)
    finally:
        _kill(backend3.proc)


# ---------------------------------------------------------------- TASK-04 (T04-12 / T04-13 / T04-14)


def _event_rule(
    rule_id: str,
    *,
    event_types: tuple[str, ...],
    subjects: tuple[str, ...] | None,
    now: datetime,
    version: int = 1,
    status: RuleStatus = RuleStatus.ACTIVE,
    condition: dict[str, Any] | None = None,
    cooldown_seconds: float = 0.0,
    intent: str = "notify_device",
    intent_payload: dict[str, Any] | None = None,
    service_ref: str | None = None,
) -> TriggerRule:
    return TriggerRule(
        id=rule_id,
        event_types=event_types,
        sources=("home.mock",),
        subjects=subjects,
        condition=condition,  # type: ignore[arg-type]
        status=status,
        cooldown_seconds=cooldown_seconds,
        intent=intent,
        intent_payload=intent_payload or {},
        service_ref=service_ref,
        version=version,
        created_at=now,
        updated_at=now,
    )


def _external_event(
    event_id: str,
    event_type: str,
    subject: str,
    moment: datetime,
    payload: dict[str, Any],
) -> ExternalEvent:
    return ExternalEvent(
        event_id=event_id,
        event_type=event_type,
        source="home.mock",
        subject=subject,
        occurred_at=moment,
        received_at=moment,
        scope="local",
        payload=payload,
    )


def test_t04_12_13_real_backend_restart_recovers_event_rules_and_pending_events(
    tmp_path: Path,
) -> None:
    """真实独立后端进程重启：事件规则/待处理事件/持久化触发恢复（T04-12 / T04-13 / T04-14）。

    场景：
    1. 预置 `events/{rules,events,state}.json`：ACTIVE 离线/上线规则、PAUSED 规则、
       v2 已修改规则（另有 v1 旧触发）、带冷却且已持久化触发状态的规则；
    2. 预置事件：命中 ACTIVE 规则、被持久化冷却状态抑制、命中间隔期已被取消的旧规则、
       触发已落盘但事件仍 PENDING 的崩溃边界事件、非法记录（应被跳过不影响其他事件）、
       携带伪造权限字段的恶意载荷事件；
    3. 后端启动后：合法事件全部处理，触发记录按规则版本/冷却生成，崩溃边界不重复生成，
       暂停/旧版本规则的 PENDING 触发被取消，恶意载荷只作为数据保存（requires_reauthorization）；
       不建会话、不写工作区、不伪造 Scheduler 调度；
    4. 停止并再次启动：触发记录与事件状态保持不变，无重复生成。
    """
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    data_dir = home / "data"
    events_dir = data_dir / "events"
    events_dir.mkdir(parents=True)
    now = datetime.now(UTC)

    condition_offline = {
        "op": "all",
        "conditions": [
            {"op": "eq", "field": "payload.available", "value": False},
            {"op": "exists", "field": "payload.entity_id"},
        ],
    }
    condition_online = {"op": "eq", "field": "payload.available", "value": True}

    rule_offline = _event_rule(
        "rule_offline",
        event_types=("device.offline",),
        subjects=("light.living_room_main",),
        condition=condition_offline,
        intent="notify_device_offline",
        intent_payload={"channel": "desktop"},
        service_ref="svc.notify",
        now=now,
    )
    rule_online = _event_rule(
        "rule_online",
        event_types=("device.online",),
        subjects=("light.living_room_main",),
        condition=condition_online,
        intent="notify_device_online",
        now=now,
    )
    rule_paused = _event_rule(
        "rule_paused",
        event_types=("device.offline",),
        subjects=("light.living_room_main",),
        status=RuleStatus.PAUSED,
        intent="paused_intent",
        now=now,
    )
    rule_modified_v2 = _event_rule(
        "rule_modified",
        event_types=("device.offline",),
        subjects=("light.kitchen_main",),
        version=2,
        intent="modified_intent_v2",
        now=now,
    )
    rule_cooldown = _event_rule(
        "rule_cooldown",
        event_types=("device.offline",),
        subjects=("light.bedroom_main",),
        cooldown_seconds=3600.0,
        intent="cooldown_intent",
        now=now,
    )
    rules = [rule_offline, rule_online, rule_paused, rule_modified_v2, rule_cooldown]

    ev_match = _external_event(
        "evt_t04_match_offline",
        "device.offline",
        "light.living_room_main",
        now - timedelta(seconds=20),
        {"entity_id": "light.living_room_main", "name": "客厅主灯", "available": False},
    )
    ev_online = _external_event(
        "evt_t04_online",
        "device.online",
        "light.living_room_main",
        now - timedelta(seconds=19),
        {"entity_id": "light.living_room_main", "name": "客厅主灯", "available": True},
    )
    ev_crash = _external_event(
        "evt_t04_crash",
        "device.offline",
        "light.living_room_main",
        now - timedelta(seconds=18),
        {"entity_id": "light.living_room_main", "available": False},
    )
    ev_cooldown = _external_event(
        "evt_t04_cooldown_suppressed",
        "device.offline",
        "light.bedroom_main",
        now - timedelta(seconds=17),
        {"entity_id": "light.bedroom_main", "available": False},
    )
    ev_malicious = _external_event(
        "evt_t04_malicious",
        "device.offline",
        "light.living_room_main",
        now - timedelta(seconds=16),
        {
            "entity_id": "light.living_room_main",
            "available": False,
            "permission": "admin",
            "role": "admin",
            "authorized": True,
            "authorization_ref": "self-granted",
            "command": "rm -rf /",
        },
    )

    valid_events = [ev_match, ev_online, ev_crash, ev_cooldown, ev_malicious]
    stored_events: list[dict[str, Any]] = []
    for event in valid_events:
        stored = StoredEvent(
            event=event,
            content_hash=event_content_hash(event),
            status=EventLifecycleStatus.PENDING,
            stored_at=event.received_at,
            processed_at=None,
        )
        stored_events.append(stored.model_dump(mode="json"))
    # 非法记录：加载时跳过，不得阻断其他合法事件处理（T04-11 真实进程证据）。
    stored_events.append({"broken": True})

    # 预置触发：崩溃边界（触发已落盘、事件仍 PENDING）+ 暂停规则/旧版本规则的过期 PENDING 触发。
    rule_modified_v1 = _event_rule(
        "rule_modified",
        event_types=("device.offline",),
        subjects=("light.kitchen_main",),
        version=1,
        intent="modified_intent_v1",
        now=now,
    )
    stale_paused_event = _external_event(
        "evt_old_paused",
        "device.offline",
        "light.living_room_main",
        now - timedelta(minutes=5),
        {"entity_id": "light.living_room_main", "available": False},
    )
    stale_version_event = _external_event(
        "evt_old_version",
        "device.offline",
        "light.kitchen_main",
        now - timedelta(minutes=4),
        {"entity_id": "light.kitchen_main", "available": False},
    )
    preexisting_triggers = [
        build_event_trigger_record(ev_crash, rule_offline, fired_at=ev_crash.occurred_at),
        build_event_trigger_record(
            stale_paused_event, rule_paused, fired_at=stale_paused_event.occurred_at
        ),
        build_event_trigger_record(
            stale_version_event, rule_modified_v1, fired_at=stale_version_event.occurred_at
        ),
    ]
    _write_scheduler_state(
        data_dir,
        [],
        [record.model_dump(mode="json") for record in preexisting_triggers],
    )
    (events_dir / "rules.json").write_text(
        json.dumps([rule.model_dump(mode="json") for rule in rules], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (events_dir / "events.json").write_text(
        json.dumps(stored_events, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    fired_before = now - timedelta(seconds=10)
    (events_dir / "state.json").write_text(
        json.dumps(
            {
                "rule_cooldown|v1": {
                    "last_triggered_at": fired_before.isoformat(),
                    "fires": [
                        {"trigger_id": "trg_prior_cooldown", "fired_at": fired_before.isoformat()}
                    ],
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 本用例只回归 TASK-04 的事件/规则/触发恢复契约（触发保持 PENDING）；TASK-05 起默认
    # 启用的 Proactive Engine 会消费事件触发，故此处显式关闭，启用路径由 T05 用例覆盖。
    env = {"UA_TASK_DRIVER": "0", "UA_EVENT_POLL_S": "0.2", "UA_PROACTIVE_ENABLED": "0"}
    backend1 = _start_backend(home, extra_env=env)
    try:

        def recovered():
            event_rows = _read_json_list(events_dir / "events.json")
            trigger_rows = _read_json_list(data_dir / "scheduler" / "triggers.json")
            if not trigger_rows:
                return None
            if any(row["status"] == "pending" for row in event_rows):
                return None
            if len(trigger_rows) != 6:
                return None
            return event_rows, trigger_rows

        event_rows, trigger_rows = _wait_until(
            recovered, what="event rules processed and triggers persisted", timeout=30.0
        )

        # 非法记录被跳过（写回后只剩合法事件），5 个合法事件全部处理。
        assert len(event_rows) == len(valid_events)
        assert all(row["status"] == "processed" for row in event_rows)
        assert {row["event"]["event_id"] for row in event_rows} == {
            "evt_t04_match_offline",
            "evt_t04_online",
            "evt_t04_crash",
            "evt_t04_cooldown_suppressed",
            "evt_t04_malicious",
        }

        event_triggers = [row for row in trigger_rows if row["origin"] == "event"]
        assert len(event_triggers) == 6
        assert all(row["trigger_reason"] == "event_match" for row in event_triggers)
        assert all(row["schedule_id"] is None for row in event_triggers)
        by_id = {row["event_id"]: row for row in event_triggers}

        # 命中 ACTIVE 规则：关联事件/规则/版本/作用域，状态 PENDING（不自动执行）。
        match_trigger = by_id["evt_t04_match_offline"]
        assert match_trigger["rule_id"] == "rule_offline"
        assert match_trigger["rule_version"] == 1
        assert match_trigger["status"] == "pending"
        assert match_trigger["subject"] == "light.living_room_main"
        assert match_trigger["scope"] == "local"
        assert match_trigger["payload"]["intent"] == "notify_device_offline"
        assert match_trigger["payload"]["requires_reauthorization"] is True
        assert match_trigger["payload"]["authorization_ref"] is None

        online_trigger = by_id["evt_t04_online"]
        assert online_trigger["rule_id"] == "rule_online"
        assert online_trigger["status"] == "pending"

        # 崩溃边界（T04-13）：预置触发已存在，重启处理事件不重复生成。
        crash_triggers = [row for row in event_triggers if row["event_id"] == "evt_t04_crash"]
        assert len(crash_triggers) == 1, "崩溃边界恢复不得重复生成触发记录"
        assert crash_triggers[0]["rule_id"] == "rule_offline"
        assert crash_triggers[0]["status"] == "pending"

        # 持久化冷却状态重启生效：命中规则但被冷却抑制，不产生触发。
        assert "evt_t04_cooldown_suppressed" not in by_id

        # 规则暂停 / 旧版本过期触发被取消（T04-10 重启恢复）。
        paused_trigger = by_id["evt_old_paused"]
        assert paused_trigger["status"] == "cancelled"
        assert paused_trigger["detail"] == "rule_paused"
        version_trigger = by_id["evt_old_version"]
        assert version_trigger["status"] == "cancelled"
        assert version_trigger["detail"] == "rule_version_mismatch"

        # 恶意载荷只作为事件数据保存：不改变授权、不自动执行命令（T04-14）。
        malicious_trigger = by_id["evt_t04_malicious"]
        assert malicious_trigger["status"] == "pending"
        assert malicious_trigger["payload"]["requires_reauthorization"] is True
        assert malicious_trigger["payload"]["authorization_ref"] is None
        assert malicious_trigger["payload"]["event_payload"]["role"] == "admin"
        assert malicious_trigger["payload"]["event_payload"]["command"] == "rm -rf /"

        # 事件触发不伪造 Scheduler 调度记录（T04-15）。
        schedules_path = data_dir / "scheduler" / "schedules.json"
        assert not schedules_path.exists() or _read_json_list(schedules_path) == []

        # 不建会话、不写工作区、不触发模型执行。
        assert httpx.get(f"{backend1.url}/sessions", timeout=5).json() == []
        assert list(workspace.iterdir()) == []
        total_triggers = len(trigger_rows)
        _stop_backend(backend1)
    finally:
        _kill(backend1.proc)

    # —— 再次重启：事件与触发状态保持不变，无重复生成 ——
    backend2 = _start_backend(home, extra_env=env)
    try:
        time.sleep(2.0)
        trigger_rows2 = _read_json_list(data_dir / "scheduler" / "triggers.json")
        event_rows2 = _read_json_list(events_dir / "events.json")
        assert len(trigger_rows2) == total_triggers, "重启后不得重复生成事件触发记录"
        assert sorted(row["id"] for row in trigger_rows2) == sorted(
            row["id"] for row in trigger_rows
        )
        assert {row["status"] for row in event_rows2} == {"processed"}
        assert {
            row["event_id"]: row["status"] for row in trigger_rows2 if row["origin"] == "event"
        } == {
            "evt_t04_match_offline": "pending",
            "evt_t04_online": "pending",
            "evt_t04_crash": "pending",
            "evt_t04_malicious": "pending",
            "evt_old_paused": "cancelled",
            "evt_old_version": "cancelled",
        }
        assert httpx.get(f"{backend2.url}/sessions", timeout=5).json() == []
        assert list(workspace.iterdir()) == []
        _stop_backend(backend2)
    finally:
        _kill(backend2.proc)


# ---------------------------------------------------------------- TASK-05 (T05-17 / T05-18)


def test_t05_17_18_real_backend_restart_recovers_decisions_cooldown_and_crash_boundary(
    tmp_path: Path,
) -> None:
    """真实独立后端进程：主动决策持久化、冷却恢复与崩溃边界恢复（T05-17 / T05-18）。

    场景：
    1. 预置事件规则/事件：离线事件由确定性规则路径产生 NOTIFY 决策；上线事件的
       触发记录与对应决策分别落盘（模拟“决策已提交、触发尚未确认”的崩溃边界），
       事件仍为 PENDING；
    2. 后端启动：两个事件均被处理，同一触发只对应一条决策（崩溃边界复用预置决策，
       不重算、不重复落盘），触发记录全部 processed 且 detail 指向对应 decision_id；
       冷却与每日计数写入 `data/proactive/state.json`，规则路径零模型、不建会话、
       不写工作区；
    3. 停止后追加同类事件再重启：冷却状态跨进程恢复，同类新触发被注意力闸门抑制为
       IGNORE（suppressed_by=cooldown），已有决策与触发不重复、不丢失，被抑制的新
       决策不占每日建议额度。
    """
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    data_dir = home / "data"
    events_dir = data_dir / "events"
    proactive_dir = data_dir / "proactive"
    events_dir.mkdir(parents=True)
    proactive_dir.mkdir(parents=True)
    now = datetime.now(UTC)

    condition_offline = {
        "op": "all",
        "conditions": [
            {"op": "eq", "field": "payload.available", "value": False},
            {"op": "exists", "field": "payload.entity_id"},
        ],
    }
    condition_online = {"op": "eq", "field": "payload.available", "value": True}

    rule_offline = _event_rule(
        "rule_t05_offline",
        event_types=("device.offline",),
        subjects=("light.living_room_main",),
        condition=condition_offline,
        intent="notify_device_offline",
        intent_payload={"priority": "P1", "text": "客厅主灯离线，请检查"},
        now=now,
    )
    rule_online = _event_rule(
        "rule_t05_online",
        event_types=("device.online",),
        subjects=("light.living_room_main",),
        condition=condition_online,
        intent="notify_device_online",
        intent_payload={"suggestion": "客厅主灯已重新上线"},
        now=now,
    )

    ev_match = _external_event(
        "evt_t05_match",
        "device.offline",
        "light.living_room_main",
        now - timedelta(seconds=20),
        {"entity_id": "light.living_room_main", "available": False},
    )
    ev_crash = _external_event(
        "evt_t05_crash",
        "device.online",
        "light.living_room_main",
        now - timedelta(seconds=19),
        {"entity_id": "light.living_room_main", "available": True},
    )

    # 崩溃边界：决策已提交到 proactive/decisions.json，触发记录已落盘但仍是 PENDING，
    # 事件也仍 PENDING（真实进程重启后会重放该事件的触发消费）。
    crash_trigger = build_event_trigger_record(ev_crash, rule_online, fired_at=ev_crash.occurred_at)
    crash_decision = {
        "decision_id": "dec_t05_crash_committed",
        "trigger_id": crash_trigger.id,
        "trigger_origin": "event",
        "decision": "NOTIFY",
        "priority": "P2",
        "reason": "rule_intent_notify:notify_device_online",
        "evidence_refs": [
            f"trigger:{crash_trigger.id}",
            "event:evt_t05_crash",
            "rule:rule_t05_online@v1",
        ],
        "suggestion": "客厅主灯已重新上线",
        "proposed_action": None,
        "scope": "local",
        "authorization_ref": None,
        "requires_approval": False,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "decision_source": "rule",
        "status": "active",
        "suppressed_by": None,
        "category": "notify_device_online",
        "cooldown_key": None,
        "model_trace": None,
        "policy_notes": [],
        "stale_reason": None,
        "stale_at": None,
    }
    _write_scheduler_state(data_dir, [], [crash_trigger.model_dump(mode="json")])
    (events_dir / "rules.json").write_text(
        json.dumps(
            [rule.model_dump(mode="json") for rule in (rule_offline, rule_online)],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    stored_events = [
        StoredEvent(
            event=event,
            content_hash=event_content_hash(event),
            status=EventLifecycleStatus.PENDING,
            stored_at=event.received_at,
            processed_at=None,
        ).model_dump(mode="json")
        for event in (ev_match, ev_crash)
    ]
    (events_dir / "events.json").write_text(
        json.dumps(stored_events, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (proactive_dir / "decisions.json").write_text(
        json.dumps([crash_decision], ensure_ascii=False, indent=2), encoding="utf-8"
    )

    env = {"UA_TASK_DRIVER": "0", "UA_EVENT_POLL_S": "0.2", "UA_SCHEDULER_POLL_S": "0.2"}
    backend1 = _start_backend(home, extra_env=env)
    try:

        def first_round():
            decisions = _read_json_list(proactive_dir / "decisions.json")
            triggers = _read_json_list(data_dir / "scheduler" / "triggers.json")
            state_path = proactive_dir / "state.json"
            if len(decisions) < 2 or not state_path.exists():
                return None
            event_triggers = [t for t in triggers if t.get("origin") == "event"]
            if len(event_triggers) != 2:
                return None
            if any(t["status"] != "processed" for t in event_triggers):
                return None
            state = json.loads(state_path.read_text(encoding="utf-8"))
            return decisions, triggers, state

        decisions1, triggers1, state1 = _wait_until(
            first_round, what="proactive decisions persisted and consumed", timeout=30.0
        )
        by_trigger = {row["trigger_id"]: row for row in decisions1}
        assert len(decisions1) == 2, "同一触发只能有一条决策记录"
        recovered = by_trigger[crash_trigger.id]
        # 崩溃恢复复用已提交决策：不重复记录、不改写预置决策内容。
        assert recovered["decision_id"] == "dec_t05_crash_committed"
        assert recovered["decision"] == "NOTIFY"
        assert recovered["decision_source"] == "rule"
        assert recovered["reason"] == "rule_intent_notify:notify_device_online"
        assert recovered["suggestion"] == "客厅主灯已重新上线"

        fresh_rows = [
            row for trigger_id, row in by_trigger.items() if trigger_id != crash_trigger.id
        ]
        assert len(fresh_rows) == 1
        fresh = fresh_rows[0]
        assert fresh["decision"] == "NOTIFY"
        assert fresh["priority"] == "P1"
        assert fresh["decision_source"] == "rule"
        assert fresh["suggestion"] == "客厅主灯离线，请检查"
        assert fresh["authorization_ref"] is None
        assert fresh["requires_approval"] is False
        assert fresh["scope"] == "local"
        assert fresh["model_trace"] is None
        assert "event:evt_t05_match" in fresh["evidence_refs"]
        assert "rule:rule_t05_offline@v1" in fresh["evidence_refs"]

        by_trigger_id = {t["id"]: t for t in triggers1}
        assert by_trigger_id[crash_trigger.id]["status"] == "processed"
        assert (
            by_trigger_id[crash_trigger.id]["detail"] == "decision:NOTIFY:dec_t05_crash_committed"
        )
        fresh_trigger_ids = [t["id"] for t in triggers1 if t["id"] != crash_trigger.id]
        assert len(fresh_trigger_ids) == 1
        assert (
            by_trigger_id[fresh_trigger_ids[0]]["detail"]
            == f"decision:NOTIFY:{fresh['decision_id']}"
        )

        cooldown_key = fresh["cooldown_key"]
        assert cooldown_key is not None and cooldown_key.endswith(":notify_device_offline")
        assert cooldown_key in state1["cooldowns"]
        assert sum(state1["daily_suggestions"].values()) == 1
        # 规则路径零模型：不建会话、不写工作区。
        assert httpx.get(f"{backend1.url}/sessions", timeout=5).json() == []
        assert list(workspace.iterdir()) == []
        _stop_backend(backend1)
    finally:
        _kill(backend1.proc)

    # 停止后追加同类事件，再重启：冷却状态应跨进程生效。
    ev_after = _external_event(
        "evt_t05_after_restart",
        "device.offline",
        "light.living_room_main",
        datetime.now(UTC),
        {"entity_id": "light.living_room_main", "available": False},
    )
    event_rows = _read_json_list(events_dir / "events.json")
    event_rows.append(
        StoredEvent(
            event=ev_after,
            content_hash=event_content_hash(ev_after),
            status=EventLifecycleStatus.PENDING,
            stored_at=ev_after.received_at,
            processed_at=None,
        ).model_dump(mode="json")
    )
    (events_dir / "events.json").write_text(
        json.dumps(event_rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    backend2 = _start_backend(home, extra_env=env)
    try:

        def second_round():
            decisions = _read_json_list(proactive_dir / "decisions.json")
            triggers = _read_json_list(data_dir / "scheduler" / "triggers.json")
            if len(decisions) < 3:
                return None
            after = [t for t in triggers if t.get("event_id") == "evt_t05_after_restart"]
            if len(after) != 1 or after[0]["status"] != "processed":
                return None
            state = json.loads((proactive_dir / "state.json").read_text(encoding="utf-8"))
            return decisions, triggers, state

        decisions2, triggers2, state2 = _wait_until(
            second_round, what="cooled-down trigger consumed after restart", timeout=30.0
        )
        assert len(decisions2) == 3
        assert len({row["decision_id"] for row in decisions2}) == 3
        by_trigger2 = {row["trigger_id"]: row for row in decisions2}
        assert by_trigger2[crash_trigger.id]["decision_id"] == "dec_t05_crash_committed"
        assert by_trigger2[fresh["trigger_id"]]["decision_id"] == fresh["decision_id"]

        after_triggers = [t for t in triggers2 if t.get("event_id") == "evt_t05_after_restart"]
        assert len(after_triggers) == 1
        assert after_triggers[0]["status"] == "processed"
        assert after_triggers[0]["detail"].startswith("decision:IGNORE:")
        after_decision_id = after_triggers[0]["detail"].removeprefix("decision:IGNORE:")
        suppressed = next(row for row in decisions2 if row["decision_id"] == after_decision_id)
        assert suppressed["decision"] == "IGNORE"
        assert suppressed["suppressed_by"] == "cooldown"
        assert suppressed["reason"].startswith("suppressed:cooldown;")
        assert suppressed["decision_source"] == "rule"
        assert suppressed["suggestion"] is None and suppressed["proposed_action"] is None
        assert suppressed["authorization_ref"] is None
        assert suppressed["requires_approval"] is False

        # 冷却状态跨进程恢复；被抑制的新决策不占每日建议额度。
        assert cooldown_key in state2["cooldowns"]
        assert sum(state2["daily_suggestions"].values()) == 1
        assert len(triggers2) == 3
        assert all(t["status"] == "processed" for t in triggers2)
        assert httpx.get(f"{backend2.url}/sessions", timeout=5).json() == []
        assert list(workspace.iterdir()) == []
        _stop_backend(backend2)
    finally:
        _kill(backend2.proc)


def test_t06_17_real_backend_restart_recovers_heartbeat_task_and_session(
    tmp_path: Path,
) -> None:
    """T06-17/T06-08：真实独立后端进程停止/重启后心跳任务、调度、历史与主会话恢复。

    **真实边界**：真实 uvicorn 独立后端进程、真实 HTTP API、真实统一调度后台循环
    （`UA_SCHEDULER_POLL_S` 轮询）与真实磁盘持久化（`data/heartbeat/*.json`、调度状态）。
    **模拟边界**：模型侧使用本地回环的确定性 OpenAI 兼容 SSE 服务（`_DeterministicOpenAiServer`），
    脚本化输出固定的 `heartbeat_report` 工具调用 + 收尾文本；这不是真实模型推理，只验证
    后端进程/心跳服务的真实接线与跨进程恢复语义。
    """
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    data_dir = home / "data"

    check_script: list[str] = []
    for _ in range(16):
        check_script.append(
            _sse_tool_call(
                "call_report",
                "heartbeat_report",
                {"outcome": "suggest", "summary": "检查日志变化", "suggestion": "建议查看异常日志"},
            )
        )
        check_script.append(_sse_text("本轮心跳检查结束"))
    model = _DeterministicOpenAiServer(check_script)
    try:
        env = {
            "UA_LLM_BASE_URL": model.base_url,
            "UA_LLM_API_KEY": "test-key",
            "UA_LLM_MODEL": "deterministic-model",
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_SCHEDULER_POLL_S": "0.1",
            "UA_EVENT_POLL_S": "60",
            "UA_HEARTBEAT_ENABLED": "1",
            "UA_HEARTBEAT_MIN_INTERVAL_S": "0.25",
            "UA_HEARTBEAT_MAX_INTERVAL_S": "3600",
            "UA_HEARTBEAT_DEFAULT_INTERVAL_S": "0.5",
            "UA_HEARTBEAT_MAX_CHECK_DURATION_S": "15",
            "UA_HEARTBEAT_MAX_TOKENS_PER_CHECK": "4000",
            "UA_HEARTBEAT_MAX_TOKENS_PER_DAY": "100000",
            "UA_HEARTBEAT_MAX_CHECKS_PER_DAY": "100",
            "UA_HEARTBEAT_MAX_CONCURRENT_CHECKS": "1",
            "UA_HEARTBEAT_NOTIFICATION_DAILY_LIMIT": "10",
            "UA_HEARTBEAT_NOTIFICATION_COOLDOWN_S": "0",
        }

        # ---------- 后端 1：创建任务并按固定周期真实触发 ----------
        backend1 = _start_backend(home, extra_env=env)
        try:
            created = httpx.post(
                f"{backend1.url}/heartbeat/tasks",
                json={
                    "title": "真实进程长期关注",
                    "objective": "持续关注错误日志变化",
                    "exploration_directions": ["检查日志"],
                    "schedule_mode": "fixed",
                    "interval_seconds": 0.5,
                },
                timeout=5,
            )
            assert created.status_code == 201, created.text
            task_id = created.json()["task"]["task_id"]

            def _completed_checks(url: str) -> list[dict[str, Any]]:
                detail = httpx.get(f"{url}/heartbeat/tasks/{task_id}", timeout=5)
                if detail.status_code != 200:
                    return []
                history = detail.json().get("history", [])
                return [row for row in history if row.get("status") == "completed"]

            first_completed = _wait_until(
                lambda: rows if len(rows := _completed_checks(backend1.url)) >= 2 else None,
                what="heartbeat checks executed by real backend process",
                timeout=30.0,
            )
            assert len(model.requests) >= 4, "每次检查应走过报告工具调用 + 收尾两轮模型请求"
            detail1 = httpx.get(f"{backend1.url}/heartbeat/tasks/{task_id}", timeout=5).json()
            session_id = detail1["task"]["session_id"]
            assert session_id is not None
            first_record = min(first_completed, key=lambda row: row["started_at"])
            assert "session_created" in first_record["policy_notes"]
            assert detail1["status"] == "active"
            assert detail1["task"]["next_check_at"] is not None
            assert detail1["schedule"]["schedule_status"] == "active"
            sessions1 = httpx.get(f"{backend1.url}/sessions", timeout=5).json()
            assert [meta["session_id"] for meta in sessions1] == [session_id]
            checks_before_stop = len(_read_json_list(data_dir / "heartbeat" / "checks.json"))
            requests_before_restart = len(model.requests)
            _stop_backend(backend1)
        finally:
            _kill(backend1.proc)

        assert server.running_instance(data_dir) is None

        # ---------- 后端 2：重启后无需重新创建任务，按计划继续复用同一主会话 ----------
        backend2 = _start_backend(home, extra_env=env)
        try:

            def _resumed_checks(url: str) -> list[dict[str, Any]] | None:
                rows = _completed_checks(url)
                if len(rows) <= len(first_completed):
                    return None
                return rows

            resumed = _wait_until(
                lambda: _resumed_checks(backend2.url),
                what="heartbeat resumed after backend restart",
                timeout=30.0,
            )
            assert len(model.requests) > requests_before_restart
            detail2 = httpx.get(f"{backend2.url}/heartbeat/tasks/{task_id}", timeout=5).json()
            assert detail2["status"] == "active"
            assert detail2["task"]["session_id"] == session_id, "重启后必须继续复用同一主会话"
            # 旧历史跨进程保留（不丢失已完成的检查记录）。
            assert any(row["check_id"] == first_record["check_id"] for row in resumed)
            new_records = [row for row in resumed if row["check_id"] != first_record["check_id"]]
            assert new_records
            for row in new_records:
                if row["check_id"] not in {r["check_id"] for r in first_completed}:
                    assert "session_created" not in row["policy_notes"]
            sessions2 = httpx.get(f"{backend2.url}/sessions", timeout=5).json()
            assert [meta["session_id"] for meta in sessions2] == [session_id]
            assert len(_read_json_list(data_dir / "heartbeat" / "checks.json")) > checks_before_stop

            # ---------- 用户取消：持久化取消状态 ----------
            cancelled = httpx.post(
                f"{backend2.url}/heartbeat/tasks/{task_id}/cancel",
                json={"reason": "用户取消关注"},
                timeout=5,
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
            assert cancelled.json()["task"]["next_check_at"] is None
            _stop_backend(backend2)
        finally:
            _kill(backend2.proc)

        checks_after_cancel = len(_read_json_list(data_dir / "heartbeat" / "checks.json"))
        requests_after_cancel = len(model.requests)

        # ---------- 后端 3：重启后已取消任务不复活、不再触发模型 ----------
        backend3 = _start_backend(home, extra_env=env)
        try:
            detail3 = _wait_until(
                lambda: (
                    body
                    if (
                        resp := httpx.get(f"{backend3.url}/heartbeat/tasks/{task_id}", timeout=5)
                    ).status_code
                    == 200
                    and (body := resp.json())
                    else None
                ),
                what="cancelled heartbeat task persisted across restart",
                timeout=20.0,
            )
            assert detail3["status"] == "cancelled"
            assert detail3["task"]["next_check_at"] is None
            # 超过一个固定周期，确认不再有新的检查/模型调用。
            time.sleep(1.2)
            assert len(model.requests) == requests_after_cancel, "取消后重启不得再调用模型"
            assert (
                len(_read_json_list(data_dir / "heartbeat" / "checks.json")) == checks_after_cancel
            )
            status3 = httpx.get(f"{backend3.url}/heartbeat/status", timeout=5).json()
            assert status3["tasks"] == {"active": 0, "paused": 0, "cancelled": 1}
            _stop_backend(backend3)
        finally:
            _kill(backend3.proc)
    finally:
        model.close()


def test_t06_17_real_backend_full_heartbeat_lifecycle(tmp_path: Path) -> None:
    """CHECK-01/T06-17：真实独立后端 15 步完整生命周期验证。

    **真实边界**：真实 uvicorn 独立后端进程（3 次真实启动/停止）、真实 HTTP API、
    真实统一调度轮询循环（`UA_SCHEDULER_POLL_S`）、真实磁盘持久化与重启恢复链路。
    **确定性边界**：模型侧使用本地回环 OpenAI 兼容 SSE 服务（`_DeterministicOpenAiServer`
    的响应工厂），按请求消息历史脚本化输出 `heartbeat_schedule` / `heartbeat_report` /
    收尾文本；不 mock 后端进程、调度器、持久化与恢复。

    覆盖步骤：①创建任务 ②首次检查 ③Agent 自主预约并给出理由 ④用户 API 查看预约/理由/
    来源/历史 ⑤用户改期 ⑥旧预约失效 ⑦停止真实后端 ⑧重启后按用户时间继续执行 ⑨旧预约
    不重复触发 ⑩复用同一任务与主会话 ⑪暂停 ⑫等待原定触发时间不再唤醒模型 ⑬恢复并继续
    检查 ⑭取消 ⑮再次重启不复活。
    """
    home = tmp_path / "home"
    (home / "workspace").mkdir(parents=True)
    data_dir = home / "data"

    lifecycle: dict[str, Any] = {
        "checks": 0,
        "scheduled": [],
        "schedule_rejections": [],
        "heartbeat_requests": 0,
        "compaction_requests": 0,
    }
    lifecycle_lock = threading.Lock()
    # 每次检查开头模型尝试自主预约的偏移（秒）。第 1 次给出旧预约（随后被用户改期作废）；
    # 第 2 次（重启后按用户时间执行）因用户时间优先会被服务层拒绝；第 3 次（随后由系统
    # 兜底间隔触发）给出暂停后要跨过的原定时间；第 4 次（恢复后）给出取消后要跨过的
    # 原定时间；之后的检查用长间隔避免额外扰动。
    schedule_offsets = (11.0, 11.0, 10.0, 5.0)

    def responder(payload: dict[str, Any], index: int) -> str:
        messages = payload.get("messages") or []
        last = messages[-1] if messages else {}
        content = str(last.get("content") or "")
        if last.get("role") == "user" and "即将被压缩成摘要" in content:
            # 会话历史增长后，既有的上下文压缩（Context/Compaction）会借用同一模型做摘要：
            # 这是确定性系统调用，单独计数，不混入心跳检查的模型请求数（也不改其实现）。
            with lifecycle_lock:
                lifecycle["compaction_requests"] += 1
            return _sse_text(
                "【进展】\n- 心跳任务已连续完成多轮检查，未发现新异常。\n"
                "【未完成】\n- 继续按计划关注日志变化。\n"
                "【关键上下文】\n- 长期关注任务与会话保持不变。"
            )
        with lifecycle_lock:
            lifecycle["heartbeat_requests"] += 1
        if last.get("role") == "tool":
            tool_call_id = str(last.get("tool_call_id") or "")
            with lifecycle_lock:
                check_index = lifecycle.get("active_check_index")
                if tool_call_id == "call_schedule" and "被拒绝" in content:
                    lifecycle["schedule_rejections"].append(
                        {"check_index": check_index, "content": content}
                    )
            if tool_call_id == "call_schedule":
                # 预约成功或按用户时间优先被拒绝后，都继续提交本轮报告。
                return _sse_tool_call(
                    "call_report",
                    "heartbeat_report",
                    {
                        "outcome": "continue",
                        "summary": "检查了日志，未发现新异常",
                        "suggestion": "继续按计划关注日志变化",
                        "direction": "检查日志",
                    },
                )
            return _sse_text("本轮心跳检查结束")
        match = re.search(r"task_id=(hb_[0-9a-f]+)", content)
        if match is None:
            return _sse_text("未找到 task_id，本轮不预约")
        with lifecycle_lock:
            check_index = int(lifecycle["checks"])
            lifecycle["checks"] = check_index + 1
            lifecycle["active_check_index"] = check_index
            offset_s = (
                schedule_offsets[check_index] if check_index < len(schedule_offsets) else 600.0
            )
            reason = (
                "首次检查后计划复查" if check_index == 0 else f"第{check_index + 1}次检查后计划复查"
            )
            next_at = datetime.now(UTC) + timedelta(seconds=offset_s)
            lifecycle["scheduled"].append(
                {
                    "check_index": check_index,
                    "next_at": next_at.isoformat(),
                    "offset_s": offset_s,
                    "reason": reason,
                }
            )
        return _sse_tool_call(
            "call_schedule",
            "heartbeat_schedule",
            {"task_id": match.group(1), "next_at": next_at.isoformat(), "reason": reason},
        )

    model = _DeterministicOpenAiServer(responder)
    backend1: Backend | None = None
    backend2: Backend | None = None
    backend3: Backend | None = None

    def _detail(url: str, task_id: str) -> dict[str, Any]:
        resp = httpx.get(f"{url}/heartbeat/tasks/{task_id}", timeout=5)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def _completed(detail: dict[str, Any]) -> list[dict[str, Any]]:
        return [row for row in detail.get("history", []) if row.get("status") == "completed"]

    def _trigger_rows() -> list[dict[str, Any]]:
        return _read_json_list(data_dir / "scheduler" / "triggers.json")

    def _schedule_map() -> dict[str, dict[str, Any]]:
        rows = _read_json_list(data_dir / "scheduler" / "schedules.json")
        return {row["id"]: row for row in rows}

    def _sleep_until(moment: datetime, *, margin_s: float = 1.5) -> None:
        remaining = (moment - datetime.now(UTC)).total_seconds() + margin_s
        if remaining > 0:
            time.sleep(remaining)

    def _scheduled_at(check_index: int) -> datetime:
        return _dt(
            next(
                item["next_at"]
                for item in lifecycle["scheduled"]
                if item["check_index"] == check_index
            )
        )

    try:
        env = {
            "UA_LLM_BASE_URL": model.base_url,
            "UA_LLM_API_KEY": "test-key",
            "UA_LLM_MODEL": "deterministic-model",
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_SCHEDULER_POLL_S": "0.1",
            "UA_EVENT_POLL_S": "60",
            "UA_HEARTBEAT_ENABLED": "1",
            "UA_HEARTBEAT_MIN_INTERVAL_S": "0.5",
            "UA_HEARTBEAT_MAX_INTERVAL_S": "3600",
            "UA_HEARTBEAT_DEFAULT_INTERVAL_S": "1.0",
            "UA_HEARTBEAT_MAX_CHECK_DURATION_S": "15",
            "UA_HEARTBEAT_MAX_TOKENS_PER_CHECK": "4000",
            "UA_HEARTBEAT_MAX_TOKENS_PER_DAY": "100000",
            "UA_HEARTBEAT_MAX_CHECKS_PER_DAY": "100",
            "UA_HEARTBEAT_MAX_CONCURRENT_CHECKS": "1",
            "UA_HEARTBEAT_NOTIFICATION_DAILY_LIMIT": "10",
            "UA_HEARTBEAT_NOTIFICATION_COOLDOWN_S": "0",
        }

        # ---------- 后端 1：①用户创建 ②首次检查 ③Agent 自主预约 ④查看 ⑤用户改期 ----------
        backend1 = _start_backend(home, extra_env=env)
        created = httpx.post(
            f"{backend1.url}/heartbeat/tasks",
            json={
                "title": "真实后端完整生命周期",
                "objective": "持续关注错误日志变化并在异常时提醒",
                "exploration_directions": ["检查日志"],
                "schedule_mode": "agent",
                "interval_seconds": 1.0,
            },
            timeout=5,
        )
        assert created.status_code == 201, created.text
        created_detail = created.json()
        task_id = created_detail["task"]["task_id"]
        assert created_detail["status"] == "active"
        assert created_detail["schedule"]["mode"] == "agent"
        assert created_detail["schedule"]["owner"] == "system"

        first_detail = _wait_until(
            lambda: (
                detail
                if (detail := _detail(backend1.url, task_id))["schedule"]["owner"] == "agent"
                and detail["schedule"]["last_schedule_reason"] == "首次检查后计划复查"
                and len(_completed(detail)) >= 1
                else None
            ),
            what="first check completed with agent reservation",
            timeout=30.0,
        )
        session_id = first_detail["task"]["session_id"]
        assert session_id
        first_record = sorted(_completed(first_detail), key=lambda row: row["started_at"])[0]
        assert first_record["trigger_origin"] == "schedule"
        assert first_record["trigger_id"] is not None
        assert first_record["outcome"] == "continue"
        assert first_record["direction"] == "检查日志"
        assert "session_created" in first_record["policy_notes"]
        assert "default_outcome_continue" not in first_record["policy_notes"]
        assert "stale_result_ignored" not in first_record["policy_notes"]
        requests_after_first = lifecycle["heartbeat_requests"]
        assert requests_after_first == 3, "首次检查应经历 schedule + report + 收尾三次模型请求"
        assert len(model.requests) == 3, "首次检查期间不应有其他模型请求"

        # ④用户视角：预约时间、理由、来源（agent）与历史都能通过 API 看到。
        old_schedule = first_detail["schedule"]
        old_reserve_at = _dt(old_schedule["next_check_at"])
        old_schedule_id = old_schedule["schedule_id"]
        old_schedule_version = old_schedule["schedule_version"]
        agent_change = next(
            (
                change
                for change in first_detail["changes"]
                if change["field"] == "next_check_at" and change["source"] == "agent"
            ),
            None,
        )
        assert agent_change is not None, "预约来源应可在修改记录中追溯为 agent"
        assert agent_change["reason"] == "首次检查后计划复查"
        assert _dt(agent_change["new_value"]) == old_reserve_at
        config_version_after_first = first_detail["config_version"]
        schedule_after_first = _schedule_map()[old_schedule_id]
        assert schedule_after_first["status"] == "active"
        assert _dt(schedule_after_first["next_fire_at"]) == old_reserve_at
        assert schedule_after_first["version"] == old_schedule_version
        assert schedule_after_first["payload"]["config_version"] == config_version_after_first

        # ⑤用户在首次检查后改期：用户时间优先，且必须早于旧 Agent 预约。
        user_time = datetime.now(UTC) + timedelta(seconds=5)
        assert user_time < old_reserve_at
        patched = httpx.patch(
            f"{backend1.url}/heartbeat/tasks/{task_id}",
            json={"next_check_at": user_time.isoformat(), "reason": "用户改到 5 秒后检查"},
            timeout=5,
        )
        assert patched.status_code == 200, patched.text
        patch_detail = patched.json()
        config_version_after_patch = patch_detail["config_version"]
        assert config_version_after_patch == config_version_after_first + 1
        assert patch_detail["schedule"]["owner"] == "user"
        assert patch_detail["schedule"]["last_schedule_reason"] == "用户改到 5 秒后检查"
        assert (
            abs((_dt(patch_detail["schedule"]["next_check_at"]) - user_time).total_seconds()) < 0.01
        )
        assert abs((_dt(patch_detail["task"]["next_check_at"]) - user_time).total_seconds()) < 0.01
        new_schedule_id = patch_detail["schedule"]["schedule_id"]
        new_schedule_version = patch_detail["schedule"]["schedule_version"]
        assert new_schedule_id == old_schedule_id
        assert new_schedule_version == old_schedule_version + 1
        assert (
            abs(
                (_dt(patch_detail["schedule"]["schedule_next_fire_at"]) - user_time).total_seconds()
            )
            < 0.01
        )
        first_trigger_id = first_record["trigger_id"]
        first_trigger_row = next(row for row in _trigger_rows() if row["id"] == first_trigger_id)
        assert first_trigger_row["status"] == "processed"
        assert first_trigger_row["origin"] == "schedule"
        assert first_trigger_row["payload"]["config_version"] == config_version_after_first

        # ⑥旧预约失效：调度定义版本已递增，下一次触发时间已被用户时间替换。
        schedule_after_patch = _schedule_map()[new_schedule_id]
        assert schedule_after_patch["version"] == new_schedule_version
        assert _dt(schedule_after_patch["next_fire_at"]) == user_time
        assert schedule_after_patch["payload"]["config_version"] == config_version_after_patch
        assert old_schedule_version != new_schedule_version
        assert old_reserve_at != _dt(schedule_after_patch["next_fire_at"])

        # ⑦停止真实后端（在用户改期之后、用户时间到达之前）。
        _stop_backend(backend1)
        backend1 = None
        assert server.running_instance(data_dir) is None

        # ---------- 后端 2：⑧按用户时间继续 ⑨旧预约不重复触发 ⑩复用同一会话 ----------
        backend2 = _start_backend(home, extra_env=env)

        # 用户时间触发的检查（第 2 次）：期间 Agent 预约因用户时间优先被拒绝，
        # 随后由系统兜底间隔（interval_seconds=1.0）触发第 3 次检查并成功自主预约。
        third_detail = _wait_until(
            lambda: (
                detail
                if (detail := _detail(backend2.url, task_id))["schedule"]["owner"] == "agent"
                and (detail["schedule"]["last_schedule_reason"] or "").startswith("第3次")
                and len(_completed(detail)) >= 3
                else None
            ),
            what="user-time check and follow-up fallback check completed after restart",
            timeout=30.0,
        )
        ordered = sorted(_completed(third_detail), key=lambda row: row["started_at"])
        second_record, third_record = ordered[1], ordered[2]
        assert second_record["trigger_origin"] == "schedule"
        assert second_record["config_version"] == config_version_after_patch
        assert second_record["outcome"] == "continue"
        assert "session_created" not in second_record["policy_notes"]
        assert _dt(second_record["started_at"]) >= user_time - timedelta(seconds=0.05)
        assert third_detail["task"]["session_id"] == session_id
        assert len(lifecycle["schedule_rejections"]) == 1
        rejection = lifecycle["schedule_rejections"][0]
        assert rejection["check_index"] == 1
        assert "user_schedule_priority" in rejection["content"], (
            "用户手动改期后，Agent 在本次检查中不得覆盖用户预约"
        )
        requests_after_restart_checks = lifecycle["heartbeat_requests"]
        assert requests_after_restart_checks == 9, "3 次检查 × 3 次心跳模型请求"
        assert (
            len(model.requests) == requests_after_restart_checks + lifecycle["compaction_requests"]
        )
        second_trigger_row = next(
            row for row in _trigger_rows() if row["id"] == second_record["trigger_id"]
        )
        assert second_trigger_row["status"] == "processed"
        assert second_trigger_row["schedule_id"] == new_schedule_id
        assert second_trigger_row["schedule_version"] == new_schedule_version
        assert second_trigger_row["payload"]["config_version"] == config_version_after_patch
        assert abs((_dt(second_trigger_row["scheduled_for"]) - user_time).total_seconds()) < 0.5
        third_trigger_row = next(
            row for row in _trigger_rows() if row["id"] == third_record["trigger_id"]
        )
        assert third_trigger_row["status"] == "processed"
        assert third_trigger_row["schedule_id"] != new_schedule_id
        assert third_record["config_version"] == config_version_after_patch
        assert third_detail["schedule"]["owner"] == "agent"

        # ⑨等待越过旧 Agent 预约时间：不得出现旧预约定时触发，也不得新增检查/模型调用。
        paused_crossing_time = _scheduled_at(2)
        assert paused_crossing_time > old_reserve_at
        triggers_before_old_reserve_wait = {row["id"] for row in _trigger_rows()}
        _sleep_until(old_reserve_at, margin_s=1.2)
        detail_at_old_reserve = _detail(backend2.url, task_id)
        assert len(_completed(detail_at_old_reserve)) == 3
        assert lifecycle["heartbeat_requests"] == requests_after_restart_checks
        assert len(model.requests) == requests_after_restart_checks
        assert {row["id"] for row in _trigger_rows()} == triggers_before_old_reserve_wait
        assert not any(
            row["schedule_id"] == old_schedule_id
            and row["schedule_version"] == old_schedule_version
            for row in _trigger_rows()
        ), "旧版本预约不得产生触发记录"

        # ⑪用户暂停。
        paused = httpx.post(
            f"{backend2.url}/heartbeat/tasks/{task_id}/pause",
            json={"reason": "用户暂停"},
            timeout=5,
        )
        assert paused.status_code == 200, paused.text
        pause_detail = paused.json()
        assert pause_detail["status"] == "paused"
        assert pause_detail["task"]["next_check_at"] is None
        assert pause_detail["schedule"]["next_check_at"] is None
        assert pause_detail["schedule"]["schedule_status"] == "paused"
        config_version_paused = pause_detail["config_version"]
        assert config_version_paused == config_version_after_patch + 1

        # ⑫等待原定触发时间（第 3 次检查的 Agent 预约时间）并越过：暂停后不得唤醒模型。
        triggers_before_pause_wait = {row["id"] for row in _trigger_rows()}
        _sleep_until(paused_crossing_time, margin_s=1.5)
        detail_after_pause_wait = _detail(backend2.url, task_id)
        assert len(_completed(detail_after_pause_wait)) == 3
        assert lifecycle["heartbeat_requests"] == requests_after_restart_checks
        assert len(model.requests) == requests_after_restart_checks
        assert {row["id"] for row in _trigger_rows()} == triggers_before_pause_wait
        pause_status = httpx.get(f"{backend2.url}/heartbeat/status", timeout=5).json()
        assert pause_status["inflight_checks"] == 0

        # ⑬用户恢复：继续按恢复后的计划执行，复用同一会话。
        resumed = httpx.post(
            f"{backend2.url}/heartbeat/tasks/{task_id}/resume",
            json={"reason": "用户恢复"},
            timeout=5,
        )
        assert resumed.status_code == 200, resumed.text
        resume_detail = resumed.json()
        assert resume_detail["status"] == "active"
        assert resume_detail["task"]["next_check_at"] is not None
        config_version_resumed = resume_detail["config_version"]
        assert config_version_resumed == config_version_paused + 1
        fourth_detail = _wait_until(
            lambda: (
                detail
                if (detail := _detail(backend2.url, task_id))["schedule"]["owner"] == "agent"
                and (detail["schedule"]["last_schedule_reason"] or "").startswith("第4次")
                and len(_completed(detail)) >= 4
                else None
            ),
            what="fourth check executed after resume",
            timeout=30.0,
        )
        fourth_record = sorted(_completed(fourth_detail), key=lambda row: row["started_at"])[3]
        assert fourth_record["trigger_origin"] == "schedule"
        assert fourth_record["config_version"] == config_version_resumed
        assert fourth_record["outcome"] == "continue"
        assert fourth_detail["task"]["session_id"] == session_id
        requests_after_resume = lifecycle["heartbeat_requests"]
        assert requests_after_resume == 12, "4 次检查 × 3 次心跳模型请求"
        # 会话历史增长后既有的上下文压缩会追加确定性摘要请求（单独计数，并在证据中记录）。
        assert len(model.requests) == requests_after_resume + lifecycle["compaction_requests"]

        # ⑭用户取消：任务终态、定时定义取消。
        schedule_id_before_cancel = fourth_detail["schedule"]["schedule_id"]
        assert schedule_id_before_cancel
        cancelled = httpx.post(
            f"{backend2.url}/heartbeat/tasks/{task_id}/cancel",
            json={"reason": "用户取消长期关注"},
            timeout=5,
        )
        assert cancelled.status_code == 200, cancelled.text
        cancel_detail = cancelled.json()
        assert cancel_detail["status"] == "cancelled"
        assert cancel_detail["task"]["next_check_at"] is None
        assert cancel_detail["schedule"]["schedule_id"] is None
        assert cancel_detail["schedule"]["schedule_status"] is None
        config_version_cancelled = cancel_detail["config_version"]
        assert config_version_cancelled == config_version_resumed + 1
        cancelled_schedule = _schedule_map()[schedule_id_before_cancel]
        assert cancelled_schedule["status"] == "cancelled"
        checks_before_final_restart = len(_read_json_list(data_dir / "heartbeat" / "checks.json"))
        requests_before_final_restart = len(model.requests)
        heartbeat_requests_before_final_restart = lifecycle["heartbeat_requests"]

        _stop_backend(backend2)
        backend2 = None

        # ---------- 后端 3：⑮再次重启确认不复活 ----------
        backend3 = _start_backend(home, extra_env=env)
        detail3 = _wait_until(
            lambda: (
                detail
                if (detail := _detail(backend3.url, task_id))["status"] == "cancelled"
                else None
            ),
            what="cancelled task persisted across second restart",
            timeout=20.0,
        )
        assert detail3["task"]["next_check_at"] is None
        assert detail3["schedule"]["schedule_id"] is None
        scheduled_before_cancel = _scheduled_at(3)
        triggers_before_final_wait = {row["id"] for row in _trigger_rows()}
        _sleep_until(scheduled_before_cancel, margin_s=1.5)
        detail3_after_wait = _detail(backend3.url, task_id)
        assert detail3_after_wait["status"] == "cancelled"
        assert len(_completed(detail3_after_wait)) == 4
        assert len(model.requests) == requests_before_final_restart
        assert lifecycle["heartbeat_requests"] == heartbeat_requests_before_final_restart
        assert (
            len(_read_json_list(data_dir / "heartbeat" / "checks.json"))
            == checks_before_final_restart
        )
        assert {row["id"] for row in _trigger_rows()} == triggers_before_final_wait
        status3 = httpx.get(f"{backend3.url}/heartbeat/status", timeout=5).json()
        assert status3["tasks"] == {"active": 0, "paused": 0, "cancelled": 1}
        assert status3["inflight_checks"] == 0
        sessions = httpx.get(f"{backend3.url}/sessions", timeout=5).json()
        assert [meta["session_id"] for meta in sessions] == [session_id]

        final_detail = _detail(backend3.url, task_id)
        final_history = sorted(_completed(final_detail), key=lambda row: row["started_at"])
        assert [row["task_id"] for row in final_history] == [task_id] * 4
        assert [row["config_version"] for row in final_history] == [
            config_version_after_first,
            config_version_after_patch,
            config_version_after_patch,
            config_version_resumed,
        ]
        assert len(lifecycle["scheduled"]) == 4

        evidence = {
            "check": "CHECK-01",
            "test": "test_t06_17_real_backend_full_heartbeat_lifecycle",
            "task_id": task_id,
            "session_id": session_id,
            "model": {
                "requests_total": len(model.requests),
                "heartbeat_requests_total": lifecycle["heartbeat_requests"],
                "compaction_summary_requests_total": lifecycle["compaction_requests"],
                "requests_per_completed_check": 3,
                "requests_after_first_check": requests_after_first,
                "requests_after_restart_checks": requests_after_restart_checks,
                "requests_after_resume_check": requests_after_resume,
                "requests_before_final_restart": requests_before_final_restart,
                "attempted_reservations": list(lifecycle["scheduled"]),
                "schedule_rejections": list(lifecycle["schedule_rejections"]),
            },
            "steps": {
                "01_create_task": {
                    "status": created_detail["status"],
                    "schedule_mode": created_detail["schedule"]["mode"],
                    "config_version": created_detail["config_version"],
                    "initial_next_check_at": created_detail["schedule"]["next_check_at"],
                },
                "02_first_check": {
                    "check_id": first_record["check_id"],
                    "trigger_id": first_record["trigger_id"],
                    "trigger_origin": first_record["trigger_origin"],
                    "schedule_id": first_record["schedule_id"],
                    "config_version": first_record["config_version"],
                    "outcome": first_record["outcome"],
                    "policy_notes": first_record["policy_notes"],
                },
                "03_agent_reservation": {
                    "owner": old_schedule["owner"],
                    "next_check_at": old_schedule["next_check_at"],
                    "reason": old_schedule["last_schedule_reason"],
                    "source": agent_change["source"],
                    "schedule_id": old_schedule_id,
                    "schedule_version": old_schedule_version,
                    "schedule_next_fire_at": old_schedule["schedule_next_fire_at"],
                },
                "04_user_view": {
                    "schedule": old_schedule,
                    "changes_count": len(first_detail["changes"]),
                    "history_count": len(first_detail["history"]),
                    "authorization": first_detail["authorization"],
                },
                "05_user_reschedule": {
                    "user_time": user_time.isoformat(),
                    "config_version": config_version_after_patch,
                    "schedule_owner": patch_detail["schedule"]["owner"],
                    "schedule_version": new_schedule_version,
                    "schedule_next_fire_at": patch_detail["schedule"]["schedule_next_fire_at"],
                },
                "06_old_reservation_invalidated": {
                    "old_schedule_version": old_schedule_version,
                    "new_schedule_version": new_schedule_version,
                    "old_next_fire_at": old_reserve_at.isoformat(),
                    "new_next_fire_at": patch_detail["schedule"]["schedule_next_fire_at"],
                    "stored_schedule_status": schedule_after_patch["status"],
                    "stored_schedule_version": schedule_after_patch["version"],
                },
                "07_stop_backend1": {"stopped": True, "running_instance": None},
                "08_restart_executes_user_time": {
                    "check_id": second_record["check_id"],
                    "trigger_id": second_record["trigger_id"],
                    "trigger_origin": second_record["trigger_origin"],
                    "schedule_id": second_record["schedule_id"],
                    "config_version": second_record["config_version"],
                    "started_at": second_record["started_at"],
                    "requested_user_time": user_time.isoformat(),
                    "trigger_scheduled_for": second_trigger_row["scheduled_for"],
                    "trigger_schedule_version": second_trigger_row["schedule_version"],
                    "trigger_payload_config_version": second_trigger_row["payload"][
                        "config_version"
                    ],
                    "agent_schedule_rejected_during_user_schedule": rejection,
                    "fallback_followup_check_id": third_record["check_id"],
                    "fallback_followup_trigger_reason": third_trigger_row["payload"].get("reason"),
                },
                "09_old_reservation_no_duplicate": {
                    "old_reserve_at": old_reserve_at.isoformat(),
                    "waited_until": (old_reserve_at + timedelta(seconds=1.2)).isoformat(),
                    "model_requests": len(model.requests),
                    "completed_checks": 3,
                    "new_triggers": 0,
                },
                "10_same_task_and_session": {
                    "task_id_consistent": True,
                    "session_id": session_id,
                    "sessions": [session_id],
                },
                "11_pause": {
                    "status": pause_detail["status"],
                    "config_version": config_version_paused,
                    "next_check_at": pause_detail["schedule"]["next_check_at"],
                    "schedule_status": pause_detail["schedule"]["schedule_status"],
                },
                "12_pause_no_wake_past_scheduled_time": {
                    "scheduled_time_crossed": paused_crossing_time.isoformat(),
                    "model_requests": len(model.requests),
                    "completed_checks": 3,
                    "inflight_checks": pause_status["inflight_checks"],
                },
                "13_resume_and_check": {
                    "status": resume_detail["status"],
                    "config_version": config_version_resumed,
                    "check_id": fourth_record["check_id"],
                    "trigger_id": fourth_record["trigger_id"],
                    "trigger_origin": fourth_record["trigger_origin"],
                    "schedule_id": fourth_record["schedule_id"],
                    "record_config_version": fourth_record["config_version"],
                    "model_requests": requests_after_resume,
                },
                "14_cancel": {
                    "status": cancel_detail["status"],
                    "config_version": config_version_cancelled,
                    "next_check_at": cancel_detail["task"]["next_check_at"],
                    "schedule_id": cancel_detail["schedule"]["schedule_id"],
                    "cancelled_schedule_status": cancelled_schedule["status"],
                },
                "15_second_restart_no_revive": {
                    "status": detail3["status"],
                    "next_check_at": detail3["task"]["next_check_at"],
                    "completed_checks": 4,
                    "model_requests": len(model.requests),
                    "checks_file_count": len(
                        _read_json_list(data_dir / "heartbeat" / "checks.json")
                    ),
                    "tasks": status3["tasks"],
                    "inflight_checks": status3["inflight_checks"],
                    "sessions": [session_id],
                },
            },
            "history": final_history,
            "scheduler": {
                "schedules": [
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "status": row["status"],
                        "version": row["version"],
                        "next_fire_at": row.get("next_fire_at"),
                        "fire_count": row.get("fire_count"),
                        "payload": row.get("payload"),
                    }
                    for row in _read_json_list(data_dir / "scheduler" / "schedules.json")
                ],
                "triggers": [
                    {
                        "id": row["id"],
                        "origin": row["origin"],
                        "schedule_id": row.get("schedule_id"),
                        "schedule_version": row.get("schedule_version"),
                        "scheduled_for": row["scheduled_for"],
                        "status": row["status"],
                        "payload": row.get("payload"),
                    }
                    for row in _trigger_rows()
                    if row.get("payload", {}).get("heartbeat_task_id") == task_id
                ],
            },
        }
        evidence_path = tmp_path / "check01_evidence.json"
        rendered = json.dumps(evidence, ensure_ascii=False, indent=2)
        evidence_path.write_text(rendered, encoding="utf-8")
        extra_evidence = os.environ.get("UA_CHECK01_EVIDENCE")
        if extra_evidence:
            target = Path(extra_evidence)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8")

        _stop_backend(backend3)
        backend3 = None
    finally:
        for backend in (backend1, backend2, backend3):
            if backend is not None:
                _kill(backend.proc)
        model.close()
