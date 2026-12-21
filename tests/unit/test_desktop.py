"""桌面启动器的纯函数部分。

窗口本身没法在 CI 里断言（要么没桌面、要么是个黑盒），但"启动前把路径铺好"
和"错误页把日志里的尖括号转义掉"这两件事恰恰是最容易悄悄坏的部分。
"""

from __future__ import annotations

import socket
from pathlib import Path

from universal_agent.interfaces.desktop import desktop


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
