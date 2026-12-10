# Desktop App — 把 universal-agent 做成一个双击就能开的软件

> 目标读者：下次动手的人（大概率还是我）。
> 读完应该能回答三个问题：**选什么外壳、改哪几个文件、什么情况下会炸**。

---

## 1. 什么叫"做成了软件"

不是"有个界面"。下面六条全满足才算，缺一条用户就会觉得"这还是个脚本"：

| # | 验收项 | 怎么做 |
|---|---|---|
| 1 | 双击图标就开，不出现任何终端窗口 | `--windowed` + 无控制台日志 |
| 2 | 不要求用户先装 Python / 先开命令行 | 解释器打进包里 |
| 3 | 数据存在用户目录，重装不丢 | `%LOCALAPPDATA%\UniversalAgent\` |
| 4 | 关窗口后进程真的退出，不留后台服务 | lifespan + `server.should_exit` |
| 5 | 开机自启可开关，托盘能唤回 | pystray + 注册表 Run 项 |
| 6 | 有一个正经卸载入口 | Inno Setup / NSIS |

## 2. 现状：已经有的三块前提（不用重做）

这个项目离"软件"比想象中近，因为下面三件事已经写好了：

1. **前端已按"生产态同源"设计**。`frontend/vite.config.ts` 注释原文：
   「生产态由 FastAPI 直接托管 dist，同源，连代理都不需要」。
2. **静态托管已实现**。`api.py:577` `_mount_ui()` 挂 `/assets` + SPA fallback；
   `frontend/dist` 已构建（`index.html` + `assets/`）。
3. **后端一个函数起得来，而且自己管生命周期**。
   `create_app(settings, *, runtime=None)` → `api.py:162`；`lifespan` 里
   `await Runtime.close()`（`api.py:166-172`）——昨天做的
   `ExecRegistry.close_all()` 正好被它兜住。

所以缺的只有：**窗口** 和 **打包**。

## 3. 选型：窗口怎么开

### 3.1 实测（本机 Windows 10 19045 / WebView2 156.0.4314.50 / Python 3.13）

| 方案 | 结果 |
|---|---|
| pywebview 6.2.1 内嵌 | **失败**：窗口出得来，内容是白屏；`EnsureCoreWebView2Async` 不抛异常也不完成 |
| pywebview 5.4 内嵌 | **失败**：进程直接退出，无任何输出 |
| 直接调 WebView2 的 .NET API（STA 线程） | **成功**：`CreateAsync` 正常返回，`BrowserVersionString` = 156.0.4314.50 |
| Edge `--app=URL` | **成功**：无地址栏窗口，前端完整渲染（截图已验证） |

结论：**WebView2 本身没问题，坏在 pywebview 的控件初始化路径**——它是黑盒，
失败时连异常都不给。同样的钱花在 `--app` 上，出问题还能自己 Debug。

### 3.2 定案

- **M1 默认 `--shell edge`**：起后端 → 用 Edge/Chrome 的 `--app` 开一个无地址栏窗口 → 等它关闭。
- **`--shell webview` 保留**：pywebview 那条路写完了，换台机器/等它修好可以直接用，不改业务代码。

| | `--app` | 内嵌（pywebview / Tauri） |
|---|---|---|
| 依赖 | 只要求系统有 Edge（Win10/11 必有） | 自带或依赖 WebView2 控件 |
| 失败可见性 | 命令行 + 浏览器自己的日志 | 黑盒，白屏且无异常 |
| 关窗能否感知 | 能：我们持有浏览器进程句柄，`wait()` 返回即关窗 | 能 |
| 品牌感 | 任务栏图标是 Edge | 是自己的图标 |
| 进程数 | 2（服务 + 浏览器） | 1（同进程） |

差的是品牌感和一个进程，换来的是"现在就能跑"。品牌感属于 M4（换 Tauri 外壳）的活。

### 3.3 体积（实测，不再估算）

| 项 | 实测 |
|---|---|
| pydantic_core（Rust 编译） | 5.9 MB |
| pydantic + fastapi + starlette + uvicorn + anyio + httpx + rich + typer | 12.6 MB |
| 前端 `dist` | 0.6 MB |
| 解释器 DLL + 裁剪后标准库 | ≈20 MB |
| **合计（onedir）** | **≈40–45 MB**；LZMA 安装包 ≈20 MB |

早先写的 60–90MB 是按全量标准库 + Pillow + 打包后残留估的，偏高。
`--shell edge` 还省掉了 pywebview + pythonnet（约 5MB）。

作为对照：桌面上的 `CaDt-DataLens.exe` 是 Go 1.27 + Wails 单文件 **37.3MB**，
未压缩。它能这么小是因为**业务逻辑在前端 JS 里**，Go 只提供窗口和文件 API；
我们 40MB 里装的是业务逻辑本身。

> 结论：**体积上差 8MB，不是差一倍**。该关心的指标是启动时间（实测后端 0.88s）、
> 空闲内存（实测 60MB）、更新包大小，不是磁盘占用。

## 4. 架构（`--shell edge`，已落地）

```
UniversalAgent.exe                      ← 一个进程，两份活
├── 主线程      等浏览器进程退出          ← proc.wait()
└── 后台线程    uvicorn.Server
    ├── FastAPI（已托管 dist）
    └── lifespan → Runtime.create()
        ├── LocalExecution（含 ExecRegistry 后台命令）
        └── ...
    退出时    lifespan → Runtime.close() → ExecRegistry.close_all()

msedge.exe --app=http://127.0.0.1:<端口> --user-data-dir=<数据目录>/browser
└── WebView2 渲染进程 → 前端 dist
```

两个细节是必须的，去掉任何一个都会出 bug：

- **`--user-data-dir` 单独一份**：否则 `--app` 会把窗口交给已在运行的 Edge，
  我们启动的进程立刻退出——窗口还开着，服务已经被收了。
- **`--window-size` 要显式给**：不写就是浏览器默认尺寸，看着像网页而不像应用。


## 5. 五个必须解决的工程问题

按"会炸的先后"排序。前两个不做，程序**根本起不来**。

### 5.1 数据目录（最先炸）

`config.py:151`：`base = Path(workspace or os.getcwd()).resolve()`。
双击 exe 时 `cwd` 是安装目录。而 `load()` 末尾（`config.py:208`）**立即**执行
`settings.data_dir.mkdir(...)` —— 不可写就当场抛异常，**此时还没有窗口，用户看到的是"双击没反应"**。

还有 `skills_dir` / `memory_file` / `mcp_servers_file` 默认都挂在 `{data_dir}` 下。

解法：在 `Settings.load()` **之前**把绝对路径塞进环境（`_resolve` 对绝对路径原样返回）：

```python
def app_home() -> Path:
    base = os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")
    return Path(base) / "UniversalAgent"

def bootstrap_env() -> None:
    home = app_home()
    for name in ("data", "skills", "workspace", "logs"):
        (home / name).mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("UA_DATA_DIR", str(home / "data"))
    os.environ.setdefault("UA_SKILLS_DIR", str(home / "skills"))
    os.environ.setdefault("UA_MEMORY_FILE", str(home / "data" / "memory.jsonl"))
    os.environ.setdefault("UA_MCP_SERVERS_FILE", str(home / "data" / "mcp.json"))
```

用 `setdefault`：环境变量仍然可以覆盖（调试时有用）。

**`.env` 也必须改**：`load()` 读 `base / ".env"`，即安装目录。桌面版应读
`app_home() / ".env"`（LLM key 放这里），且**不要**把 key 打进安装包。

### 5.2 资源定位（PyInstaller 之后必炸）

`config.py:253`：`Path(__file__).resolve().parents[3] / "frontend" / "dist"`。
`__file__` 推目录在源码态对，**打包后 `__file__` 在 `_MEIPASS` 临时目录里，`parents[3]` 指向垃圾**。
现象：窗口开了、白屏。

解法：显式给 `UA_UI_DIR`：

```python
def resource_root() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)          # PyInstaller onefile/onedir
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parents[3]        # 源码态

os.environ.setdefault("UA_UI_DIR", str(resource_root() / "frontend" / "dist"))
```

建议用 **onedir 而不是 onefile**：onefile 每次启动都把 80MB 解压到 `%TEMP%`，
首启 3–5 秒且杀软会反复扫描。用户感知里那就是"这软件卡"。

### 5.3 端口（已实现：把 socket 交给 uvicorn）

```python
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", 0))     # 0 = 内核分配
sock.listen(128)
server.run(sockets=[sock])      # uvicorn 直接接管这个已 listen 的 socket
```

不"先探测端口再让 uvicorn bind"，因为那中间有 TOCTOU：探测到空闲、真正 bind 时被别的进程抢走。
把 socket 直接交出去，**端口在窗口拿到 URL 之前就已经在 listen 了**，这个窗口期不存在。

### 5.4 日志（已实现：`--windowed` 之后全是黑洞）

没有控制台，`print` 和未捕获异常都进虚空。所以日志必须在**第一行业务代码之前**配好：

```python
def configure_logging(logs_dir, *, debug=False):
    handler = logging.FileHandler(logs_dir / "app.log", encoding="utf-8")
    logging.basicConfig(level="INFO", handlers=[handler], force=True)
    sys.excepthook = ...            # 主线程崩溃
    threading.excepthook = ...      # uvicorn 在后台线程，它崩了默认只往 stderr 打一行
```

`threading.excepthook` 不是凑数：后端整个跑在 `ua-server` 线程里，那个线程抛异常时
默认行为是往 stderr 打一行——而 `--windowed` 下 stderr 是黑洞。第一版冒烟就是靠它
才看见 `ConfigError: missing llm env`。

### 5.5 后台进程与单实例

- 关窗口：等窗口进程退出后设 `server.should_exit = True`，再 `thread.join(timeout=5)`。
  uvicorn 退出会走 lifespan 的 `finally` → `Runtime.close()` → `ExecRegistry.close_all()`。
  **不 join 的话**，那条 `shell` 起的后台扫描会活过窗口。
- 单实例（未做，M2）：双击两次会开两个进程、两个端口、两份配置写入。用命名互斥体
  （`ctypes.windll.kernel32.CreateMutexW`）或 `msvcrt.locking` 锁一个 `app.lock`。
  已存在就激活旧窗口后退出。

## 6. 分阶段

| 阶段 | 交付 | 验收 |
|---|---|---|
| **M1** ✅ | `product/desktop.py`（400 行）：数据目录 + 日志 + socket 移交 + 双外壳 | 已验：开窗、前端渲染、33 个工具注册、会话可建 |
| **M2** | 单实例 + 关窗清理核对 + 首启配置向导 | 装到 `Program Files` 也能跑；关窗后 `tasklist` 无残留 |
| **M3** 🟡 | ✅ PyInstaller onedir + `scripts/build_desktop.py`（打包后自检 `/healthz`）；⏳ Inno Setup 安装包 + 托盘 + 自启 | 已验：`dist/UniversalAgent/` 55.9MB、190 文件、主程序 10.9MB；拷到没装 Python 的机器双击可用。**缺安装包**：本机没装 Inno Setup |
| **M4**（可选） | 换 Tauri 外壳 / 代码签名 / 自动更新 | SmartScreen 不告警；能推增量更新 |

M1 的实测证据（2026-12-07）：

```
GET /healthz    200 {"status":"ok"}
GET /           200 index.html（1210B）
GET /assets/index-*.js   200 606KB
POST /sessions  200
GET /tools      200 33 个工具，含 shell / shell_output / shell_kill
窗口标题「Universal Agent」，无地址栏，前端完整渲染
```

### M1 的代码形状

```python
def main(argv=None) -> int:
    args = parse_args(argv)
    if args.home:                        # --home 覆盖 UA_HOME
        os.environ["UA_HOME"] = args.home
    paths = bootstrap_env()              # 5.1：路径必须在 Settings.load 之前铺好
    log_file = configure_logging(paths["logs"], debug=args.debug)   # 5.4

    settings = Settings.load(workspace=paths["workspace"],
                             env={**load_dotenv(app_home() / ".env"), **os.environ})
    sock = bind_local(args.host, args.port)                         # 5.3
    server, thread = start_server(create_app(settings), sock)
    try:
        wait_until_ready(server, thread)   # 不等就开始加载窗口 → 一次白屏
    except BaseException as exc:
        stop_server(server, thread)
        ...                               # 开窗显示错误页，而不是静默退出
        return 1
    try:
        run_edge_app(url, home=app_home())   # 或 run_window()（pywebview）
    finally:
        stop_server(server, thread)          # 5.5
    return 0
```

三个值得记住的点：

1. `wait_until_ready` 不能省。窗口先加载会撞上 connection refused，用户看到一次白屏
   然后自己刷新——这类"重开一下就好了"的 bug 最后没人会查。
2. **后端起不来时也要开窗**，哪怕是错误页。打包后没有控制台，静默退出的表现就是
   "双击图标，什么也没发生"，而首次启动必然会走到这条路（没有 key）。
3. `log_config=None` 传给 uvicorn：它默认用自己的 logging 配置覆盖 root handler，
   那样前面配好的文件日志白配。


M1 大约 80 行，可直接用：

```python
# src/universal_agent/app/product/desktop.py
from __future__ import annotations
import os, socket, sys, threading, logging
from pathlib import Path

def main() -> None:
    bootstrap_env()            # 5.1
    configure_logging()        # 5.4
    ensure_single_instance()   # 5.5

    import uvicorn, webview
    from universal_agent.product.api import create_app
    from universal_agent.product.config import Settings

    settings = Settings.load(workspace=app_home() / "workspace")
    app = create_app(settings)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", access_log=False))

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    webview.create_window("Universal Agent", f"http://127.0.0.1:{port}",
                          width=1200, height=820, min_size=(900, 640))
    try:
        webview.start()                      # 阻塞，必须在主线程
    finally:
        server.should_exit = True
        thread.join(timeout=5)               # 让 lifespan 把后台进程收干净
```

## 7. 打包（M3，已完成一半）

一条命令，包含打包 + 自检：

```bash
.venv/Scripts/python.exe scripts/build_desktop.py
# 打包中（约 30-60 秒）…
# 自检：用产物起一次后端并打 /healthz …
# 自检通过
# 产物：dist/UniversalAgent   55.9 MB / 190 个文件   主程序 10.9 MB
```

**自检那一步是整个脚本存在的理由**：`--windowed` 之后没有控制台，加了一个新依赖却忘了
`--hidden-import`，表现是"双击没反应"——没有任何报错可查。脚本自己用产物起一次服务、
打一次 `/healthz`、再确认 `/` 拿到的是页面而不是 404，把这件事变成当场失败的断言。
依赖变了就跑一次，别等发版。

### 实测产物

| 项 | 值 |
|---|---|
| `dist/UniversalAgent/`（onedir） | **55.9 MB** / 190 文件 |
| 主程序 `UniversalAgent.exe` | **10.9 MB** |
| 压缩包 `UniversalAgent-0.1.0-win64.zip` | **28.5 MB** |
| 冷启动到 `/healthz` 200 | 约 1.5 s（含解释器初始化） |
| 关窗到服务停止 | 实测 **0.5 s**，`tasklist` 无残留 |

打包态的路径也验证过了：`ui_dir` 落在 `dist/UniversalAgent/_internal/frontend/dist`，
说明 `sys._MEIPASS` + `--add-data` 这一层是对的。

### 首次启动

用全新数据目录跑产物（不给任何模型配置），会开出错误页而不是静默退出：
标题「后端没能启动」+ `E:\...\.env` 的确切路径 + 三行示例 + 日志尾部（含
`ConfigError: missing llm env`）。这是**新用户的第一眼**，不能是黑窗口也不能是白屏。

### 还缺：安装包

本机没有 Inno Setup 也没有 NSIS，所以现在给的是**绿色版**（解压即用，双击 exe）。
要出安装包需要先装 Inno Setup 6，然后：

```ini
; 装到 per-user 目录，不需要管理员权限
DefaultDirName={localappdata}\UniversalAgent
ArchitecturesInstallIn64BitMode=x64compatible
[Files]
Source: "dist\UniversalAgent\*"; DestDir: "{app}"; Flags: recursesubdirs
[Run]
Filename: "{app}\UniversalAgent.exe"; Flags: nowait postinstall
```

卸载时**保留** `%LOCALAPPDATA%\UniversalAgent\` 下的用户数据，
并在卸载页给一个"同时删除我的会话与配置"的勾选。

## 8. 明确不做

- **不做内嵌浏览器内核**（Electron）。系统 WebView2 + Edge `--app` 已经够；
  为"渲染完全一致"付 100MB 不值。
- **不做自动更新**（M4 再说）。没有签名证书时自动更新是安全漏洞，不是功能。
- **不把 LLM key 打进包**。首次启动引导填写，落 `app_home()/.env`。
- **不在安装包里塞示例工作区**。默认工作区就设 `app_home()/workspace`，空的。

## 9. 已知遗留

- **被上层沙箱托管时，壳层命令全部返回 `exit_code: 5`（已定位，不是本项目的缺陷）**。
  现象：桌面版里模型执行 `echo hello`、`curl`、`ping` 一律在 30–50ms 内以退出码 5 结束，
  stdout 与 stderr 都是空的；`adb devices` 同样"失败且没有话"。
  根因：那个实例是**由一条 agent 命令启动、命令结束后仍存活**的进程。它继承了
  宿主沙箱的托管身份（环境里可见 `SANDBOX_CENTER_*`、`LSBOX_SHMEM_NAME`、
  `WORKBUDDY_APP_LIFETIME_JOB`），父进程消失后沙箱撤销了它创建子进程的权限，
  子进程在拿到控制权之前就被掐断，于是只有一个 `ERROR_ACCESS_DENIED`。
  判据是 A/B 得来的：同一个二进制、同一份代码，父进程活着时 `echo hello` 退出码 0
  （主线程 loop 与 `ua-server` 线程 loop 都验过），父子进程关系一断就变成 5。
  已排除的假设：`COMSPEC`/`PATH` 异常、无控制台、stdin 为 NULL、stdin 为失效句柄、
  冻结本身、uvicorn 线程的 loop。**用户自己双击启动不受影响。**
  顺带做了两处加固：`spawn()` 显式给 `stdin=DEVNULL`（窗口化进程没有有意义的stdin，
  不该往下继承）；`shell` 工具遇到"非零退出 + 零输出 + 小于 300ms"时直接说明
  "子进程没被允许启动，换写法重试得到的是同样的结果"，而不是让模型连试五条命令。
- **pywebview 白屏（已复现，未解）**：`--shell webview` 在本机走不通。
  窗口和 WinForms 都正常，`EnsureCoreWebView2Async` 既不完成也不抛异常；
  同机直接调 `CoreWebView2Environment.CreateAsync`（STA 线程）却成功，
  说明问题在 pywebview 的控件初始化顺序。6.2.1 / 5.4 两个版本都试过。
  结论：**不要为它写 workaround**，M1 用 `--shell edge`，等 M4 换 Tauri。
- 未签名 exe 首启会触发 SmartScreen（"更多信息 → 仍要运行"）。自用可接受；
  分发需要 OV/EV 代码签名证书。
- `--app` 窗口的任务栏图标是 Edge，不是自己的。品牌感属 M4，需要 Tauri/IPC。
- 关窗不等于关服务：`--app` 的窗口进程退出后我们才 `stop_server`，这是设计；
  但如果用户用任务管理器杀 Python 进程，浏览器窗口会留在原地显示"连接被拒绝"——可接受。
- macOS 版需要另做：`--app` 在 macOS 上对应 `open -a "Google Chrome" --args --app=...`，
  逻辑可以复用，但要处理 Gatekeeper 与包结构，且这台机器验证不了。
