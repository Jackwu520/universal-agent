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
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.agent.kernel.types.goal import Goal, GoalPhase
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.interfaces.api import server
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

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
    ws: Path, args: list[str], *, stdin_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from universal_agent.interfaces.cli.cli import main; main()",
            *args,
        ],
        cwd=str(ws),
        env=_clean_env(ws / "cli-home"),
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

        # CLI 交互模式在同一 data_dir 检测到后端在跑：不重复启动提醒调度并提示用户。
        chat = _run_cli(ws, ["chat"], stdin_text="/exit\n")
        assert chat.returncode == 0, chat.stderr
        assert "已有独立后端在运行" in chat.stderr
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
    finally:
        _kill(proc)
