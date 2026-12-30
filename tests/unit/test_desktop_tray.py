"""系统托盘图标：开关、独立进程拉起、点击/菜单动作分发（不依赖真实托盘）。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from universal_agent.interfaces.desktop import desktop, tray

_BOOTSTRAPPED_ENV = (
    "UA_HOME",
    "UA_DATA_DIR",
    "UA_SKILLS_DIR",
    "UA_MEMORY_FILE",
    "UA_MCP_SERVERS_FILE",
    "UA_UI_DIR",
)


@pytest.fixture(autouse=True)
def _isolate_bootstrapped_env() -> Iterator[None]:
    """`desktop.main()` 的 `bootstrap_env()` 用 `os.environ.setdefault` 写 UA_* 路径，
    不受 monkeypatch 还原；不隔离会污染后续测试（如 updater 的缓存路径）。"""
    saved = {name: os.environ.get(name) for name in _BOOTSTRAPPED_ENV}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def test_parser_tray_flags() -> None:
    parser = desktop.build_parser()
    assert parser.parse_args([]).no_tray is False
    assert parser.parse_args(["--no-tray"]).no_tray is True
    assert parser.parse_args(["--tray"]).tray is True


def test_tray_enabled_defaults_on_and_can_be_turned_off(monkeypatch) -> None:
    monkeypatch.delenv("UA_DESKTOP_TRAY", raising=False)
    assert desktop.tray_enabled() is True
    assert desktop.tray_enabled(True) is False
    monkeypatch.setenv("UA_DESKTOP_TRAY", "0")
    assert desktop.tray_enabled() is False


def test_spawn_tray_detached_command_and_log(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    calls: list[tuple[list[str], dict]] = []

    class _Proc:
        pid = 4243

    def _fake_popen(cmd: list[str], **kwargs: object) -> _Proc:
        calls.append((cmd, kwargs))
        return _Proc()

    monkeypatch.setattr(desktop.subprocess, "Popen", _fake_popen)
    desktop.spawn_tray(tmp_path, "127.0.0.1")
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "--tray" in cmd
    assert cmd[cmd.index("--home") + 1] == str(tmp_path)
    flags = kwargs["creationflags"]
    assert isinstance(flags, int)
    assert flags & 0x00000008  # DETACHED_PROCESS
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert (tmp_path / "logs" / "tray-spawn.log").parent.is_dir()


def test_main_dispatches_tray_mode_without_home(tmp_path: Path, monkeypatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(tray, "main", lambda argv: (seen.append(list(argv)), 7)[1])
    assert desktop.main(["--tray", "--home", str(tmp_path), "--host", "127.0.0.1"]) == 7
    assert seen == [["--home", str(tmp_path), "--host", "127.0.0.1"]]


def test_tray_mutex_name_is_per_home(tmp_path: Path) -> None:
    a = tray.tray_mutex_name(tmp_path / "a")
    b = tray.tray_mutex_name(tmp_path / "b")
    assert a.startswith("Local\\UniversalAgent-Tray-")
    assert a != b
    assert a == tray.tray_mutex_name(tmp_path / "a")


def test_client_command_source_and_frozen(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delattr(tray.sys, "frozen", raising=False)
    cmd = tray.client_command(tmp_path, "127.0.0.1")
    assert cmd[1:3] == ["-m", "universal_agent.interfaces.desktop.desktop"]
    assert "--home" in cmd and str(tmp_path) in cmd
    assert "--no-companion" not in cmd
    quiet = tray.client_command(tmp_path, "127.0.0.1", companion=False)
    assert quiet[-1] == "--no-companion"
    monkeypatch.setattr(tray.sys, "frozen", True, raising=False)
    frozen_cmd = tray.client_command(tmp_path, "127.0.0.1")
    assert frozen_cmd[0] == tray.sys.executable
    assert "--home" in frozen_cmd


def test_open_main_window_spawns_client(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[list[str], dict]] = []

    class _Proc:
        pid = 99

    def _fake_popen(cmd: list[str], **kwargs: object) -> _Proc:
        calls.append((cmd, kwargs))
        return _Proc()

    monkeypatch.setattr(tray.subprocess, "Popen", _fake_popen)
    assert tray.open_main_window(tmp_path, "127.0.0.1") == 99
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "--home" in cmd
    assert kwargs["creationflags"] == 0x08000000  # CREATE_NO_WINDOW
    assert (tmp_path / "logs" / "tray-open.log").is_file()


class _FakeUser32:
    def __init__(self, menu_cmd: int = 0) -> None:
        self.menu_cmd = menu_cmd
        self.messages: list[tuple[int, int, int, int]] = []
        self.quit: list[int] = []
        self.appended: list[str] = []

    def CreatePopupMenu(self) -> int:
        return 11

    def AppendMenuW(self, _menu: int, _flags: int, _id: int, label: str) -> int:
        self.appended.append(label)
        return 1

    def GetCursorPos(self, _pt: object) -> int:
        return 1

    def SetForegroundWindow(self, _hwnd: int) -> int:
        return 1

    def TrackPopupMenu(self, *_a: object) -> int:
        return self.menu_cmd

    def DestroyMenu(self, _menu: int) -> int:
        return 1

    def PostMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        self.messages.append((hwnd, msg, wparam, lparam))
        return 1

    def PostQuitMessage(self, code: int) -> None:
        self.quit.append(code)

    def DefWindowProcW(self, _hwnd: int, msg: int, _wp: int, _lp: int) -> int:
        return msg


def test_left_click_opens_and_destroy_quits(tmp_path: Path) -> None:
    opened: list[int] = []
    app = tray.TrayApp(tmp_path, on_open=lambda: opened.append(1), on_quit=lambda: None)
    app._user32 = _FakeUser32()
    assert app._wndproc(123, tray.WM_TRAY, 0, tray.WM_LBUTTONUP) == 0
    assert opened == [1]
    app._wndproc(123, tray.WM_DESTROY, 0, 0)
    assert app._user32.quit == [0]


def test_right_click_shows_menu_and_quit_closes_window(tmp_path: Path) -> None:
    events: list[str] = []
    app = tray.TrayApp(
        tmp_path,
        on_open=lambda: events.append("open"),
        on_quit=lambda: events.append("quit"),
    )
    app._user32 = _FakeUser32(menu_cmd=tray.MENU_QUIT_ID)
    app._wndproc(123, tray.WM_TRAY, 0, tray.WM_RBUTTONUP)
    assert events == ["quit"]
    assert app._user32.appended == [label for _, label in tray.MENU_ITEMS]
    assert (123, tray.WM_CLOSE, 0, 0) in app._user32.messages
    assert (123, tray.WM_NULL, 0, 0) in app._user32.messages


def test_menu_open_action_invokes_open(tmp_path: Path) -> None:
    events: list[str] = []
    app = tray.TrayApp(
        tmp_path,
        on_open=lambda: events.append("open"),
        on_quit=lambda: events.append("quit"),
    )
    app._user32 = _FakeUser32(menu_cmd=tray.MENU_OPEN_ID)
    app._wndproc(123, tray.WM_TRAY, 0, tray.WM_CONTEXTMENU)
    assert events == ["open"]


def test_main_spawns_tray_by_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("UA_DESKTOP_TRAY", raising=False)
    monkeypatch.setenv("UA_DESKTOP_PET", "0")
    probe = SimpleNamespace(state="running", url="http://127.0.0.1:57702", detail="")
    monkeypatch.setattr(desktop, "acquire_client_lock", lambda home: True)
    monkeypatch.setattr(desktop, "probe_backend", lambda *a, **k: probe)
    monkeypatch.setattr(desktop, "pair_admin_url", lambda url, *a, **k: url)
    monkeypatch.setattr(desktop, "run_edge_app", lambda *a, **k: True)
    spawned: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        desktop, "spawn_tray", lambda home, host="127.0.0.1": spawned.append((home, host))
    )
    assert desktop.main(["--home", str(tmp_path)]) == 0
    assert len(spawned) == 1


def test_stop_pet_kills_pid_tree_and_clears_pid_file(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        calls.append(cmd)

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(tray.subprocess, "run", _fake_run)
    pid_file = tmp_path / "pet.pid"
    pid_file.write_text("4321", encoding="utf-8")
    assert tray.stop_pet(tmp_path) is True
    assert calls and calls[0][:5] == ["taskkill", "/F", "/T", "/PID", "4321"]
    assert not pid_file.exists()


def test_stop_pet_missing_pid_file(tmp_path: Path) -> None:
    assert tray.stop_pet(tmp_path) is False


def test_stop_pet_kills_pid_tree_and_clears_pid_file_regression(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        calls.append(cmd)

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(tray.subprocess, "run", _fake_run)
    pid_file = tmp_path / "pet.pid"
    pid_file.write_text("4321", encoding="utf-8")
    assert tray.stop_pet(tmp_path) is True
    assert calls and calls[0][:5] == ["taskkill", "/F", "/T", "/PID", "4321"]
    assert not pid_file.exists()


def test_stop_pet_missing_pid_file_regression(tmp_path: Path) -> None:
    assert tray.stop_pet(tmp_path) is False
