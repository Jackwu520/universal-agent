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

**单写者约束**：按**规范化 data_dir** 持有 OS 级独占写者锁（Windows `msvcrt.locking`
/ POSIX `fcntl.flock`），从启动前一直持有到进程停止；异常退出由 OS 自动释放。
锁文件只是 rendezvous 点，端口/PID/healthz 仍只作探测，不参与所有权判定。第二个
写入后端要么复用现有健康实例、要么明确拒绝，绝不覆盖控制文件。CLI 写入口
（`chat` / `run`）共享同一所有权契约：先按 probe 契约拒绝已有后端/残留态，再
非阻塞抢同一把锁；抢不到就拒绝写入，不抢目录。锁是**进程级、按 data_dir** 的，
不引入跨 Runtime 的全局锁，同一 Runtime 内部会话/模型/工具/子代理并发不受影响。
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
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if sys.platform == "win32":  # pragma: no cover - 平台分支
    import msvcrt
else:  # pragma: no cover - 平台分支
    import fcntl

if TYPE_CHECKING:  # pragma: no cover - 只为类型检查，运行时不导入
    import uvicorn

from universal_agent.config.settings import (
    Settings,
    load_dotenv,
)
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.notification.channels.windows_toast import desktop_notify_enabled

APP_NAME = "UniversalAgent"
PORT_FILE = "ui-port"
CONTROL_FILE = "backend.json"
# 独占锁的 rendezvous 点。文件本身不承载状态，只作为 OS 锁的载体；异常退出由 OS
# 自动释放，留下的空文件在下次启动时被直接复用，不需要"清理"。
WRITER_LOCK_FILE = "writer.lock"

_log = logging.getLogger("universal_agent.server")


class WriterBusyError(RuntimeError):
    """同一 data_dir 已有活跃写者持有独占锁；调用方必须拒绝写入而非抢目录。"""


@dataclass(frozen=True, slots=True)
class WriterLock:
    """一次成功获取的独占写者锁（持有 fd；释放即进程内注销所有权）。"""

    fd: int
    path: Path


def normalize_data_dir(data_dir: Path) -> Path:
    """统一 data_dir 的键：符号链接/相对路径/`.` 段都折叠成同一个绝对路径。"""
    return Path(data_dir).expanduser().resolve()


def writer_lock_path(data_dir: Path) -> Path:
    return normalize_data_dir(data_dir) / WRITER_LOCK_FILE


def _acquire_fd(fd: int) -> None:
    """非阻塞拿独占锁；拿不到就抛 `WriterBusyError`（不等待、不覆盖）。"""
    os.lseek(fd, 0, os.SEEK_SET)
    if os.fstat(fd).st_size < 1:
        # Windows 的字节范围锁需要一个可锁字节；写入占位符（内容无语义）。
        os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
    try:
        if sys.platform == "win32":  # pragma: no cover - 平台分支
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - 平台分支
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise WriterBusyError(f"独占写者锁已被持有（fd={fd}）") from exc


def _release_fd(fd: int) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":  # pragma: no cover - 平台分支
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - 平台分支
            fcntl.flock(fd, fcntl.LOCK_UN)


def acquire_writer_lock(data_dir: Path) -> WriterLock:
    """按规范化 data_dir 抢独占写者锁。调用方负责在结束时 `release_writer_lock`。"""
    path = writer_lock_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _acquire_fd(fd)
    except BaseException:
        os.close(fd)
        raise
    return WriterLock(fd=fd, path=path)


def release_writer_lock(lock: WriterLock) -> None:
    """释放独占锁并关 fd；异常退出时 OS 也会自动释放，不留死锁。"""
    _release_fd(lock.fd)
    with contextlib.suppress(OSError):
        os.close(lock.fd)


@contextmanager
def exclusive_writer(data_dir: Path) -> Iterator[WriterLock]:
    """持有独占写者锁至 with 块结束——用于后端进程全生命周期。"""
    lock = acquire_writer_lock(data_dir)
    try:
        yield lock
    finally:
        release_writer_lock(lock)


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
        proxy_headers=False,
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
    payload = json.dumps(
        {"port": port, "token": token, "pid": pid, "started_at": time.time()},
        ensure_ascii=False,
    )
    # 含令牌的控制文件强制 0600：先收紧既有目标权限，再走共享原子写
    # （atomic_write_text 会保留目标既有权限位，且私有 tmp 本身以 0600 创建）。
    if os.name == "posix":
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    atomic_write_text(path, payload)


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

# `--force-new` 在共享数据目录上遇到健康后端时的拒绝启动文案：三处入口正文相同，
# 只有"排障请在隔离的数据目录进行（…）"括注里的写法按入口区分（桌面启动器支持
# --home 参数，独立后端只提 UA_DATA_DIR / --home 选项写法）。
FORCE_NEW_REMEDIATION_DESKTOP = "--home 或 UA_DATA_DIR"
FORCE_NEW_REMEDIATION_SERVER = "设置 UA_DATA_DIR 或使用不同 --home"


def force_new_shared_dir_message(url: str, *, remediation: str) -> str:
    return (
        f"拒绝启动：同一数据目录已有健康后端在运行（{url}）；"
        "--force-new 不允许在共享数据目录再启动第二个写入后端。"
        f"排障请在隔离的数据目录进行（{remediation}）。"
    )


def run_backend(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    log_level: str = "warning",
    force_new: bool = False,
) -> int:
    """前台运行独立后端，直到收到停止请求或 SIGINT/SIGTERM。

    先按规范化 data_dir 抢 OS 独占写者锁并持有到进程停止；端口/PID/healthz 只作
    探测。抢不到锁说明已有活跃写者：能复用健康实例就复用，否则明确拒绝，绝不覆盖
    控制文件。异常退出由 OS 释放锁，恢复无需人工删锁文件。
    """
    # 规范化 data_dir：锁、端口文件、控制文件、probe 必须用同一个键，否则符号链接
    # 或相对路径会绕开单写者判定。用 settings 的浅拷贝，避免改动调用方的实例。
    data_dir = normalize_data_dir(settings.data_dir)
    settings = settings.model_copy(update={"data_dir": data_dir})

    try:
        with exclusive_writer(data_dir):
            return _run_backend_locked(
                settings, host=host, port=port, log_level=log_level, force_new=force_new
            )
    except WriterBusyError:
        # 锁被别人持有：探测一下是健康实例（可复用）还是正在启动/状态不明（拒绝）。
        # 关键：抢不到锁时绝不写端口/控制文件，避免污染现有写者的所有权记录。
        probe = probe_backend(data_dir, host)
        if probe.state == "running" and probe.url is not None:
            if force_new:
                msg = force_new_shared_dir_message(
                    probe.url, remediation=FORCE_NEW_REMEDIATION_SERVER
                )
                _log.error(msg)
                print(msg, file=sys.stderr, flush=True)
                return 1
            print(f"后端已在运行：{probe.url}", flush=True)
            return 0
        msg = (
            f"拒绝启动：同一数据目录已有活跃写者持有独占锁（{data_dir}），"
            f"probe={probe.state}。第二个后端不会抢目录或覆盖控制文件；"
            "请复用现有实例、停止它，或改用隔离数据目录（UA_DATA_DIR / --home）。"
        )
        _log.error(msg)
        print(msg, file=sys.stderr, flush=True)
        return 1


def _run_backend_locked(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    log_level: str = "warning",
    force_new: bool = False,
) -> int:
    """已在独占写者锁保护下的启动逻辑；端口/控制文件按所有权写入与清理。"""
    import uvicorn

    data_dir = settings.data_dir
    probe = probe_backend(data_dir, host)
    if probe.state == "running" and probe.url is not None:
        if force_new:
            msg = force_new_shared_dir_message(probe.url, remediation=FORCE_NEW_REMEDIATION_SERVER)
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
        if port:
            # 显式端口通常由反向代理/健康检查固定引用。偷偷换成随机端口会让
            # 部署看似成功，代理却仍指向旧服务；仅 port=0 的桌面自动发现可回退。
            msg = f"拒绝启动：指定端口 {host}:{port} 不可用（{exc}）；未切换端口"
            _log.error(msg)
            print(msg, file=sys.stderr, flush=True)
            return 1
        _log.warning("端口 %s 不可用（%s），改由内核分配", hint, exc)
        sock = bind_local(host, 0)
    actual = sock.getsockname()[1]
    url = f"http://{host}:{actual}"
    # 管理凭据跨重启复用：桌面窗口的管理会话是 HttpOnly cookie（cookie 不分端口），
    # 后端每次重启都换 token 会让已开窗口的管理面（操作台"模型请求"、审批）全部
    # 403——普通聊天照常，用户只看到"数据没了"（2026-12-22 真实故障：force-new
    # 重启后旧窗口一直 403）。token 本来就持久化在数据目录 backend.json，复用不
    # 增加暴露面；只有首次启动（无合法控制文件）才生成新值。
    existing = read_control(data_dir)
    token = str(existing["token"]) if existing is not None else secrets.token_urlsafe(24)

    holder: dict[str, uvicorn.Server] = {}

    def request_stop() -> None:
        server = holder.get("server")
        if server is not None:
            server.should_exit = True

    remember_port(data_dir, actual)
    write_control(data_dir, port=actual, token=token, pid=os.getpid())
    try:
        from universal_agent.interfaces.api.app import create_app

        app = create_app(
            settings,
            control_token=token,
            request_stop=request_stop,
            desktop_notify=desktop_notify_enabled(),
        )
        config = uvicorn.Config(
            app,
            log_config=None,
            log_level=log_level,
            access_log=False,
            proxy_headers=False,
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
    # 打包后没有控制台：后端在配置加载/导入阶段崩在 stderr 上，DEVNULL 会让
    # 退出码 5 变成无头悬案。落一份独立 spawn 日志，和 app.log 分开看。
    log_dir = home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    spawn_log = log_dir / "backend-spawn.log"
    with spawn_log.open("ab") as log_handle:
        log_handle.write(f"\n=== spawn backend {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
        log_handle.flush()
        kwargs: dict[str, Any] = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if os.name == "nt":
            # DETACHED_PROCESS 在 Windows 上会为新进程分配独立控制台，
            # 必须同时给 CREATE_NO_WINDOW，否则每次拉起后端都弹一个常驻黑框。
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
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
            spawn_log = data_dir.parent / "logs" / "backend-spawn.log"
            tail = ""
            try:
                tail = "\n".join(
                    spawn_log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
                )
            except OSError:
                pass
            hint = f"；最近输出见 {spawn_log}"
            if tail:
                hint += f"\n{tail}"
            raise RuntimeError(f"后端进程提前退出（退出码 {proc.returncode}）{hint}")
        time.sleep(0.05)
    raise RuntimeError(f"后端 {timeout_s:.0f}s 内没有就绪，看日志 app.log")


# —— 后端进程入口：`python -m universal_agent.interfaces.api.server` ——

# 独立后端与桌面启动器共用的 8 个参数；默认值/action/help 唯一定义于此。
# 顺序即独立后端 help 的参数顺序；桌面入口通过 order/help_overrides/after 保留自身
# 历史顺序与措辞，确保两个入口的 argparse help 输出逐字不变。
_SHARED_ARG_SPECS: dict[str, dict[str, Any]] = {
    "--home": {"default": None, "help": "覆盖 UA_HOME（桌面形态数据目录根）"},
    "--host": {"default": "127.0.0.1"},
    "--port": {"type": int, "default": 0, "help": "0 = 复用/内核分配"},
    "--log-level": {"default": "INFO"},
    "--debug": {"action": "store_true"},
    "--status": {"action": "store_true", "help": "查询当前数据目录的后端是否在运行"},
    "--stop": {"action": "store_true", "help": "请求当前数据目录的后端正常停止"},
    "--force-new": {
        "action": "store_true",
        "help": (
            "忽略失效/残留的端口与控制文件重新启动；同一数据目录已有健康后端时仍会拒绝。"
            "排障请在隔离数据目录进行"
        ),
    },
}
_SHARED_ARG_ORDER = tuple(_SHARED_ARG_SPECS)


def add_shared_arguments(
    parser: argparse.ArgumentParser,
    *,
    order: Sequence[str] | None = None,
    help_overrides: Mapping[str, str | None] | None = None,
    after: Mapping[str, Callable[[argparse.ArgumentParser], None]] | None = None,
) -> None:
    """向解析器添加后端/桌面共用的参数定义。

    `order` 指定共享参数顺序（默认独立后端顺序），`help_overrides` 覆盖个别 help 文案，
    `after` 在指定共享参数之后插入调用方自有参数（`""` 表示全部共享参数之后）。
    """
    overrides = help_overrides or {}
    hooks = after or {}
    for option in order or _SHARED_ARG_ORDER:
        kwargs = dict(_SHARED_ARG_SPECS[option])
        if option in overrides:
            kwargs["help"] = overrides[option]
        parser.add_argument(option, **kwargs)
        hook = hooks.get(option)
        if hook is not None:
            hook(parser)
    tail = hooks.get("")
    if tail is not None:
        tail(parser)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="universal-agent-backend")
    parser.add_argument("--desktop", action="store_true", help="使用桌面/安装形态的路径与 .env")
    add_shared_arguments(parser)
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
        from universal_agent.observability.logging import setup_logging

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
