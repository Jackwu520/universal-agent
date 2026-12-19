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

    这里从 config 模块自身位置推期望值，避免把仓库路径写死；之前多退了一层，
    指到 <repo>/src/frontend/dist，导致根路径 404 且没有任何启动报错。
    `dist` 不进版本库、CI 也不构建，所以把 is_dir 钉成真，让断言只测路径层级。
    """
    from universal_agent.platform.configuration import config as config_module
    from universal_agent.platform.configuration.config import _default_ui_dir

    expected = Path(config_module.__file__).resolve().parents[4] / "frontend" / "dist"
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    assert _default_ui_dir() == expected
