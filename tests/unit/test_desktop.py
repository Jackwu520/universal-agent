"""桌面启动器的纯函数部分。

窗口本身没法在 CI 里断言（要么没桌面、要么是个黑盒），但"启动前把路径铺好"
和"错误页把日志里的尖括号转义掉"这两件事恰恰是最容易悄悄坏的部分。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from universal_agent.config.settings import load_dotenv
from universal_agent.interfaces.desktop import desktop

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
    """`desktop.main()` 里的 `bootstrap_env()` 用 `os.environ.setdefault` 铺路径。

    这些写入不在 monkeypatch 的还原范围内，会漏给后续测试（例如 updater 的
    缓存路径被 `UA_DATA_DIR` 改写）。这里逐用例快照并还原，避免测试间串环境。
    """
    saved = {name: os.environ.get(name) for name in _BOOTSTRAPPED_ENV}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def test_app_home_honours_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UA_HOME", str(tmp_path / "便携"))
    assert desktop.app_home() == (tmp_path / "便携").resolve()


def test_app_home_falls_back_to_localappdata(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("UA_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert desktop.app_home() == (tmp_path / "UniversalAgent").resolve()


def test_bootstrap_env_sets_absolute_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UA_HOME", str(tmp_path))
    for name in ("UA_DATA_DIR", "UA_SKILLS_DIR", "UA_MEMORY_FILE", "UA_MCP_SERVERS_FILE"):
        monkeypatch.delenv(name, raising=False)

    paths = desktop.bootstrap_env()

    assert all(path.is_dir() for path in paths.values())
    # 必须绝对路径：`Settings.load()` 会相对工作区解析相对值，
    # 而双击启动时的工作区是用户目录里的 workspace，不是安装目录。
    for name in ("UA_DATA_DIR", "UA_SKILLS_DIR", "UA_MEMORY_FILE", "UA_MCP_SERVERS_FILE"):
        value = Path(desktop.os.environ[name])
        assert value.is_absolute(), name
    assert Path(desktop.os.environ["UA_MEMORY_FILE"]).parent == paths["data"]


def test_bootstrap_env_never_overrides_existing_values(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UA_HOME", str(tmp_path))
    monkeypatch.setenv("UA_DATA_DIR", str(tmp_path / "别动我"))
    desktop.bootstrap_env()
    assert desktop.os.environ["UA_DATA_DIR"] == str(tmp_path / "别动我")


def test_bind_local_hands_over_a_listening_socket() -> None:
    sock = desktop.bind_local()
    try:
        host, port = sock.getsockname()
        assert host == "127.0.0.1"
        assert port > 0
        # 已经在 listen：所以窗口拿到 URL 的那一刻，连接不会吃闭门羹。
        with socket.create_connection((host, port), timeout=2):
            pass
    finally:
        sock.close()


def test_render_error_page_escapes_log_detail(tmp_path: Path) -> None:
    page = desktop.render_error_page(
        tmp_path, tmp_path / "logs" / "app.log", '<script>alert("x")</script>'
    )
    assert "&lt;script&gt;" in page
    assert "<script>alert" not in page
    # 首次启动真正需要的信息：写哪个文件、写什么。
    assert "UA_LLM_BASE_URL" in page
    assert str(tmp_path) in page


def test_parser_defaults_to_edge_shell() -> None:
    args = desktop.build_parser().parse_args([])
    assert args.shell == "edge"
    assert args.port == 0
    assert args.no_window is False


def test_port_file_round_trip_and_ownership(tmp_path: Path) -> None:
    """记下的端口要能读回来，且**只有写它的那个实例**能删。"""
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)

    desktop.remember_port(data, 51234)
    assert desktop.port_file(data).read_text(encoding="utf-8").strip() == "51234"

    # 另一个实例（端口不同）退出时不该抹掉地址，否则前者就"消失"了。
    desktop.forget_port(data, 50000)
    assert desktop.read_port(data) == 51234

    desktop.forget_port(data, 51234)
    assert not desktop.port_file(data).exists()


def test_read_port_tolerates_garbage(tmp_path: Path) -> None:
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    desktop.port_file(data).write_text("不是数字", encoding="utf-8")
    assert desktop.read_port(data) is None
    assert desktop.preferred_port(data) == 0


def test_preferred_port_skips_port_in_use(tmp_path: Path) -> None:
    """被占用就交回内核——复用别人的端口会开出一个指向陌生服务的窗口。"""
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    busy = desktop.bind_local()
    try:
        port = busy.getsockname()[1]
        desktop.remember_port(data, port)
        assert desktop.preferred_port(data) == 0
    finally:
        busy.close()


def test_running_instance_is_none_without_backend(tmp_path: Path) -> None:
    """端口文件在、后端已死 → 必须判为"没有实例"，否则第二个进程会去开一个死窗口。"""
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    closed = desktop.bind_local()
    port = closed.getsockname()[1]
    closed.close()
    desktop.remember_port(data, port)
    assert desktop.running_instance(data) is None


def test_run_edge_app_reports_handoff_when_browser_exits_at_once(
    tmp_path: Path, monkeypatch
) -> None:
    """msedge 秒退 = 把 URL 交给了已存在的实例，**不是**用户关窗。

    以前这里直接返回，主流程便把后端收掉：屏幕上留着一个活窗口，
    一刷新全是 `Failed to fetch`。返回值必须把这两种情况分开。
    """
    import sys

    monkeypatch.setattr(desktop, "find_browser", lambda: Path(sys.executable))
    # 拿 python 自己冒充浏览器：它不认识 --app，会立刻以非零码退出。
    assert desktop.run_edge_app("http://127.0.0.1:1", home=tmp_path) is True


def test_default_ui_dir_points_to_repo_frontend_dist(monkeypatch) -> None:
    """源码态默认 UI 目录必须是仓库根下的 frontend/dist。

    期望值从测试文件自身位置独立推导（<repo>/tests/unit/test_desktop.py 上两层即仓库根），
    不复用生产代码里的路径层级算法，避免测试与实现共享同一错误假设。
    `dist` 不进版本库、CI 也不构建，所以只把期望路径钉成存在，不无条件放行所有目录。
    """
    from universal_agent.config.settings import _default_ui_dir

    repo_root = Path(__file__).resolve().parents[2]
    expected = (repo_root / "frontend" / "dist").resolve()
    original_is_dir = Path.is_dir

    def _exists_on_expected(self: Path) -> bool:
        return self == expected or original_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _exists_on_expected)
    assert _default_ui_dir() == expected


def _fake_repo(root: Path, *, with_dist: bool) -> Path:
    """在临时目录造一份源码布局，返回其中的 settings.py 路径。"""
    settings_file = root / "src" / "universal_agent" / "config" / "settings.py"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text("", encoding="utf-8")
    if with_dist:
        (root / "frontend" / "dist").mkdir(parents=True, exist_ok=True)
    return settings_file


def test_default_ui_dir_source_layout_returns_own_built_dist(tmp_path: Path, monkeypatch) -> None:
    """T01：源码态且前端已构建时，返回当前源码仓库自己的 frontend/dist。"""
    from universal_agent.config import settings as settings_module
    from universal_agent.config.settings import _default_ui_dir

    repo = tmp_path / "repo"
    settings_file = _fake_repo(repo, with_dist=True)
    monkeypatch.setattr(settings_module, "__file__", str(settings_file))

    assert _default_ui_dir() == (repo / "frontend" / "dist").resolve()


def test_default_ui_dir_returns_none_without_build_and_does_not_create(
    tmp_path: Path, monkeypatch
) -> None:
    """T02：前端未构建时返回 None，不抛异常、不自动创建目录。"""
    from universal_agent.config import settings as settings_module
    from universal_agent.config.settings import _default_ui_dir

    repo = tmp_path / "repo"
    settings_file = _fake_repo(repo, with_dist=False)
    monkeypatch.setattr(settings_module, "__file__", str(settings_file))

    assert _default_ui_dir() is None
    assert not (repo / "frontend").exists()


def test_default_ui_dir_ignores_parent_repo_dist(tmp_path: Path, monkeypatch) -> None:
    """T03：只有仓库父目录存在 frontend/dist 时，不得误判为当前项目的前端。"""
    from universal_agent.config import settings as settings_module
    from universal_agent.config.settings import _default_ui_dir

    parent = tmp_path / "parent"
    (parent / "frontend" / "dist").mkdir(parents=True)
    repo = parent / "repo"
    settings_file = _fake_repo(repo, with_dist=False)
    monkeypatch.setattr(settings_module, "__file__", str(settings_file))

    assert _default_ui_dir() is None


def test_default_ui_dir_is_isolated_per_worktree(tmp_path: Path, monkeypatch) -> None:
    """T04：多个工作目录时，定位到当前配置模块所在工作目录自己的 dist。"""
    from universal_agent.config import settings as settings_module
    from universal_agent.config.settings import _default_ui_dir

    worktree_a = tmp_path / "worktree-a"
    worktree_b = tmp_path / "worktree-b"
    file_a = _fake_repo(worktree_a, with_dist=True)
    file_b = _fake_repo(worktree_b, with_dist=True)

    with monkeypatch.context() as patch:
        patch.setattr(settings_module, "__file__", str(file_a))
        assert _default_ui_dir() == (worktree_a / "frontend" / "dist").resolve()

    with monkeypatch.context() as patch:
        patch.setattr(settings_module, "__file__", str(file_b))
        assert _default_ui_dir() == (worktree_b / "frontend" / "dist").resolve()


def test_default_ui_dir_ignores_process_cwd(tmp_path: Path, monkeypatch) -> None:
    """T05：定位只相对源码文件，不随进程当前工作目录漂移。"""
    from universal_agent.config import settings as settings_module
    from universal_agent.config.settings import _default_ui_dir

    repo = tmp_path / "repo"
    settings_file = _fake_repo(repo, with_dist=True)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "frontend" / "dist").mkdir(parents=True)
    monkeypatch.setattr(settings_module, "__file__", str(settings_file))
    monkeypatch.chdir(elsewhere)

    assert _default_ui_dir() == (repo / "frontend" / "dist").resolve()


def test_explicit_ui_dir_setting_wins_over_default(tmp_path: Path) -> None:
    """T06：用户显式配置的 UI 目录优先于源码态默认定位。"""
    from universal_agent.config.settings import Settings

    explicit = tmp_path / "custom-ui"
    explicit.mkdir()
    settings = Settings.load(
        workspace=tmp_path,
        env={"UA_UI_DIR": str(explicit)},
        dotenv=False,
    )

    assert settings.ui_dir == explicit.resolve()


# —— 残留自愈：普通双击不再被 stale/unreachable 卡死（2026-12-21 真实故障）——


class _FakeTime:
    """替换 desktop 命名空间里的 time：让短等循环瞬时走完。"""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Probe:
    def __init__(self, state: str, url: str | None = None) -> None:
        self.state = state
        self.url = url
        self.detail = "端口/控制文件指向 http://127.0.0.1:57702，但后端不可达"


def test_main_auto_heals_stale_backend_without_force_new(tmp_path: Path, monkeypatch) -> None:
    """后端异常退出留下残留文件时，普通双击要能自愈：短等后判定残留，自动带
    --force-new 清理拉起，而不是一闪而退把 fail-closed 的选择抛给终端用户。"""
    seen: dict[str, object] = {}
    monkeypatch.setattr(desktop, "time", _FakeTime())
    monkeypatch.setattr(desktop, "probe_backend", lambda *a, **k: _Probe("unreachable"))

    def fake_spawn(**kwargs: object) -> object:
        seen["force_new"] = kwargs.get("force_new")
        return object()

    monkeypatch.setattr(desktop, "spawn_backend", fake_spawn)
    monkeypatch.setattr(desktop, "wait_for_backend", lambda *a, **k: "http://127.0.0.1:57702")
    monkeypatch.setattr(desktop, "pair_admin_url", lambda url, *a, **k: url)
    monkeypatch.setattr(desktop, "run_edge_app", lambda *a, **k: True)

    assert desktop.main(["--home", str(tmp_path), "--no-pet", "--no-tray"]) == 0
    assert seen["force_new"] is True


def test_main_reuses_backend_once_it_becomes_ready(tmp_path: Path, monkeypatch) -> None:
    """unreachable 可能是"正在启动"：短等期间变 running 就直接复用，绝不 spawn
    第二个写入后端（双开窗口场景）。"""
    sequence = [_Probe("unreachable"), _Probe("running", url="http://127.0.0.1:57702")]
    monkeypatch.setattr(desktop, "time", _FakeTime())
    monkeypatch.setattr(desktop, "probe_backend", lambda *a, **k: sequence.pop(0))

    def refuse_spawn(**kwargs: object) -> object:
        raise AssertionError("等待期间后端已就绪，不应再拉起第二个后端")

    monkeypatch.setattr(desktop, "spawn_backend", refuse_spawn)
    monkeypatch.setattr(desktop, "pair_admin_url", lambda url, *a, **k: url)
    monkeypatch.setattr(desktop, "run_edge_app", lambda *a, **k: True)

    assert desktop.main(["--home", str(tmp_path), "--no-pet", "--no-tray"]) == 0


def test_main_force_new_still_refuses_healthy_backend(tmp_path: Path, monkeypatch) -> None:
    """单写者底线不变：健康后端在跑时 --force-new 仍然拒绝。"""
    monkeypatch.setattr(desktop, "probe_backend", lambda *a, **k: _Probe("running", url="http://x"))

    assert desktop.main(["--home", str(tmp_path), "--force-new"]) == 1


# —— 双击进角色模式：配对码 URL 默认带 companion=1（`--no-companion` 可关）——


def test_parser_no_companion_flag_and_default() -> None:
    assert desktop.build_parser().parse_args([]).no_companion is False
    assert desktop.build_parser().parse_args(["--no-companion"]).no_companion is True


def test_companion_enabled_defaults_on_and_can_be_turned_off(monkeypatch) -> None:
    monkeypatch.delenv("UA_DESKTOP_COMPANION", raising=False)
    assert desktop.companion_enabled() is True
    monkeypatch.setenv("UA_DESKTOP_COMPANION", "0")
    assert desktop.companion_enabled() is False
    monkeypatch.setenv("UA_DESKTOP_COMPANION", "1")
    assert desktop.companion_enabled() is True
    # 命令行开关优先于环境变量
    assert desktop.companion_enabled(no_companion=True) is False


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, str]) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return desktop.json.dumps(self._payload).encode("utf-8")


def test_pair_admin_url_opens_companion_stage_by_default(tmp_path: Path, monkeypatch) -> None:
    """配对码 URL 默认带 companion=1；关闭时保持原样。长期 token 不进 URL。"""
    seen: list[str] = []

    def fake_urlopen(request, timeout: float = 0) -> _FakeHttpResponse:
        seen.append(request.full_url)
        return _FakeHttpResponse({"code": "pair-code"})

    monkeypatch.setattr(desktop, "read_control", lambda data_dir: {"token": "secret-token"})
    monkeypatch.setattr(desktop.urllib.request, "urlopen", fake_urlopen)

    with_stage = desktop.pair_admin_url("http://127.0.0.1:5/", tmp_path)
    assert with_stage == "http://127.0.0.1:5/api/admin/session?code=pair-code&companion=1"
    without_stage = desktop.pair_admin_url("http://127.0.0.1:5/", tmp_path, companion=False)
    assert without_stage == "http://127.0.0.1:5/api/admin/session?code=pair-code"
    # 长期 token 只在 header 里；换票请求本身不携带 companion
    assert "secret-token" not in with_stage
    assert seen and all("pair=1" in url for url in seen)
    assert all("companion" not in url for url in seen)


def test_main_passes_companion_flag_to_pair_url(tmp_path: Path, monkeypatch) -> None:
    captured: list[bool] = []
    monkeypatch.delenv("UA_DESKTOP_COMPANION", raising=False)
    monkeypatch.setattr(
        desktop, "probe_backend", lambda *a, **k: _Probe("running", url="http://127.0.0.1:57702")
    )
    monkeypatch.setattr(
        desktop,
        "pair_admin_url",
        lambda url, *a, **k: captured.append(bool(k.get("companion"))) or url,
    )
    monkeypatch.setattr(desktop, "run_edge_app", lambda *a, **k: True)

    assert desktop.main(["--home", str(tmp_path), "--no-pet", "--no-tray"]) == 0
    assert desktop.main(["--home", str(tmp_path), "--no-companion", "--no-pet", "--no-tray"]) == 0
    assert captured == [True, False]


def test_first_run_setup_writes_env_only_with_token(tmp_path: Path) -> None:
    state = desktop._SetupState(tmp_path, "tok-123")
    handler = type("_H", (desktop._SetupHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    with urllib.request.urlopen(f"{base}/?t=tok-123", timeout=3) as resp:
        assert "欢迎使用 Universal Agent" in resp.read().decode("utf-8")
    try:
        urllib.request.urlopen(f"{base}/?t=wrong", timeout=3)
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
    else:
        raise AssertionError("错误 token 必须被拒绝")
    payload = json.dumps(
        {
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-test",
            "model": "demo-model",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/save?t=tok-123", data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        assert json.loads(resp.read()) == {"ok": True}
    saved = load_dotenv(tmp_path / ".env")
    assert saved["UA_LLM_BASE_URL"] == "https://api.example.com/v1"
    assert saved["UA_LLM_API_KEY"] == "sk-test"
    assert saved["UA_LLM_MODEL"] == "demo-model"
    assert state.saved is True
    bad = urllib.request.Request(
        f"{base}/save?t=tok-123",
        data=json.dumps({**json.loads(payload), "api_key": "a\nb"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(bad, timeout=3)
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    else:
        raise AssertionError("包含换行的密钥必须被拒绝")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_main_uses_first_run_setup_instead_of_error_page(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(desktop, "time", _FakeTime())
    monkeypatch.setattr(desktop, "probe_backend", lambda *a, **k: _Probe("unreachable"))
    monkeypatch.setattr(desktop, "running_instance", lambda *a, **k: None)
    monkeypatch.setattr(
        desktop, "spawn_backend", lambda **k: (_ for _ in ()).throw(RuntimeError("missing llm env"))
    )
    monkeypatch.setattr(
        desktop, "run_first_run_setup", lambda *a, **k: calls.append("setup") or False
    )
    monkeypatch.setattr(
        desktop,
        "render_error_page",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该弹错误页")),
    )
    assert desktop.main(["--home", str(tmp_path), "--no-pet", "--no-tray"]) == 0
    assert calls == ["setup"]


def test_pet_switch_and_spawn_detached(tmp_path: Path, monkeypatch) -> None:
    """桌宠默认不随桌面端拉起；显式设 UA_DESKTOP_PET=1 才拉起。"""
    monkeypatch.delenv("UA_DESKTOP_PET", raising=False)
    assert desktop.pet_enabled() is False
    assert desktop.pet_enabled(True) is False
    monkeypatch.setenv("UA_DESKTOP_PET", "1")
    assert desktop.pet_enabled() is True
    assert desktop.pet_enabled(True) is False
    monkeypatch.delenv("UA_DESKTOP_PET")

    monkeypatch.setattr(desktop.sys, "platform", "win32")
    calls: list[tuple[list[str], dict]] = []

    class _Proc:
        pid = 4242

    def _fake_popen(cmd: list[str], **kwargs: object) -> _Proc:
        calls.append((cmd, kwargs))
        return _Proc()

    monkeypatch.setattr(desktop.subprocess, "Popen", _fake_popen)
    desktop.spawn_pet(tmp_path, "127.0.0.1")
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "--pet" in cmd and str(tmp_path) in cmd
    assert kwargs["creationflags"] & 0x00000008  # DETACHED_PROCESS
    assert (tmp_path / "logs" / "pet-spawn.log").parent.is_dir()


def test_detached_executable_prefers_pythonw(tmp_path: Path, monkeypatch) -> None:
    """源码模式下独立桌宠/托盘优先用 pythonw.exe，避免 Windows 弹控制台黑框。"""
    py = tmp_path / "python.exe"
    pyw = tmp_path / "pythonw.exe"
    py.touch()
    pyw.touch()
    monkeypatch.delattr(desktop.sys, "frozen", raising=False)
    monkeypatch.setattr(desktop.sys, "executable", str(py))
    assert desktop._detached_executable() == str(pyw)
    pyw.unlink()
    assert desktop._detached_executable() == str(py)
    monkeypatch.setattr(desktop.sys, "frozen", True, raising=False)
    assert desktop._detached_executable() == str(py)
