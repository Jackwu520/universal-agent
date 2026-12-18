"""独立后端服务：进程入口、端口/控制文件与桌面启动器共享的宿主原语。

**职责边界**：这里只负责"后端进程怎么起来、怎么被发现、怎么被正常停掉"，
不复制任何 Runtime / 调度逻辑——真正的服务都在 `interfaces/api/app.py` 的
`create_app()` lifespan 里按统一生命周期启动。

**两套布局保持一致**：
- 桌面/安装形态：数据目录是 `UA_HOME/data`（`bootstrap_env` 会铺好）；
- 仓库/CLI 形态：数据目录由 `Settings.load()` 解析（默认 `<workspace>/.ua`）。
端口文件 `ui-port` 与控制文件 `backend.json` 都放在数据目录下，因此同一
`data_dir` 的"运行中检测"和"停止"能命中同一个后端。

**安全边界**：端口只绑定回环地址（默认 `127.0.0.1`）；控制停止端点还要求
随机令牌（写在数据目录的 `backend.json`）与回环客户端校验。它不是身份鉴权，
只是避免本机网页/误触调用，且只应在受信任的本机环境使用。

**单写者约束（尽力而为，不是跨进程锁）**：`probe_backend` 区分"无后端 / 健康运行 /
残留或不可达"。CLI 写入口（`chat` / `run`）在同一 data_dir 已有健康后端或状态
不确定时拒绝直接执行；`--force-new` 只用于清理失效/残留文件，不会在同一 data_dir
启动第二个写入后端。检查与绑定之间仍存在并发启动竞态（GATE-5 未批），不声称通用
多进程安全。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 只为类型检查，运行时不导入
    import uvicorn

from universal_agent.platform.configuration.config import Settings, load_dotenv

APP_NAME = "UniversalAgent"
PORT_FILE = "ui-port"
CONTROL_FILE = "backend.json"

_log = logging.getLogger("universal_agent.server")


# —— 桌面/安装形态的路径与设置（桌面启动器与后端进程共用）——


def app_home() -> Path:
    """用户数据根目录。

    `UA_HOME` 优先：便携版、测试、以及"我想把数据放 D 盘"都靠它，
    不必为此加一个新的命令行参数。
    """
    override = os.environ.get("UA_HOME")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return (root / APP_NAME).resolve()


def resource_root() -> Path:
    """`frontend/dist` 与 `src/` 该去哪儿找。

    本模块位于 `src/universal_agent/interfaces/api/server.py`，源码态仓库根是
    `parents[4]`；PyInstaller 把包解到 `sys._MEIPASS`，那时 `__file__` 在临时
    目录里，只能直接用它。
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parents[4]


def bootstrap_env() -> dict[str, Path]:
    """在 `Settings.load()` **之前**把绝对路径铺进环境变量（全部 `setdefault`）。"""
    home = app_home()
    paths = {
        "data": home / "data",
        "skills": home / "skills",
        "workspace": home / "workspace",
        "logs": home / "logs",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)

    os.environ.setdefault("UA_DATA_DIR", str(paths["data"]))
    os.environ.setdefault("UA_SKILLS_DIR", str(paths["skills"]))
    os.environ.setdefault("UA_MEMORY_FILE", str(paths["data"] / "memory.jsonl"))
    os.environ.setdefault("UA_MCP_SERVERS_FILE", str(paths["data"] / "mcp.json"))
    ui_dir = resource_root() / "frontend" / "dist"
    if ui_dir.is_dir():
        os.environ.setdefault("UA_UI_DIR", str(ui_dir))
    return paths


def configure_logging(logs_dir: Path, *, debug: bool = False, level: str = "INFO") -> Path:
    """日志落盘，并把崩溃钩子接到日志上。重复调用会替换 handler。"""
    log_file = logs_dir / "app.log"
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    handlers: list[logging.Handler] = [file_handler]
    if debug:
        stream_handler = logging.StreamHandler(stream=sys.stderr)
        stream_handler.setFormatter(formatter)
        handlers.append(stream_handler)
    logging.basicConfig(level=level, handlers=handlers, force=True)

    def _excepthook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
        logging.getLogger("universal_agent").critical("未捕获异常", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        name = getattr(args.thread, "name", "?")
        if args.exc_value is None:
            logging.getLogger("universal_agent").critical("线程 %s 异常退出", name)
            return
        logging.getLogger("universal_agent").critical(
            "线程 %s 崩了",
            name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook
    return log_file


def desktop_settings(paths: Mapping[str, Path]) -> Settings:
    """桌面/安装形态的 `Settings`：机器级 `.env` 优先，env_file 指向它。"""
    home_env = load_dotenv(app_home() / ".env")
    settings = Settings.load(workspace=paths["workspace"], env={**home_env, **os.environ})
    # 前端改配置要写回这一份，否则会被 workspace/.env 盖掉或写进一个没人读的文件。
    return settings.model_copy(update={"env_file": app_home() / ".env"})


# —— 本地回环 socket 与 uvicorn 线程包装（测试/嵌入式仍可用）——


def bind_local(host: str = "127.0.0.1", port: int = 0) -> socket.socket:
    """先 bind 再交给 uvicorn，而不是让 uvicorn 自己 bind。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    return sock


def start_server(
    app: Any, sock: socket.socket, *, log_level: str = "warning"
) -> tuple[uvicorn.Server, threading.Thread]:
    """后台线程里跑 uvicorn（桌面 selftest 与嵌入式测试用）。"""
    import uvicorn

    config = uvicorn.Config(
        app,
        log_config=None,
        log_level=log_level,
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, name="ua-server", daemon=True
    )
    thread.start()
    return server, thread


def wait_until_ready(
    server: uvicorn.Server, thread: threading.Thread, *, timeout_s: float = 15.0
) -> None:
    """等 `server.started`；不等的话窗口/客户端会先加载撞上 connection refused。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if server.started:
            return
        if not thread.is_alive():
            raise RuntimeError("后端线程已退出，启动失败——看日志 app.log")
        time.sleep(0.02)
    raise RuntimeError(f"后端 {timeout_s:.0f}s 内没有就绪，看日志 app.log")


def stop_server(
    server: uvicorn.Server, thread: threading.Thread, *, timeout_s: float = 5.0
) -> None:
    """停止内嵌线程版 uvicorn：`should_exit` 走 lifespan finally 释放资源。"""
    server.should_exit = True
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        _log.warning("后端 %ss 内没退出，可能有后台命令或 MCP 连接没被回收", timeout_s)


# —— 端口文件 / 运行中检测（按 data_dir 定位，桌面与 CLI 共用）——


def port_file(data_dir: Path) -> Path:
    """端口记录放在数据目录下：和 worlds.json、mcp.json 同级。"""
    return data_dir / PORT_FILE


def control_file(data_dir: Path) -> Path:
    """独立后端的控制信息（端口、令牌、pid）。仅数据目录可读。"""
    return data_dir / CONTROL_FILE


def read_port(data_dir: Path) -> int | None:
    """读上一次记下的端口；文件不在、内容不是数字、越界，都算"没有"。"""
    try:
        port = int(port_file(data_dir).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return port if 1024 < port < 65536 else None


def remember_port(data_dir: Path, port: int) -> None:
    try:
        port_file(data_dir).parent.mkdir(parents=True, exist_ok=True)
        port_file(data_dir).write_text(str(port), encoding="utf-8")
    except OSError as exc:  # 记不下就记不下，不能因此起不来
        _log.warning("写端口文件失败：%s", exc)


def forget_port(data_dir: Path, port: int) -> None:
    """只删自己写的那一份：第二个实例退出时不该抹掉第一个的地址。"""
    path = port_file(data_dir)
    try:
        if path.read_text(encoding="utf-8").strip() == str(port):
            path.unlink()
    except OSError:
        pass


def read_control(data_dir: Path) -> dict[str, Any] | None:
    """读控制文件；字段不合法按"没有"处理，避免拿坏令牌去调用。"""
    try:
        raw = json.loads(control_file(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    port = raw.get("port")
    token = raw.get("token")
    pid = raw.get("pid")
    if not isinstance(port, int) or not (1024 < port < 65536):
        return None
    if not isinstance(token, str) or not token:
        return None
    if pid is not None and not isinstance(pid, int):
        return None
    return {"port": port, "token": token, "pid": pid}


def write_control(data_dir: Path, *, port: int, token: str, pid: int) -> None:
    path = control_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"port": port, "token": token, "pid": pid, "started_at": time.time()},
        ensure_ascii=False,
    )
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    with contextlib.suppress(OSError):
        tmp.chmod(0o600)
    tmp.replace(path)


def clear_control(data_dir: Path, *, port: int, token: str) -> None:
    """只删自己写的那一份控制文件（按端口+令牌匹配）。"""
    info = read_control(data_dir)
    if info is not None and info["port"] == port and info["token"] == token:
        with contextlib.suppress(OSError):
            control_file(data_dir).unlink()


def _alive(url: str, *, timeout: float = 1.0) -> bool:
    """`/healthz` 能回 `{"status":"ok"}` 才算"我们的后端还活着"。"""
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read(256).decode("utf-8", "replace").replace(" ", "")
            return resp.status == 200 and '"status":"ok"' in body
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class BackendProbe:
    """同一 data_dir 的后端判定结果。

    `state` 取值：
    - `stopped`：没有端口/控制文件，可以安全地由本进程直接使用该数据目录；
    - `running`：健康后端在服务，`url` 可用；
    - `stale`：文件存在但内容无效（损坏/半截写入），无法判断有没有写者；
    - `unreachable`：文件指向一个地址，但 `/healthz` 不通（可能正在启动、已崩溃
      或进程被强杀留下残留文件），同样不能当成"没有后端"。
    """

    state: str
    url: str | None = None
    detail: str = ""


def probe_backend(data_dir: Path, host: str = "127.0.0.1") -> BackendProbe:
    """判定同一 data_dir 的后端状态：区分"没有/在跑/残留或不可达"。

    `running_instance` 只回答"有没有健康后端"；写入口需要区分后两种失败态，
    否则残留文件会被静默当成"没有后端"而绕过单写者限制。
    """
    pfile = port_file(data_dir)
    cfile = control_file(data_dir)
    has_port = pfile.exists()
    has_control = cfile.exists()
    if not has_port and not has_control:
        return BackendProbe("stopped")
    info = read_control(data_dir) if has_control else None
    port = info["port"] if info is not None else read_port(data_dir)
    if port is None:
        return BackendProbe(
            "stale",
            detail=f"端口/控制文件存在但内容无效（{pfile.name}/{cfile.name}）",
        )
    url = f"http://{host}:{port}"
    if _alive(f"{url}/healthz"):
        return BackendProbe("running", url=url)
    return BackendProbe(
        "unreachable",
        detail=f"端口/控制文件指向 {url}，但后端不可达（可能仍在启动或已异常退出）",
    )


def running_instance(data_dir: Path, host: str = "127.0.0.1") -> str | None:
    """同一 data_dir 下是否有健康的后端在跑；在就返回 URL。"""
    probe = probe_backend(data_dir, host)
    return probe.url if probe.state == "running" else None


def preferred_port(data_dir: Path, host: str = "127.0.0.1") -> int:
    """能复用上次的端口就复用，否则返回 0 让内核分配。"""
    port = read_port(data_dir)
    if port is None:
        return 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.3)
        if probe.connect_ex((host, port)) == 0:
            return 0  # 有人占着（可能不是我们），交给内核
    return port


# —— 显式停止：本机控制端点 + 轮询确认 ——


def request_backend_stop(
    data_dir: Path, host: str = "127.0.0.1", *, timeout: float = 5.0
) -> tuple[bool, str]:
    """请求独立后端正常停止；返回 (是否已受理, 说明)。"""
    import urllib.error
    import urllib.request

    info = read_control(data_dir)
    if info is None:
        return False, "找不到控制文件 backend.json（后端可能不是通过独立后端入口启动的）"
    url = f"http://{host}:{info['port']}/control/stop"
    request = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-UA-Control-Token": info["token"],
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:  # URLError/TimeoutError 等都算"没受理"
        return False, f"{type(exc).__name__}: {exc}"


def wait_backend_stopped(data_dir: Path, host: str = "127.0.0.1", *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running_instance(data_dir, host) is None:
            return True
        time.sleep(0.05)
    return running_instance(data_dir, host) is None


def status_backend(data_dir: Path, host: str = "127.0.0.1") -> int:
    """打印当前 data_dir 的后端状态；运行中返回 0，未运行/不确定返回 1。"""
    probe = probe_backend(data_dir, host)
    if probe.state == "running" and probe.url is not None:
        print(f"运行中：{probe.url}", flush=True)
        return 0
    if probe.state == "stopped":
        print(f"未运行（data_dir={data_dir}）", flush=True)
    else:
        print(f"未运行（data_dir={data_dir}；{probe.detail}）", flush=True)
    return 1


def stop_backend(data_dir: Path, host: str = "127.0.0.1") -> int:
    """请求当前 data_dir 的后端正常停止并等待退出；成功返回 0，否则返回 1。"""
    if running_instance(data_dir, host) is None:
        print(f"没有正在运行的后端（data_dir={data_dir}）", flush=True)
        return 1
    ok, detail = request_backend_stop(data_dir, host)
    if not ok:
        print(f"停止请求未被受理：{detail}", file=sys.stderr, flush=True)
        return 1
    if wait_backend_stopped(data_dir, host):
        print("后端已停止", flush=True)
        return 0
    print("已发出停止请求，但等待退出超时", file=sys.stderr, flush=True)
    return 1


# —— 独立后端启动 ——


def run_backend(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    log_level: str = "warning",
    force_new: bool = False,
) -> int:
    """前台运行独立后端，直到收到停止请求或 SIGINT/SIGTERM。

    端口文件与控制文件在启动时写入、退出时按所有权清理；lifespan 抛错时
    uvicorn 会结束 `server.run()`，此处的 finally 仍负责收尾，不会留下死端口文件。
    """
    import uvicorn

    data_dir = settings.data_dir
    probe = probe_backend(data_dir, host)
    if probe.state == "running" and probe.url is not None:
        if force_new:
            msg = (
                f"拒绝启动：同一数据目录已有健康后端在运行（{probe.url}）；"
                "--force-new 不允许在共享数据目录再启动第二个写入后端。"
                "排障请在隔离的数据目录进行（设置 UA_DATA_DIR 或使用不同 --home）。"
            )
            _log.error(msg)
            print(msg, file=sys.stderr, flush=True)
            return 1
        print(f"后端已在运行：{probe.url}", flush=True)
        return 0
    if probe.state in ("stale", "unreachable") and not force_new:
        msg = (
            f"拒绝启动：{probe.detail}。为避免误判覆盖，请先确认没有后端在运行；"
            "确认后可加 --force-new 清理残留后重启，或改用隔离数据目录。"
        )
        _log.error(msg)
        print(msg, file=sys.stderr, flush=True)
        return 1

    hint = port or preferred_port(data_dir, host)
    try:
        sock = bind_local(host, hint)
    except OSError as exc:
        _log.warning("端口 %s 不可用（%s），改由内核分配", hint, exc)
        sock = bind_local(host, 0)
    actual = sock.getsockname()[1]
    url = f"http://{host}:{actual}"
    token = secrets.token_urlsafe(24)

    holder: dict[str, uvicorn.Server] = {}

    def request_stop() -> None:
        server = holder.get("server")
        if server is not None:
            server.should_exit = True

    remember_port(data_dir, actual)
    write_control(data_dir, port=actual, token=token, pid=os.getpid())
    try:
        from universal_agent.interfaces.api.app import create_app

        app = create_app(settings, control_token=token, request_stop=request_stop)
        config = uvicorn.Config(
            app,
            log_config=None,
            log_level=log_level,
            access_log=False,
            lifespan="on",
            # 有 SSE 长连接时优雅退出不能被无限挂住；5s 足够让常规请求收尾。
            timeout_graceful_shutdown=5,
        )

        class _BackendServer(uvicorn.Server):
            """在 lifespan 真正就绪后才打印 URL；启动失败不冒充已启动。"""

            def __init__(self, config: Any, on_started: Callable[[], None]) -> None:
                super().__init__(config)
                self._on_started = on_started

            async def startup(self, sockets: list[socket.socket] | None = None) -> None:
                await super().startup(sockets=sockets)
                if self.started:
                    self._on_started()

        def announce_started() -> None:
            print(f"后端已启动：{url}", flush=True)

        server = _BackendServer(config, announce_started)
        holder["server"] = server
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:  # pragma: no cover - 前台 Ctrl+C
            pass
        except SystemExit:
            # uvicorn 在 lifespan 启动失败时 sys.exit(STARTUP_FAILURE)。统一转成
            # 返回码 1，便于调用方与测试稳定判断"启动失败"。
            pass
        return 0 if server.started else 1
    finally:
        with contextlib.suppress(Exception):
            forget_port(data_dir, actual)
        with contextlib.suppress(Exception):
            clear_control(data_dir, port=actual, token=token)
        with contextlib.suppress(Exception):
            sock.close()


# —— 桌面客户端：拉起独立后端并等待就绪 ——


def spawn_backend(
    *,
    home: Path,
    host: str = "127.0.0.1",
    port: int = 0,
    log_level: str = "INFO",
    debug: bool = False,
    force_new: bool = False,
) -> subprocess.Popen[bytes]:
    """以独立进程拉起后端（父进程退出后继续运行）。

    源码头启动走桌面模块的隐藏参数 `--serve-backend`；打包后同一可执行文件带该
    参数即后端模式。`PYTHONPATH` 显式指向当前源码根，避免多 worktree 场景误导入
    另一份安装副本。
    """
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--serve-backend"]
    else:
        cmd = [
            sys.executable,
            "-m",
            "universal_agent.interfaces.desktop.desktop",
            "--serve-backend",
        ]
    cmd.extend(["--host", host, "--port", str(port), "--log-level", log_level])
    if debug:
        cmd.append("--debug")
    if force_new:
        cmd.append("--force-new")

    env = os.environ.copy()
    env["UA_HOME"] = str(home)
    src = resource_root() / "src"
    if src.is_dir():
        previous = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(src) + (os.pathsep + previous if previous else "")
    kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def wait_for_backend(
    data_dir: Path,
    host: str = "127.0.0.1",
    *,
    timeout_s: float = 20.0,
    proc: subprocess.Popen[bytes] | None = None,
) -> str:
    """轮询等独立后端健康；进程提前退出则立刻报错（不白等到超时）。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        url = running_instance(data_dir, host)
        if url is not None:
            return url
        if proc is not None and proc.poll() is not None:
            url = running_instance(data_dir, host)
            if url is not None:
                return url
            raise RuntimeError(f"后端进程提前退出（退出码 {proc.returncode}）")
        time.sleep(0.05)
    raise RuntimeError(f"后端 {timeout_s:.0f}s 内没有就绪，看日志 app.log")


# —— 后端进程入口：`python -m universal_agent.interfaces.api.server` ——


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="universal-agent-backend")
    parser.add_argument("--desktop", action="store_true", help="使用桌面/安装形态的路径与 .env")
    parser.add_argument("--home", default=None, help="覆盖 UA_HOME（桌面形态数据目录根）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 = 复用/内核分配")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--status", action="store_true", help="查询当前数据目录的后端是否在运行")
    parser.add_argument("--stop", action="store_true", help="请求当前数据目录的后端正常停止")
    parser.add_argument(
        "--force-new",
        action="store_true",
        help=(
            "忽略失效/残留的端口与控制文件重新启动；同一数据目录已有健康后端时仍会拒绝。"
            "排障请在隔离数据目录进行"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.home:
        os.environ["UA_HOME"] = args.home

    if args.desktop or args.home:
        paths = bootstrap_env()
        configure_logging(paths["logs"], debug=args.debug, level=args.log_level.upper())
        settings = desktop_settings(paths)
        uvicorn_level = "info" if args.debug else "warning"
    else:
        from universal_agent.platform.infrastructure.logging.logging import setup_logging

        settings = Settings.load()
        setup_logging(args.log_level.upper(), json_output=settings.json_logs)
        uvicorn_level = args.log_level.lower()

    if args.status:
        return status_backend(settings.data_dir, args.host)
    if args.stop:
        return stop_backend(settings.data_dir, args.host)

    try:
        return run_backend(
            settings,
            host=args.host,
            port=args.port,
            log_level=uvicorn_level,
            force_new=args.force_new,
        )
    except Exception as exc:  # 启动前失败（配置/端口/运行时不满足）给人话
        _log.error("后端启动失败：%s: %s", type(exc).__name__, exc)
        print(f"后端启动失败：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":  # pragma: no cover - 进程入口
    raise SystemExit(main())
