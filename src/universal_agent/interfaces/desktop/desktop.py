"""桌面端启动器：一个进程里同时跑后端和窗口。

**这不是"桌面版的另一套实现"**——后端仍是 `create_app()`，前端仍是 `frontend/dist`，
本模块只做四件"只有双击启动才会暴露"的事：

1. 把 workspace / data / skills / memory / mcp / ui 全部指到用户目录
   （否则 `cwd` 是安装目录，`Settings.load()` 末尾的 mkdir 当场抛异常，
   而那时窗口还没建，用户看到的是"双击没反应"）；
2. 把日志落盘（`--windowed` 下没有控制台，异常全进虚空）；
3. 由内核分配端口并把**已 listen 的 socket** 交给 uvicorn（没有 TOCTOU）；
4. 把窗口和 uvicorn 的生命周期绑在一起（关窗必须让 `lifespan` 收掉后台命令）。

用法：

```bash
python -m universal_agent.interfaces.desktop.desktop          # 开窗
python -m universal_agent.interfaces.desktop.desktop --debug  # 带控制台日志 + devtools
python -m universal_agent.interfaces.desktop.desktop --no-window  # 只起后端，打 URL（冒烟用）
```
"""

from __future__ import annotations

import argparse
import html
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 只为类型检查，运行时不导入
    import uvicorn

APP_NAME = "UniversalAgent"
WINDOW_TITLE = "Universal Agent"

_log = logging.getLogger("universal_agent.desktop")

# 上一次启动用的是哪个端口。存在的唯一理由是**稳定**：端口由内核随机分配时，
# 进程一重启，旧窗口/旧标签页里那个地址就永久失效，页面只剩一句 `Failed to fetch`。
PORT_FILE = "ui-port"

# msedge 在这个时间内退出，就认为它只是把 URL 转交给了已在跑的实例，而不是窗口被关了。
# 真实的窗口最短也要几百毫秒才起来，2.5 秒足够区分"转交（几十毫秒）"和"窗口真的崩了"。
HANDOFF_GRACE_S = 2.5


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
    """`frontend/dist` 该去哪儿找。

    源码态是仓库根（`parents[3]`）；PyInstaller 把包解到 `sys._MEIPASS`，
    那时 `__file__` 在临时目录里，`parents[3]` 指向垃圾——现象是窗口开了白屏。
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parents[3]


def bootstrap_env() -> dict[str, Path]:
    """在 `Settings.load()` **之前**把绝对路径铺进环境变量。

    全部用 `setdefault`：源码态下 `ua` CLI 与 pytest 的路径**一丝不动**，
    只有本模块启动时才改。调试时想临时覆盖也仍然有效。
    """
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
    """日志落盘，并把崩溃钩子接到日志上。

    `threading.excepthook` 不是凑数：uvicorn 跑在后台线程里，
    那个线程抛异常时默认行为只是往 stderr 打一行——而 `--windowed` 下 stderr 是黑洞。
    """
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


def bind_local(host: str = "127.0.0.1", port: int = 0) -> socket.socket:
    """先 bind 再交给 uvicorn，而不是让 uvicorn 自己 bind。

    两个理由：端口由内核分配（8000 被占是常态）；以及**没有 TOCTOU**——
    窗口拿到 URL 时 socket 已经在 listen，不存在"探测到空闲、真 bind 时被抢走"的窗口期。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    return sock


def port_file(home: Path) -> Path:
    """端口记录放在 data/ 下：和 worlds.json、mcp.json 同级，卸载时一起走。"""
    return home / "data" / PORT_FILE


def _alive(url: str, *, timeout: float = 1.0) -> bool:
    """`/healthz` 能回 `{"status":"ok"}` 才算"我们的后端还活着"。

    只探 TCP 连通性不够：那个端口可能被别的程序占了，复用它会开出一个
    指向陌生服务的窗口，报错还更难懂。
    """
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read(256).decode("utf-8", "replace").replace(" ", "")
            return resp.status == 200 and '"status":"ok"' in body
    except Exception:
        return False


def read_port(home: Path) -> int | None:
    """读上一次记下的端口；文件不在、内容不是数字、越界，都算"没有"。"""
    try:
        port = int(port_file(home).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return port if 1024 < port < 65536 else None


def running_instance(home: Path, host: str = "127.0.0.1") -> str | None:
    """上一次启动的那个后端还在吗？在就返回它的 URL。

    这是**单实例**的实现方式：以前双击第二次会起第二个后端、抢一个新的随机端口，
    于是屏幕上出现两个看起来一样的窗口，而只有一个是活的——用户点哪个中哪个全凭运气。
    """
    port = read_port(home)
    if port is None:
        return None
    url = f"http://{host}:{port}"
    return url if _alive(f"{url}/healthz") else None


def preferred_port(home: Path, host: str = "127.0.0.1") -> int:
    """能复用上次的端口就复用，否则返回 0 让内核分配。

    复用不是为了好看：前端请求走同源相对路径，页面一旦停在旧端口上，
    后端换了端口它就是一堆 `Failed to fetch`。端口稳定，刷新页面才有意义。
    """
    port = read_port(home)
    if port is None:
        return 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.3)
        if probe.connect_ex((host, port)) == 0:
            return 0  # 有人占着（可能不是我们），交给内核
    return port


def remember_port(home: Path, port: int) -> None:
    try:
        port_file(home).write_text(str(port), encoding="utf-8")
    except OSError as exc:  # 记不下就记不下，不能因此起不来
        _log.warning("写端口文件失败：%s", exc)


def forget_port(home: Path, port: int) -> None:
    """只删自己写的那一份：第二个实例退出时不该抹掉第一个的地址。"""
    path = port_file(home)
    try:
        if path.read_text(encoding="utf-8").strip() == str(port):
            path.unlink()
    except OSError:
        pass


def start_server(
    app: Any, sock: socket.socket, *, log_level: str = "warning"
) -> tuple[uvicorn.Server, threading.Thread]:
    """后台线程里跑 uvicorn。

    `log_config=None` 是刻意的：uvicorn 默认会用自己的 logging 配置覆盖 root handler，
    那样前面配好的文件日志就白配了。
    """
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
    """等 `server.started`。

    不等的话窗口会先加载，撞上 connection refused，用户看到一次白屏再自己刷新——
    这类"重开一下就好了"的 bug 最后没人会查。
    """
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
    """关窗前必须走这一步。

    `should_exit` 让 uvicorn 走 lifespan 的 finally → `Runtime.close()` →
    `ExecRegistry.close_all()`；不 join 的话，那条 `shell` 起的后台扫描会活过窗口。
    """
    server.should_exit = True
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        _log.warning("后端 %ss 内没退出，可能有后台命令或 MCP 连接没被回收", timeout_s)


def find_browser() -> Path | None:
    """找一个能开 `--app` 窗口的 Chromium 浏览器。

    顺序是 Edge → Chrome：Windows 10/11 上 Edge 一定在，而它和 WebView2 是同一个引擎，
    所以"用 Edge 开窗口"和"内嵌 WebView2"渲染结果一致，只是外壳不同。
    """
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    return next((path for path in candidates if path.is_file()), None)


def run_edge_app(url: str, *, home: Path) -> bool:
    """把 URL 开成一个没有地址栏的窗口，并等它关闭。

    为什么不用 `webbrowser.open`：那会开一个带地址栏的标签页，用户第一眼就看出"这是个网页"；
    而且标签页可能落进已存在的浏览器实例里，本进程无从知道它何时被关掉。

    独立的 `--user-data-dir` 本来是为了避开"交给已在运行的 Edge"——
    但它只挡住了**用户自己的** Edge，挡不住**我们自己上一次留下的窗口**：
    那个窗口还开着（后端已死，页面停在旧端口），带着同一个 profile，
    于是新起的 msedge 立刻把 URL 转交给它并退出。以前这里等的是"msedge 退出"，
    结果就是服务被当场收掉——窗口还在，一刷新全是 `Failed to fetch`。

    所以返回值是"窗口是否被别人接管"：接管了就只能保持后端运行，
    不能把它当成"用户关窗"。
    """
    browser = find_browser()
    if browser is None:
        raise SystemExit("找不到 Edge 或 Chrome，无法开窗口")

    profile = home / "browser"
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        str(browser),
        f"--app={url}",
        f"--user-data-dir={profile}",
        "--window-size=1200,820",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--no-service-autorun",
        # 新 profile 首次启动时 Edge 会弹"在所有设备上同步你的浏览数据"，
        # 它盖在应用界面正中间，比任何功能 bug 都更像"这软件坏了"。这几个开关合起来关掉它。
        "--disable-features=msEdgeSidebarV2,msEdgeIdentityPromo,msEdgeSyncPromo,msEdgePromotions",
    ]
    _log.info("窗口进程 %s", browser)
    proc = subprocess.Popen(args, close_fds=True)
    try:
        proc.wait(timeout=HANDOFF_GRACE_S)
    except subprocess.TimeoutExpired:
        proc.wait()  # 正常情况：窗口活着，我们一直等到它关掉
        return False
    except KeyboardInterrupt:
        proc.terminate()
        return False
    _log.warning("窗口被已有实例接管（msedge 退出码 %s），后端保持运行", proc.returncode)
    return True


def run_window(url: str | None = None, *, html: str | None = None, debug: bool = False) -> None:
    try:
        import webview
    except ImportError as exc:  # pragma: no cover - 取决于环境
        raise SystemExit("缺少 pywebview：pip install 'universal-agent[desktop]'") from exc

    webview.create_window(
        WINDOW_TITLE,
        url,
        html=html,
        width=1200,
        height=820,
        min_size=(900, 640),
    )
    webview.start(gui="edgechromium", debug=debug)


def _log_tail(log_file: Path, lines: int = 26) -> str:
    """错误页里只放尾部若干行。

    整段 traceback 塞进窗口会让"该看哪一行"消失；而 `--windowed` 下用户又打不开日志文件
    （他甚至不知道它在哪），所以两者都得给。
    """
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(日志读不到)"
    return "\n".join(text.splitlines()[-lines:])


def render_error_page(home: Path, log_file: Path, detail: str) -> str:
    """启动失败时给用户看的页面——而不是"双击没反应"。

    首次启动必然走到这一步：新装的机器上没有 key，`Runtime.create()` 按设计
    直接 `ConfigError`（不静默用默认网关）。此时**不能**让进程默默退出：
    用户看到的必须是一句人话 + 该往哪个文件写什么。
    """
    env_file = home / ".env"
    example = (
        "UA_LLM_BASE_URL=https://api.example.com/v1\n"
        "UA_LLM_API_KEY=sk-...\n"
        "UA_LLM_MODEL=gpt-4o-mini"
    )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>启动失败</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 14px/1.65 system-ui, "Microsoft YaHei", sans-serif;
         margin: 0; padding: 40px 48px; }}
  h1 {{ font-size: 18px; font-weight: 600; margin: 0 0 8px; }}
  p {{ margin: 0 0 14px; }}
  code, pre {{ font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; }}
  pre {{ background: rgba(127,127,127,.12); padding: 14px 16px; border-radius: 8px;
        overflow-x: auto; margin: 0 0 16px; white-space: pre-wrap; }}
  .k {{ opacity: .62; }}
  ol {{ margin: 0 0 18px; padding-left: 22px; }}
  li {{ margin-bottom: 6px; }}
</style></head><body>
<h1>后端没能启动</h1>
<p>最可能的原因：还没有配置模型。桌面版不会替你猜一个网关，
   缺配置时启动即失败——连错地址比启动失败难查得多。</p>
<ol>
  <li>新建文件 <code>{env_file}</code></li>
  <li>写入下面三行（把值换成你自己的）：</li>
</ol>
<pre>{example}</pre>
<p class="k">保存后重新打开本程序。数据目录：<code>{html.escape(str(home))}</code><br>
完整日志：<code>{html.escape(str(log_file))}</code></p>
<pre>{html.escape(detail)}</pre>
</body></html>"""


async def _probe_commands(execution: object, label: str) -> None:
    """跑一组固定命令并记录结果。标签用来区分"在哪个 loop 上跑的"。"""

    async def one(command: str) -> None:
        result = await execution.run(command, timeout_s=15)  # type: ignore[attr-defined]
        _log.info(
            "selftest | [%s] %-22r exit=%s %sms out=%r err=%r",
            label,
            command,
            result.exit_code,
            result.duration_ms,
            result.stdout[:120],
            result.stderr[:200],
        )

    for command in ("echo hello", "ver", "cmd /c echo hello"):
        await one(command)


def selftest() -> int:
    """在**当前进程**里跑几条命令，把结果写进日志。

    打包后遇到"所有 shell 都返回 exit_code: 5"这种问题，日志里什么都没有，
    窗口里的按钮也没法点出更多信息。这个开关的作用是：让用户在有问题的那个进程里
    跑一次，我们把"环境长什么样"和"命令到底怎么失败"一起拿到。

    分两个阶段，因为主线程的 loop 和 uvicorn 的 loop **不是同一个**：
    真实链路上的子进程是在 `ua-server` 线程里创建的，只在主线程复现会漏掉这个差异。
    """
    import asyncio

    from universal_agent.platform.configuration.config import Settings
    from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace

    home = app_home()
    settings = Settings.load(workspace=home / "workspace")
    _log.info("selftest | frozen=%s executable=%s", getattr(sys, "frozen", False), sys.executable)
    _log.info("selftest | COMSPEC=%r", os.environ.get("COMSPEC"))
    _log.info("selftest | PATH=%s", os.environ.get("PATH", "")[:400])

    workspace = Workspace(settings.workspace)

    # 阶段 1：主线程 event loop（`asyncio.run`）
    asyncio.run(_probe_commands(LocalExecution(workspace=workspace), "main-loop"))

    # 阶段 2：与真实链路一致——uvicorn 线程里的 loop
    _probe_through_server(workspace)
    return 0


def _probe_through_server(workspace: object) -> None:
    """起一个只有 /probe 的应用，从**服务端 loop** 里跑同一组命令。

    这一步刻意走 HTTP 而不是直接 await：真实失败发生时，调用栈是从一个请求进来的，
    当前 loop 属于 uvicorn 的 serve 协程。复现时把这层省掉就等于换了个前提。
    """
    import httpx
    from fastapi import FastAPI

    from universal_agent.platform.infrastructure.execution.local import LocalExecution

    status: dict[str, object] = {}

    def build() -> FastAPI:
        api = FastAPI()

        @api.get("/probe")
        async def probe() -> dict[str, object]:
            import threading

            execution = LocalExecution(workspace=workspace)  # type: ignore[arg-type]
            result = await execution.run("echo hello", timeout_s=15)
            return {
                "loop": type(__import__("asyncio").get_running_loop()).__name__,
                "thread": threading.current_thread().name,
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "duration_ms": result.duration_ms,
            }

        return api

    sock = bind_local()
    port = sock.getsockname()[1]
    server, thread = start_server(build(), sock)
    try:
        wait_until_ready(server, thread)
        resp = httpx.get(f"http://127.0.0.1:{port}/probe", timeout=30)
        status = resp.json()
    except BaseException as exc:
        status = {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        stop_server(server, thread)
    _log.info("selftest | [server-loop] %s", status)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="universal-agent-desktop")
    parser.add_argument("--debug", action="store_true", help="控制台日志 + devtools")
    parser.add_argument(
        "--no-window", action="store_true", help="只起后端并打印 URL（冒烟/排障用）"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 = 复用上次端口，没有就由内核分配")
    parser.add_argument(
        "--force-new",
        action="store_true",
        help="忽略已在跑的实例，强制再起一个后端（排障用）",
    )
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--home", default=None, help="覆盖 UA_HOME（数据目录）")
    parser.add_argument(
        "--shell",
        choices=("edge", "webview"),
        default="edge",
        help="edge = 用 Edge/Chrome 的 --app 窗口（默认）；webview = 内嵌 pywebview",
    )
    parser.add_argument(
        "--selftest", action="store_true", help="跑几条命令并把结果写进日志（排障用）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.home:
        os.environ["UA_HOME"] = args.home

    paths = bootstrap_env()
    log_file = configure_logging(paths["logs"], debug=args.debug, level=args.log_level.upper())
    _log.info("数据目录 %s（日志 %s）", app_home(), log_file)
    if args.selftest:
        return selftest()

    home = app_home()
    # 单实例：第二次双击不该起第二个后端。它只会抢到一个新端口，
    # 屏幕上于是多出一个"看起来一样、其实没连上"的窗口。
    if not args.force_new:
        existing = running_instance(home, args.host)
        if existing:
            _log.info("已有实例在跑 %s，复用而不新起后端", existing)
            if args.no_window:
                print(existing, flush=True)
                return 0
            if args.shell == "webview":
                run_window(existing, debug=args.debug)
            else:
                run_edge_app(existing, home=home)
            return 0

    from universal_agent.interfaces.api.app import create_app
    from universal_agent.platform.configuration.config import Settings, load_dotenv

    # 机器级 .env 放 app_home()，因为 LLM key 属于这台机器而不是某个工作区。
    # 两者同时存在时机器级优先——`Settings.load()` 先读 workspace/.env，再被这里盖掉。
    home_env = load_dotenv(app_home() / ".env")
    settings = Settings.load(workspace=paths["workspace"], env={**home_env, **os.environ})
    # 前端改配置要写回这一份，否则会被 workspace/.env 盖掉或写进一个没人读的文件。
    settings = settings.model_copy(update={"env_file": app_home() / ".env"})
    # 把实际生效的路径一次打全：以后"为什么技能没生效"看一行日志就能答。
    for name in (
        "workspace",
        "data_dir",
        "skills_dir",
        "memory_file",
        "mcp_servers_file",
        "ui_dir",
    ):
        _log.info("%-16s = %s", name, getattr(settings, name, None))
    if settings.ui_dir is None:
        _log.warning("找不到前端 dist，只提供 API（窗口会是空白页）")

    hint = args.port or preferred_port(home, args.host)
    try:
        sock = bind_local(args.host, hint)
    except OSError as exc:
        # 上次那个端口刚被别人抢走：退回内核分配，不能为了"稳定"启动失败。
        _log.warning("端口 %s 不可用（%s），改由内核分配", hint, exc)
        sock = bind_local(args.host, 0)
    port = sock.getsockname()[1]
    url = f"http://{args.host}:{port}"
    remember_port(home, port)
    server, thread = start_server(create_app(settings), sock)

    try:
        wait_until_ready(server, thread)
    except BaseException as exc:
        stop_server(server, thread)
        forget_port(home, port)
        _log.error("后端启动失败：%s", exc)
        if args.no_window:
            raise
        # 开窗是这里**唯一**能把话说清楚的地方：打包后没有控制台，
        # 进程静默退出的表现就是"双击图标，什么也没发生"。
        page = render_error_page(app_home(), log_file, _log_tail(log_file))
        if args.shell == "webview":
            run_window(html=page, debug=args.debug)
        else:
            page_file = paths["logs"] / "startup-error.html"
            page_file.write_text(page, encoding="utf-8")
            run_edge_app(page_file.as_uri(), home=app_home())
        return 1

    _log.info("后端就绪 %s", url)
    if args.no_window:
        print(url, flush=True)
        try:
            while thread.is_alive():
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            stop_server(server, thread)
            forget_port(home, port)
        return 0

    try:
        if args.shell == "webview":
            run_window(url, debug=args.debug)
        elif run_edge_app(url, home=home):
            # 窗口归别的浏览器实例管了，我们收不到"关窗"事件。
            # 宁可留一个后端让下次双击复用（单实例），也不要留一个死窗口。
            _log.info("窗口由已有实例承接，后端继续在 %s 服务", url)
            while thread.is_alive():
                time.sleep(0.2)
    finally:
        stop_server(server, thread)
        forget_port(home, port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
