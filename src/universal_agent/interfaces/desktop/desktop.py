"""桌面端启动器：后端常驻进程 + 轻量窗口客户端，两者生命周期解耦。

**这不是"桌面版的另一套实现"**——后端仍是 `create_app()`，前端仍是 `frontend/dist`，
真正的独立后端入口在 `interfaces/api/server.py`。本模块负责：

1. 桌面形态的路径铺底：把 workspace / data / skills / memory / mcp / ui 全部指到
   用户目录（否则 `cwd` 是安装目录，`Settings.load()` 末尾的 mkdir 当场抛异常，
   而那时窗口还没建，用户看到的是"双击没反应"）；
2. 把日志落盘（`--windowed` 下没有控制台，异常全进虚空）；
3. 默认作为**窗口客户端**：检测同一数据目录是否已有健康后端，有就复用；
   没有就拉起**独立后端进程**（`--serve-backend`，脱离本进程继续运行），等它就绪后
   再把窗口指过去；
4. **关窗只退出客户端，不停止后端**：常驻组件（提醒调度、持续任务驱动等）在独立
   后端进程里继续工作；后端通过 `--stop` / 控制端点显式停止；
5. `--no-window` / `--serve-backend` 在前台直接跑后端（冒烟/排障用，直到被显式停止）；
6. 随桌面端拉起独立托盘进程（`--tray`，默认开启，`--no-tray` / `UA_DESKTOP_TRAY=0`
   关闭）：关主窗口后继续常驻，左键打开主窗口、右键菜单可打开窗口或退出应用
   （停后端）。纯 ctypes 实现见 `tray.py`，不引入第三方依赖。

用法：

```bash
python -m universal_agent.interfaces.desktop.desktop          # 开窗（后端复用或后台拉起）
python -m universal_agent.interfaces.desktop.desktop --debug  # 带控制台日志 + devtools
python -m universal_agent.interfaces.desktop.desktop --no-window  # 前台只跑后端（冒烟用）
python -m universal_agent.interfaces.desktop.desktop --status # 查询后端是否在运行
python -m universal_agent.interfaces.desktop.desktop --stop   # 显式正常停止后端
```

等价的独立后端入口（不依赖桌面模块参数）：`python -m universal_agent.interfaces.api.server`。
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import html
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from universal_agent.config.settings import load_dotenv, update_env_file
from universal_agent.interfaces.api.server import (
    APP_NAME,
    FORCE_NEW_REMEDIATION_DESKTOP,
    PORT_FILE,
    _alive,
    add_shared_arguments,
    app_home,
    bind_local,
    bootstrap_env,
    configure_logging,
    desktop_settings,
    force_new_shared_dir_message,
    forget_port,
    port_file,
    preferred_port,
    probe_backend,
    read_control,
    read_port,
    remember_port,
    request_backend_stop,
    resource_root,
    run_backend,
    running_instance,
    spawn_backend,
    start_server,
    status_backend,
    stop_backend,
    stop_server,
    wait_backend_stopped,
    wait_for_backend,
    wait_until_ready,
    write_control,
)

# Windows 专属 ctypes 成员：非 Windows 的类型库没有这些名字，getattr 兜底为 Any。
_WinDLL: Any = getattr(ctypes, "WinDLL", None)
_WINFUNCTYPE: Any = getattr(ctypes, "WINFUNCTYPE", None)
_get_last_error: Any = getattr(ctypes, "get_last_error", None)
_set_last_error: Any = getattr(ctypes, "set_last_error", None)

# Win32 进程创建标志（与 subprocess 同名常量等值；非 Windows 解释器没有这些属性，
# 而测试会用 monkeypatch 把 platform 改成 win32 后断言这些标志位）。
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000

WINDOW_TITLE = "Universal Agent"
_CLIENT_MUTEX_PREFIX = "Local\\UniversalAgent-Desktop-Client-"
_CLIENT_LOCK_HANDLE: Any = None
_CLIENT_LOCK_HOME: Path | None = None

_log = logging.getLogger("universal_agent.desktop")

# msedge 在这个时间内退出，就认为它只是把 URL 转交给了已在跑的实例，而不是窗口被关了。
# 真实的窗口最短也要几百毫秒才起来，2.5 秒足够区分"转交（几十毫秒）"和"窗口真的崩了"。
HANDOFF_GRACE_S = 2.5

__all__ = [
    "APP_NAME",
    "HANDOFF_GRACE_S",
    "PORT_FILE",
    "WINDOW_TITLE",
    "_alive",
    "_probe_through_server",
    "acquire_client_lock",
    "app_home",
    "bind_local",
    "bootstrap_env",
    "build_parser",
    "companion_enabled",
    "configure_logging",
    "desktop_settings",
    "find_browser",
    "find_windows_by_title",
    "focus_existing_window",
    "forget_port",
    "main",
    "pair_admin_url",
    "port_file",
    "preferred_port",
    "probe_backend",
    "read_control",
    "read_port",
    "remember_port",
    "render_error_page",
    "request_backend_stop",
    "resource_root",
    "run_backend",
    "run_edge_app",
    "run_first_run_setup",
    "run_window",
    "running_instance",
    "selftest",
    "spawn_backend",
    "spawn_tray",
    "start_server",
    "status_backend",
    "stop_backend",
    "stop_server",
    "tray_enabled",
    "wait_backend_stopped",
    "wait_for_backend",
    "wait_until_ready",
    "write_control",
]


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


def companion_enabled(no_companion: bool = False) -> bool:
    """桌面启动默认直接进角色模式（人物舞台 + 输入台）。

    `--no-companion` 或环境变量 `UA_DESKTOP_COMPANION=0/false/no/off` 关闭，
    回到普通对话界面。命令行开关优先于环境变量。
    """
    if no_companion:
        return False
    raw = os.environ.get("UA_DESKTOP_COMPANION", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def pair_admin_url(
    url: str, data_dir: Path, host: str = "127.0.0.1", *, companion: bool = True
) -> str:
    """桌面可信初始化：把管理会话交给即将打开的浏览器。

    读 `backend.json` 里的控制凭据，用 header 调 `/api/admin/session?pair=1` 换
    **一次性配对码**，再让浏览器访问 `/api/admin/session?code=...` 领取 HttpOnly
    cookie 并 302 回首页。长期 token 只出现在请求 header，不进 URL、日志、前端
    源码或可读配置响应；配对码短时单次，泄露也无法复用。

    `companion=True`（默认）时在配对码 URL 上带 `companion=1`，后端 302 回首页
    时保留该参数，前端据此直接进入角色模式——双击桌面图标看到的就是人物舞台。
    `--no-companion` / `UA_DESKTOP_COMPANION=0` 关闭。

    读不到凭据或换票失败时返回原 URL 并给出明确提示，不打印 token/配对码。
    """
    info = read_control(data_dir)
    base = url.rstrip("/")
    if info is None:
        _log.warning(
            "读不到 backend.json 控制凭据：浏览器将没有管理会话。"
            "本机配对路径：确认后端数据目录里的 backend.json 含 token，"
            "再用 header X-UA-Control-Token 调 %s/api/admin/session?pair=1 获取一次性配对码。",
            base,
        )
        return base
    request = urllib.request.Request(
        f"{base}/api/admin/session?pair=1",
        method="GET",
        headers={"X-UA-Control-Token": info["token"]},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        code = payload.get("code")
        if not isinstance(code, str) or not code:
            raise ValueError("empty pair code")
    except Exception as exc:  # 网络/HTTP/JSON 任一失败都退回非管理会话
        _log.warning("管理会话换票失败（%s），浏览器将以普通会话启动", type(exc).__name__)
        return base
    pair_url = f"{base}/api/admin/session?code={urllib.parse.quote(code)}"
    if companion:
        pair_url += "&companion=1"
    return pair_url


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
        *caption_theme_args(home),
    ]
    _log.info("窗口进程 %s", browser)
    proc = subprocess.Popen(
        args,
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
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


def acquire_client_lock(home: Path) -> bool | None:
    """窗口客户端单实例锁：True=本次获得，False=已有客户端，None=非 Windows 跳过。

    第一个客户端在 `run_edge_app` 等待窗口关闭期间一直持有命名互斥体，
    因此重复双击能被识别，不会生成第二个配对码、拉起第二个窗口。
    句柄保存在模块全局，进程退出时由系统释放；不同数据目录用不同的锁名。
    """
    global _CLIENT_LOCK_HANDLE, _CLIENT_LOCK_HOME
    resolved = home.resolve()
    # 单实例守卫针对跨进程重复启动；同进程内再次调用属于重入，不自我拒绝。
    if _CLIENT_LOCK_HANDLE is not None and _CLIENT_LOCK_HOME == resolved:
        return True
    if os.name != "nt":
        return None
    from ctypes import wintypes

    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    name = f"{_CLIENT_MUTEX_PREFIX}{digest}"
    kernel32 = _WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if _get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _CLIENT_LOCK_HANDLE = handle
    _CLIENT_LOCK_HOME = resolved
    return True


def find_windows_by_title(title: str) -> list[int]:
    """返回所有可见且标题等于 `title` 的顶层窗口句柄（按 Z 序，最前的在最前）。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    user32 = _WinDLL("user32", use_last_error=True)
    enum_proc = _WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

    found: list[int] = []

    def _visit(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == title:
                    found.append(hwnd)
        return True

    user32.EnumWindows(enum_proc(_visit), 0)
    return found


def focus_existing_window() -> bool:
    """把已运行的 Universal Agent 窗口恢复到前台；找不到返回 False。"""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    found = find_windows_by_title(WINDOW_TITLE)
    if not found:
        return False
    user32 = _WinDLL("user32", use_last_error=True)
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.ShowWindow(found[0], 9)  # SW_RESTORE
    user32.SetForegroundWindow(found[0])
    return True


CAPTION_THEME_DIR = Path(__file__).with_name("assets") / "caption-theme"


def caption_theme_args(home: Path) -> list[str]:
    """给 Edge `--app` 窗口套用智能体松绿标题栏（只作用于本应用 profile）。

    Win10 上 `--app` 窗口跟随系统强调色，网页 CSS 与 DWM 单窗口 API 都改不到；
    Chromium 主题扩展只影响本次启动的窗口，不动用户日常 Edge 与系统颜色。
    主题先复制到用户数据目录再加载，避免 Edge 写入 `Cached Theme.pak` 污染源码树。
    """
    source = CAPTION_THEME_DIR / "manifest.json"
    if not source.is_file():
        return []
    target = home / "caption-theme"
    target.mkdir(parents=True, exist_ok=True)
    manifest = target / "manifest.json"
    if not manifest.is_file() or manifest.read_bytes() != source.read_bytes():
        shutil.copyfile(source, manifest)
    return [
        f"--load-extension={target}",
        f"--disable-extensions-except={target}",
    ]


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


_MODEL_CONFIG_KEYS = ("UA_LLM_BASE_URL", "UA_LLM_MODEL", "UA_LLM_API_KEY")


def _missing_model_keys(home: Path) -> list[str]:
    """返回缺失的模型配置项，与 `LlmRegistry.from_env()` 的三项口径一致。

    配置可能来自 `.env`、进程环境变量，也可能是设置面板写进受限存储的密钥
    （`UA_LLM_API_KEY` 兼容 `OPENAI_API_KEY` 别名）。三项齐全就返回空列表，
    此时启动失败不该再误报"还没有配置模型"。
    """
    env_file = home / ".env"
    from_file = load_dotenv(env_file) if env_file.is_file() else {}

    def has(key: str) -> bool:
        return bool(os.environ.get(key) or from_file.get(key))

    stored_key = False
    store_file = home / "data" / "env_vars.json"
    if store_file.is_file():
        try:
            variables = json.loads(store_file.read_text(encoding="utf-8")).get("variables")
        except (OSError, ValueError):
            variables = None
        if isinstance(variables, dict):
            stored_key = any(
                isinstance(variables.get(key), dict) and bool(variables[key].get("value"))
                for key in ("UA_LLM_API_KEY", "OPENAI_API_KEY")
            )
    present = {
        "UA_LLM_BASE_URL": has("UA_LLM_BASE_URL"),
        "UA_LLM_MODEL": has("UA_LLM_MODEL"),
        "UA_LLM_API_KEY": has("UA_LLM_API_KEY") or has("OPENAI_API_KEY") or stored_key,
    }
    return [key for key in _MODEL_CONFIG_KEYS if not present[key]]


def render_error_page(
    home: Path, log_file: Path, detail: str, spawn_log: Path | None = None
) -> str:
    """启动失败时给用户看的页面——而不是"双击没反应"。

    只有真的缺模型配置时才给配置指引；已配置齐全却启动失败时如实展示
    后端输出与日志位置，避免把端口/依赖/运行时错误误报成"没配模型"。
    """
    env_file = home / ".env"
    missing = _missing_model_keys(home)
    if missing:
        intro = (
            f"<p>最可能的原因：还缺少模型配置（<code>{', '.join(missing)}</code>）。"
            "桌面版不会替你猜一个网关，缺配置时启动即失败——连错地址比启动失败难查得多。</p>"
            "<ol>"
            f"  <li>新建或编辑文件 <code>{html.escape(str(env_file))}</code></li>"
            "  <li>补齐下面三行（把值换成你自己的）：</li>"
            "</ol>"
            "<pre>UA_LLM_BASE_URL=https://api.example.com/v1\n"
            "UA_LLM_API_KEY=sk-...\n"
            "UA_LLM_MODEL=gpt-4o-mini</pre>"
        )
    else:
        intro = (
            "<p>后端进程启动时出错。检测到模型三项配置已齐全，"
            "因此这不是「缺少模型配置」导致的；请按下方后端输出与日志定位具体原因"
            "（例如网关地址不可达、端口/控制文件异常或依赖缺失）。</p>"
        )

    extra = ""
    if spawn_log is not None:
        extra = f"；后端输出：<code>{html.escape(str(spawn_log))}</code>"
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
{intro}
<p class="k">数据目录：<code>{html.escape(str(home))}</code><br>
完整日志：<code>{html.escape(str(log_file))}</code>{extra}</p>
<pre>{html.escape(detail)}</pre>
</body></html>"""


_FIRST_RUN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>首次使用配置</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 14px/1.6 system-ui, "Microsoft YaHei", sans-serif;
         margin: 0; padding: 36px 44px; max-width: 660px; }
  h1 { font-size: 20px; font-weight: 600; margin: 0 0 6px; }
  .sub { opacity: .7; margin: 0 0 24px; }
  label { display: block; font-weight: 600; margin: 16px 0 6px; }
  input { width: 100%; box-sizing: border-box; padding: 9px 12px; font: inherit;
          border-radius: 6px; border: 1px solid rgba(127,127,127,.4);
          background: rgba(127,127,127,.08); color: inherit; }
  input:focus { outline: 2px solid #4c8bf5; outline-offset: 1px; }
  .hint { font-size: 12px; opacity: .62; margin: 5px 0 0; }
  button { margin-top: 26px; padding: 10px 22px; font: inherit; font-weight: 600;
           border: 0; border-radius: 6px; color: #fff; background: #2f6feb; cursor: pointer; }
  button:disabled { opacity: .6; cursor: default; }
  #msg { margin-top: 14px; min-height: 20px; color: #d9534f; }
  code { font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; }
  .foot { margin-top: 22px; padding-top: 14px; border-top: 1px solid rgba(127,127,127,.2);
          font-size: 12px; opacity: .62; }
</style></head><body>
<h1>欢迎使用 Universal Agent</h1>
<p class="sub">第一次使用需要连接你的模型服务。填写后会自动启动，以后双击图标直接进主界面。</p>
<form id="f">
  <label for="base_url">模型网关地址（OpenAI 兼容）</label>
  <input id="base_url" name="base_url" type="url" required
         placeholder="https://api.example.com/v1" value="__BASE_URL__">
  <label for="api_key">API 密钥</label>
  <input id="api_key" name="api_key" type="password" required autocomplete="off"
         placeholder="sk-...">
  <label for="model">模型名称</label>
  <input id="model" name="model" type="text" required
         placeholder="gpt-4o-mini" value="__MODEL__">
  <button id="go" type="submit">保存并启动</button>
  <div id="msg"></div>
</form>
<p class="foot">配置只保存在本机 <code>__HOME__</code>，不会上传到第三方；
密钥仅用于向上面填写的模型网关发请求。关闭本窗口可稍后再配置。</p>
<script>
const token = "__TOKEN__";
document.getElementById("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = document.getElementById("msg");
  const go = document.getElementById("go");
  msg.textContent = "";
  go.disabled = true;
  try {
    const r = await fetch("/save?t=" + encodeURIComponent(token), {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        base_url: document.getElementById("base_url").value.trim(),
        api_key: document.getElementById("api_key").value.trim(),
        model: document.getElementById("model").value.trim()
      })
    });
    const data = await r.json();
    if (!r.ok || !data.ok) { msg.textContent = data.error || "保存失败，请检查输入"; go.disabled = false; return; }
    msg.style.color = "#2e9e5b";
    msg.textContent = "配置已保存，正在启动…";
    setTimeout(() => window.close(), 600);
  } catch (err) {
    msg.textContent = "保存失败：" + err;
    go.disabled = false;
  }
});
</script>
</body></html>"""


class _SetupState:
    """首次配置页的进程内状态（仅本机 127.0.0.1 可访问，带一次性 token）。"""

    def __init__(self, home: Path, token: str) -> None:
        self.home = home
        self.token = token
        self.saved = False


class _SetupHandler(BaseHTTPRequestHandler):
    state: _SetupState

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        parsed = urllib.parse.urlparse(self.path)
        return urllib.parse.parse_qs(parsed.query).get("t") == [self.state.token]

    def do_GET(self) -> None:
        if not self._authorized() or urllib.parse.urlparse(self.path).path != "/":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        existing = load_dotenv(self.state.home / ".env")
        body = (
            _FIRST_RUN_HTML.replace("__TOKEN__", self.state.token)
            .replace("__HOME__", html.escape(str(self.state.home)))
            .replace("__BASE_URL__", html.escape(existing.get("UA_LLM_BASE_URL", ""), quote=True))
            .replace("__MODEL__", html.escape(existing.get("UA_LLM_MODEL", ""), quote=True))
            .encode("utf-8")
        )
        self._send(200, body, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        if not self._authorized() or urllib.parse.urlparse(self.path).path != "/save":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("请求体过大")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            values = {k: str(payload.get(k, "")).strip() for k in ("base_url", "api_key", "model")}
            for key, value in values.items():
                if not value or len(value) > 4096 or any(c in value for c in "\r\n"):
                    raise ValueError(f"{key} 不能为空且不能包含换行")
            if not values["base_url"].startswith(("http://", "https://")):
                raise ValueError("模型网关地址需以 http:// 或 https:// 开头")
            update_env_file(
                self.state.home / ".env",
                {
                    "UA_LLM_BASE_URL": values["base_url"],
                    "UA_LLM_API_KEY": values["api_key"],
                    "UA_LLM_MODEL": values["model"],
                },
            )
            if os.name == "posix":
                (self.state.home / ".env").chmod(0o600)
            self.state.saved = True
            _log.info("首次使用配置已写入 %s（模型 %s）", self.state.home / ".env", values["model"])
            body = b'{"ok": true}'
            self._send(200, body, "application/json; charset=utf-8")
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
            self._send(400, body, "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args: object) -> None:
        return  # 本机配置页不需要 HTTP 访问日志


def run_first_run_setup(home: Path, *, shell: str = "edge", debug: bool = False) -> bool:
    """缺模型配置时展示首次使用引导页；返回 True 表示用户已保存配置，可重试启动。"""
    token = secrets.token_urlsafe(16)
    state = _SetupState(home, token)
    handler = type("_BoundSetupHandler", (_SetupHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/?t={token}"
    try:
        if shell == "webview":
            run_window(url, debug=debug)
        else:
            run_edge_app(url, home=home)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    return state.saved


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

    from universal_agent.config.settings import Settings
    from universal_agent.tool.execution.local import (
        LocalExecution,
        Workspace,
    )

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

    from universal_agent.tool.execution.local import LocalExecution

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


def pet_enabled(no_pet: bool = False) -> bool:
    """默认不随桌面端拉起桌宠；设 `UA_DESKTOP_PET=1` 才随桌面端自动拉起。"""
    if no_pet:
        return False
    return os.environ.get("UA_DESKTOP_PET", "0").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
        "",
    )


def _detached_executable() -> str:
    """源码模式下优先选同目录的 `pythonw.exe`，避免误拉带控制台的 `python.exe`。

    打包后直接复用当前可执行文件；pytest 等以 python.exe 运行的场景也能防住黑框。
    """
    if getattr(sys, "frozen", False):
        return sys.executable
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return sys.executable


def spawn_pet(home: Path, host: str = "127.0.0.1") -> None:
    """拉起独立桌宠进程：主窗口关闭后它继续常驻，只有桌宠右键「退出桌宠」才结束。

    桌宠窗口用 `WS_EX_TOOLWINDOW`，不进任务栏；后端与主窗口的生命周期都与它解耦。
    用 `--pet` 复用当前可执行体，源码与 PyInstaller 打包产物行为一致。
    """
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--pet", "--home", str(home), "--host", host]
        else:
            cmd = [
                _detached_executable(),
                "-m",
                "universal_agent.interfaces.desktop.desktop",
                "--pet",
                "--home",
                str(home),
                "--host",
                host,
            ]
        log_path = home / "logs" / "pet-spawn.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
        with log_path.open("ab") as out:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                close_fds=True,
                creationflags=flags,
            )
        _log.info("桌宠已拉起 pid=%s（关主窗口不退出，右键退出桌宠才关闭）", proc.pid)
    else:
        return


def tray_enabled(no_tray: bool = False) -> bool:
    """默认随桌面端拉起系统托盘图标；`--no-tray` 或 `UA_DESKTOP_TRAY=0/false/no/off` 关闭。"""
    if no_tray:
        return False
    return os.environ.get("UA_DESKTOP_TRAY", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def spawn_tray(home: Path, host: str = "127.0.0.1") -> None:
    """拉起独立托盘进程：关主窗口后它继续常驻，左键开窗、右键可退出应用。

    与桌宠同一套路：`--tray` 复用当前可执行体；DETACHED_PROCESS + CREATE_NO_WINDOW
    不弹控制台；输出落到 `logs/tray-spawn.log` 供排障；同一数据目录单实例（托盘进程
    自己用命名互斥体保证，重复拉起会静默退出）。
    """
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--tray", "--home", str(home), "--host", host]
        else:
            cmd = [
                _detached_executable(),
                "-m",
                "universal_agent.interfaces.desktop.desktop",
                "--tray",
                "--home",
                str(home),
                "--host",
                host,
            ]
        log_path = home / "logs" / "tray-spawn.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
        with log_path.open("ab") as out:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                close_fds=True,
                creationflags=flags,
            )
        _log.info("托盘已拉起 pid=%s（关主窗口不退出；右键托盘可打开/退出）", proc.pid)
    else:
        return


def _add_window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--apply-update", metavar="SETUP_EXE", help=argparse.SUPPRESS)
    parser.add_argument("--apply-dir", help=argparse.SUPPRESS)
    parser.add_argument("--apply-pid", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-window", action="store_true", help="前台只起后端并保持运行（冒烟/排障用）"
    )
    parser.add_argument(
        "--serve-backend",
        action="store_true",
        help=argparse.SUPPRESS,  # 内部参数：桌面客户端拉起独立后端时使用
    )


def _add_desktop_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--shell",
        choices=("edge", "webview"),
        default="edge",
        help="edge = 用 Edge/Chrome 的 --app 窗口（默认）；webview = 内嵌 pywebview",
    )
    parser.add_argument(
        "--no-companion",
        action="store_true",
        help="启动时不直接进角色模式（人物舞台），保持普通对话界面（也可设 UA_DESKTOP_COMPANION=0）",
    )
    parser.add_argument(
        "--no-pet",
        action="store_true",
        help="不随桌面端拉起桌面桌宠（也可设 UA_DESKTOP_PET=0）",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="不随桌面端拉起系统托盘图标（也可设 UA_DESKTOP_TRAY=0）",
    )
    parser.add_argument("--pet", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--tray", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--selftest", action="store_true", help="跑几条命令并把结果写进日志（排障用）"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="universal-agent-desktop")
    add_shared_arguments(
        parser,
        order=(
            "--debug",
            "--status",
            "--stop",
            "--host",
            "--port",
            "--force-new",
            "--log-level",
            "--home",
        ),
        help_overrides={
            "--debug": "控制台日志 + devtools",
            "--port": "0 = 复用上次端口，没有就由内核分配",
            "--force-new": (
                "忽略失效/残留的端口与控制文件重新启动；同一数据目录已有健康后端时仍会拒绝。"
                "排障请在隔离数据目录（--home / UA_DATA_DIR）进行"
            ),
            "--home": "覆盖 UA_HOME（数据目录）",
        },
        after={"--debug": _add_window_arguments, "": _add_desktop_arguments},
    )
    return parser


def _serve_backend(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    """前台运行独立后端（`--no-window` / `--serve-backend` 共用）。"""
    settings = desktop_settings(paths)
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
    return run_backend(
        settings,
        host=args.host,
        port=args.port,
        log_level="info" if args.debug else "warning",
        force_new=args.force_new,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.apply_update:
        # 独立更新执行器：不初始化日志/数据目录/后端，直接等旧进程退出并覆盖安装
        from universal_agent.interfaces.desktop.updater import apply_update

        setup = Path(args.apply_update)
        target = Path(args.apply_dir) if args.apply_dir else setup.parent
        return apply_update(setup, target, wait_pid=args.apply_pid)
    if args.pet:
        # 桌宠独立进程入口：复用当前 exe，避免打包后找不到 pythonw。
        if args.home:
            os.environ["UA_HOME"] = args.home
        from universal_agent.interfaces.desktop.pet import app as pet_app

        return pet_app.main(["--home", args.home, "--host", args.host])
    if args.tray:
        # 托盘独立进程入口：复用当前 exe，避免打包后找不到 pythonw。
        from universal_agent.interfaces.desktop import tray

        tray_argv = ["--host", args.host]
        if args.home:
            tray_argv = ["--home", args.home, *tray_argv]
        return tray.main(tray_argv)
    if args.home:
        os.environ["UA_HOME"] = args.home

    paths = bootstrap_env()
    log_file = configure_logging(paths["logs"], debug=args.debug, level=args.log_level.upper())
    home = app_home()
    data_dir = Path(os.environ.get("UA_DATA_DIR", str(home / "data")))
    _log.info("数据目录 %s（日志 %s）", home, log_file)
    if args.selftest:
        return selftest()

    if args.status:
        return status_backend(data_dir, args.host)
    if args.stop:
        return stop_backend(data_dir, args.host)

    # 独立后端模式：前台运行，直到收到停止请求 / Ctrl+C。
    if args.no_window or args.serve_backend:
        return _serve_backend(args, paths)

    # 窗口客户端单实例：已在运行就只把旧窗口置前，不再重复开窗/拉桌宠/换配对码。
    if acquire_client_lock(home) is False:
        _log.info("已有 Universal Agent 窗口在运行，切换到已有窗口")
        focus_existing_window()
        return 0

    # 窗口客户端：优先复用已有后端；没有才拉起独立后端进程（父进程退出后仍运行）。
    # `--force-new` 不能再绕过健康后端：同一数据目录只允许一个写入后端。
    probe = probe_backend(data_dir, args.host)
    if probe.state == "running" and probe.url is not None:
        if args.force_new:
            msg = force_new_shared_dir_message(probe.url, remediation=FORCE_NEW_REMEDIATION_DESKTOP)
            _log.error(msg)
            print(msg, file=sys.stderr, flush=True)
            return 1
        _log.info("已有后端在运行 %s，直接连接（不重复启动）", probe.url)
        url = probe.url
    else:
        # stale/unreachable 区分不了"后端正在启动"与"崩溃/被杀留下的残留文件"。
        # 桌面双击不能把 fail-closed 的选择抛给终端用户（表现为一闪而退，无从自救）：
        # 先短等 3s 让路——双开窗口时第二个实例会在这里等到第一个后端就绪并直接复用；
        # 仍不通才判定为死残留，自动带 --force-new 清理拉起。server 侧独立启动
        # （api/脚本场景）的 fail-closed 守卫保持不变，避免脚本误覆盖所有权记录。
        force_new = args.force_new
        if probe.state in ("stale", "unreachable") and not force_new:
            _log.info("%s；短等 3s 排除仍在启动，仍不通则按残留自动清理", probe.detail)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and probe.state != "running":
                time.sleep(0.3)
                probe = probe_backend(data_dir, args.host)
        if probe.state == "running" and probe.url is not None:
            _log.info("已有后端在运行 %s，直接连接（不重复启动）", probe.url)
            url = probe.url
        else:
            if probe.state in ("stale", "unreachable"):
                _log.info("短等后仍不可达，判定为残留文件，自动清理后重启后端")
                force_new = True
            setup_shown = False
            for _attempt in range(2):
                _log.info("拉起独立后端进程（home=%s，force_new=%s）", home, force_new)
                try:
                    proc = spawn_backend(
                        home=home,
                        host=args.host,
                        port=args.port,
                        log_level=args.log_level.upper(),
                        debug=args.debug,
                        force_new=force_new,
                    )
                    url = wait_for_backend(data_dir, args.host, proc=proc)
                    break
                except Exception as exc:
                    _log.error("后端启动失败：%s", exc)
                    # 快速连点会拉起多个客户端输掉单写者锁：失败的那一进程先退出，
                    # 胜出的后端常晚 1~2s 才就绪。短等重探，能连上就别弹错误页。
                    ready: str | None = None
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        ready = running_instance(data_dir, args.host)
                        if ready is not None:
                            break
                        time.sleep(0.15)
                    if ready is not None:
                        _log.info("后端已由另一实例就绪，直接连接 %s", ready)
                        url = ready
                        break
                    # 首次使用：缺模型配置不是"故障"，给干净的引导页而非"启动失败"。
                    missing = _missing_model_keys(home)
                    if missing and not setup_shown:
                        setup_shown = True
                        _log.info("缺少模型配置 %s，打开首次使用引导页", ", ".join(missing))
                        if run_first_run_setup(home, shell=args.shell, debug=args.debug):
                            force_new = True  # 清掉上一轮失败留下的控制文件后重试
                            continue
                        return 0  # 用户主动关闭引导页，不弹错误页
                    # 开窗是这里**唯一**能把话说清楚的地方：打包后没有控制台，
                    # 进程静默退出的表现就是"双击图标，什么也没发生"。
                    spawn_log = home / "logs" / "backend-spawn.log"
                    detail = "\n".join(
                        part
                        for part in (
                            str(exc),
                            _log_tail(spawn_log, 16),
                            _log_tail(log_file, 16),
                        )
                        if part
                    )
                    page = render_error_page(home, log_file, detail, spawn_log=spawn_log)
                    if args.shell == "webview":
                        run_window(html=page, debug=args.debug)
                    else:
                        page_file = paths["logs"] / "startup-error.html"
                        page_file.write_text(page, encoding="utf-8")
                        run_edge_app(page_file.as_uri(), home=home)
                    return 1
            else:
                return 1
            _log.info("后端就绪 %s", url)

    if pet_enabled(args.no_pet):
        try:
            spawn_pet(home, args.host)
        except Exception as exc:
            # 桌宠是常驻增强，起不来不该挡住主界面。
            _log.warning("桌宠拉起失败（不影响主界面）：%s", exc)

    if tray_enabled(args.no_tray):
        try:
            spawn_tray(home, args.host)
        except Exception as exc:
            # 托盘同样是常驻增强，失败只降级为"没有托盘图标"，不挡主界面。
            _log.warning("托盘拉起失败（不影响主界面）：%s", exc)

    # R07：先换一次性配对码再开窗；浏览器首跳领取 HttpOnly 管理 cookie。
    # 日志只记不含配对码的原始 URL，避免任何凭据进入日志文件。
    # 默认把 companion=1 一并带给前端：双击 exe 直接进角色模式（人物舞台）。
    browser_url = pair_admin_url(
        url, data_dir, args.host, companion=companion_enabled(args.no_companion)
    )
    # 窗口只是后端的一个客户端：关窗只退出本进程，后端与常驻组件继续运行。
    if args.shell == "webview":
        run_window(browser_url, debug=args.debug)
    elif run_edge_app(browser_url, home=home):
        _log.info("窗口由已有实例承接，后端继续在 %s 服务", url)
    _log.info("窗口客户端退出，后端保持运行 %s", url)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
