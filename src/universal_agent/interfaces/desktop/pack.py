"""把桌面端打成双击即可打开的 Windows 程序（PyInstaller onedir + 便携 zip）。

用法：
    .venv/Scripts/python.exe -m universal_agent.interfaces.desktop.pack
    .venv/Scripts/python.exe -m universal_agent.interfaces.desktop.pack --skip-frontend --no-verify

产物（`dist/` 已被 `.gitignore` 忽略）：
    dist/UniversalAgent/UniversalAgent.exe    onedir 桌面程序（双击开窗，带应用图标）
    dist/UniversalAgent-<version>-win64.zip   整个目录的便携压缩包

为什么是 onedir 而不是 onefile：PyInstaller 的 onefile 每次启动都要把整个解释器
与依赖解压到临时目录；桌面客户端还会用同一个 exe 拉起 `--serve-backend` 子进程
（见 `server.spawn_backend`），子进程又要再解压一遍。onedir 双击即用，子进程直接
复用同目录的 `_internal`；要单文件分发时打 zip 就行。

为什么打包后必须自检：`--windowed`（没有控制台）之后，漏一个 hidden-import 的
表现就是"双击没反应"，没有任何报错可查。`verify()` 用产物真正起一次后端、打
`/healthz` 与首页，把"打包坏了"变成当场失败的断言。依赖变了请重跑本脚本。

图标来源：`assets/app.ico` 由 `frontend/public/favicon.svg` 渲染（256px 透明 PNG
再转多尺寸 ICO），和网页标签页同一枚标识。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

APP_NAME = "UniversalAgent"
ROOT = Path(__file__).resolve().parents[4]
SRC = ROOT / "src"
FRONTEND = ROOT / "frontend"
FRONTEND_DIST = FRONTEND / "dist"
ENTRY = Path(__file__).with_name("_entry.py")
ICON = Path(__file__).with_name("assets") / "app.ico"
# 源码里唯一的非 Python 运行时资源：`services/sensitive.py` 按 `__file__` 同目录读它。
SENSITIVE_JSON = (
    SRC / "universal_agent" / "world" / "mobile" / "services" / "sensitive_features.json"
)
PET_ASSETS = Path(__file__).with_name("assets")
PET_SPRITE = PET_ASSETS / "whale-girl.png"
# Live2D 离屏渲染助手（C++/Cubism SDK 编译产物）：exe + 着色器。模型资产在
# `assets/live2d/`，随 `PET_ASSETS` 整目录打包；没有它桌宠会自动退回静态立绘。
PET_BIN = Path(__file__).with_name("pet") / "bin"
DIST = ROOT / "dist" / APP_NAME
BUILD = ROOT / "build"
EXE = DIST / f"{APP_NAME}.exe"

# uvicorn 按字符串动态载入协议/循环实现，静态分析看不见；漏一个就是启动瞬间
# ModuleNotFoundError，而 `--windowed` 下你看不到它。
UVICORN_HIDDEN = (
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
)

# 打包自检里识别"前端真的进去了"的标记：角色模式路由参数只在最新前端 bundle 里。
FRESH_FRONTEND_MARKER = "companion"

_README = """Universal Agent 桌面版

1. 双击 UniversalAgent.exe 打开窗口（没有地址栏的独立窗口）。
2. 首次使用：窗口会显示「首次使用配置」页，填写模型网关、API 密钥与模型名
   即自动写入 %LOCALAPPDATA%\\UniversalAgent\\.env 并启动，之后无需再配置。
3. 数据目录：%LOCALAPPDATA%\\UniversalAgent（会话、记忆、技能、日志 logs\\app.log）。
4. 关闭窗口不会停止后台后端（提醒与主动任务继续跑）；
   要停止后端：UniversalAgent.exe --stop
5. 可以把 UniversalAgent.exe 发送到桌面快捷方式，或把整个文件夹拷到别的机器便携使用。
"""


def project_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def ensure_frontend(*, skip: bool) -> None:
    """确保 `frontend/dist` 存在且是最新构建（默认每次都重新 build）。"""
    if not skip:
        npm = shutil.which("npm")
        if npm is not None:
            print("构建前端（npm run build）…", flush=True)
            subprocess.run(
                [npm, "--prefix", str(FRONTEND), "run", "build"],
                cwd=ROOT,
                check=True,
            )
        elif not (FRONTEND_DIST / "index.html").is_file():
            raise SystemExit("找不到 npm，且 frontend/dist 不存在：先安装 Node 再重新运行")
    if not (FRONTEND_DIST / "index.html").is_file():
        raise SystemExit(f"前端产物缺失：{FRONTEND_DIST}（先构建前端，或不要传 --skip-frontend）")


def pyinstaller_args() -> list[str]:
    """PyInstaller 参数（独立成函数便于测试断言关键项都在）。"""
    args = [
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        APP_NAME,
        "--icon",
        str(ICON),
        "--paths",
        str(SRC),
        # 生成的 .spec 与中间产物都放进 build/（已忽略）：默认会落在仓库根目录，
        # 每次打包多出一个未跟踪的 UniversalAgent.spec。
        "--specpath",
        str(BUILD),
        "--workpath",
        str(BUILD),
        "--distpath",
        str(ROOT / "dist"),
        # 前端 dist 必须按 `frontend/dist` 这一层放：`resource_root()` 在打包态
        # 返回 `sys._MEIPASS`，再拼 `/frontend/dist`。少一层就是白屏。
        "--add-data",
        f"{FRONTEND_DIST}{os.pathsep}frontend/dist",
        "--add-data",
        f"{SENSITIVE_JSON}{os.pathsep}universal_agent/world/mobile/services",
        # 桌宠素材：静态立绘 + Live2D 模型（assets/live2d）。pet 各模块按
        # `__file__` 的上一级 assets/ 定位，整目录放进同一位置。
        "--add-data",
        f"{PET_ASSETS}{os.pathsep}universal_agent/interfaces/desktop/assets",
        # Live2D helper 可执行文件与 FrameworkShaders：live2d_ipc.py 按模块同级的 bin/ 定位
        "--add-data",
        f"{PET_BIN}{os.pathsep}universal_agent/interfaces/desktop/pet/bin",
    ]
    # Group resource sampling imports psutil lazily for older desktop installations.
    for name in (*UVICORN_HIDDEN, "psutil"):
        args.extend(["--hidden-import", name])
    args.append(str(ENTRY))
    return args


def build() -> None:
    if not ICON.is_file():
        raise SystemExit(f"缺少应用图标：{ICON}")
    if not SENSITIVE_JSON.is_file():
        raise SystemExit(f"缺少运行时资源：{SENSITIVE_JSON}")
    if not PET_SPRITE.is_file():
        raise SystemExit(f"缺少桌宠素材：{PET_SPRITE}")
    if not (PET_ASSETS / "live2d" / "c_0120" / "c_0120.model3.json").is_file():
        raise SystemExit(f"缺少 Live2D 模型资产：{PET_ASSETS / 'live2d'}")
    if not (PET_BIN / "live2d_helper.exe").is_file():
        raise SystemExit(
            f"缺少 live2d_helper.exe：{PET_BIN}（先运行 pet/live2d_helper/build.bat，桌宠会回退静态立绘）"
        )
    # 让 PyInstaller --noconfirm 原地覆盖，不再整目录 rmtree：
    # 大目录删除慢且容易撞环境保护/文件锁。只清掉文件名带哈希的前端资源，
    # 避免旧 JS/CSS 混进新 zip。
    old_assets = DIST / "_internal" / "frontend" / "dist" / "assets"
    if old_assets.is_dir():
        for item in old_assets.iterdir():
            if item.is_file():
                item.unlink()
    BUILD.mkdir(parents=True, exist_ok=True)
    print("打包中（约 30-90 秒）…", flush=True)
    proc = subprocess.run(
        [sys.executable, *pyinstaller_args()],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-30:])
        raise SystemExit(f"打包失败：\n{tail}")
    if not EXE.is_file():
        raise SystemExit(f"打包返回成功但没有产物：{EXE}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_readme() -> None:
    """便携包里放一页使用说明（.env 与数据目录这些事不写出来，换台机器就踩坑）。"""
    (DIST / "README.txt").write_text(_README, encoding="utf-8")
    # 安装目录里的版本标记：客户端据此判断是否落后于 GitHub Releases 的 latest.json
    (DIST / "version.txt").write_text(project_version(), encoding="utf-8")


def _healthy(url: str, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
    return False


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:  # pragma: no cover - 只在 Windows 上验证过
        proc.terminate()
        proc.wait(timeout=10)


_BUNDLE_JS = re.compile(r'<script[^>]+src="(/assets/[^"]+\.js)"')


def verify() -> None:
    """用产物真正起一次后端并检查 API 与页面，防止"打包成功但双击没反应"。"""
    if not EXE.is_file():
        raise SystemExit(f"产物不存在：{EXE}")
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="ua-pack-verify-") as home:
        env = {
            **os.environ,
            "UA_HOME": home,
            # 只验"能起来、页面在"，不验模型能答：给一组假配置让 Runtime.create() 过关。
            "UA_LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "UA_LLM_API_KEY": "sk-verify",
            "UA_LLM_MODEL": "verify",
            "UA_OS_NOTIFY": "0",
        }
        proc = subprocess.Popen(
            [str(EXE), "--no-window", "--port", str(port)],
            cwd=str(EXE.parent),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            if not _healthy(f"{url}/healthz", timeout_s=60):
                log = Path(home) / "logs" / "app.log"
                detail = (
                    log.read_text(encoding="utf-8", errors="replace")[-3000:]
                    if log.exists()
                    else "(无日志)"
                )
                raise SystemExit(f"打包产物起不来，看日志：\n{detail}")
            with urllib.request.urlopen(f"{url}/", timeout=10) as resp:
                html = resp.read().decode("utf-8", "replace")
            if "<div id=" not in html and "<script" not in html:
                raise SystemExit("产物能起服务，但前端 dist 没进去（访问 / 不是页面）")
            match = _BUNDLE_JS.search(html)
            if match is not None:
                with urllib.request.urlopen(f"{url}{match.group(1)}", timeout=15) as resp:
                    bundle = resp.read().decode("utf-8", "replace")
                if FRESH_FRONTEND_MARKER not in bundle:
                    raise SystemExit("产物里的前端不是最新构建（缺最新前端标记）")
        finally:
            _kill_tree(proc)


def make_zip(version: str) -> Path:
    zip_path = ROOT / "dist" / f"{APP_NAME}-{version}-win64.zip"
    files = [p for p in DIST.rglob("*") if p.is_file()]
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(files):
            zf.write(path, f"{APP_NAME}/{path.relative_to(DIST).as_posix()}")
    return zip_path


def report(zip_path: Path | None) -> None:
    files = [p for p in DIST.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    print(f"产物：{DIST}")
    print(f"      {total / 1048576:.1f} MB / {len(files)} 个文件")
    print(f"      主程序 {EXE.name} {EXE.stat().st_size / 1048576:.1f} MB")
    if zip_path is not None and zip_path.is_file():
        print(f"便携包：{zip_path}（{zip_path.stat().st_size / 1048576:.1f} MB）")
    print(f"双击运行：{EXE}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包桌面端并自检")
    parser.add_argument(
        "--skip-frontend", action="store_true", help="不重新构建前端，直接用现有 dist"
    )
    parser.add_argument("--no-verify", action="store_true", help="跳过产物自检")
    parser.add_argument("--no-zip", action="store_true", help="不生成便携 zip")
    args = parser.parse_args(argv)

    ensure_frontend(skip=args.skip_frontend)
    build()
    write_readme()
    if not args.no_verify:
        print("自检：用产物起一次后端并打 /healthz 与首页 …", flush=True)
        verify()
        print("自检通过")
    zip_path = None if args.no_zip else make_zip(project_version())
    report(zip_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
