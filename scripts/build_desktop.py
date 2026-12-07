"""一键打包 + 自检。

用法：
    .venv/Scripts/python.exe scripts/build_desktop.py            # 打包并自检
    .venv/Scripts/python.exe scripts/build_desktop.py --no-verify  # 只打包

为什么"自检"是这里面最重要的一步：`--windowed` 之后没有控制台，加了一个新依赖却忘了
`--hidden-import`，表现是**双击没反应**——没有任何报错可以查。所以打包脚本必须自己
起一次产物、打一次 `/healthz`，把"打包坏了"变成一个当场失败的断言。

依赖变了就跑一次这个脚本，别等发版时才发现。
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "UniversalAgent"
EXE = DIST / "UniversalAgent.exe"

PYINSTALLER_ARGS = [
    "--noconfirm",
    "--clean",
    "--windowed",
    "--name",
    "UniversalAgent",
    "--paths",
    "src",
    # 前端 dist 必须按 `frontend/dist` 这一层放进去：`resource_root()` 在打包态
    # 返回 `sys._MEIPASS`，再拼 `/frontend/dist`。少一层就是白屏。
    "--add-data",
    "frontend/dist;frontend/dist",
    # uvicorn 按字符串动态载入协议实现，静态分析看不见。漏一个就是启动瞬间
    # ModuleNotFoundError，而 `--windowed` 下你看不到它。
    "--hidden-import",
    "uvicorn.logging",
    "--hidden-import",
    "uvicorn.loops.auto",
    "--hidden-import",
    "uvicorn.protocols.http.auto",
    "--hidden-import",
    "uvicorn.protocols.websockets.auto",
    "--hidden-import",
    "uvicorn.lifespan.on",
    "scripts/run_desktop.py",
]


def build() -> None:
    if DIST.exists():
        shutil.rmtree(DIST)
    print("打包中（约 30-60 秒）…", flush=True)
    proc = subprocess.run(
        [sys.executable, "-m", "PyInstaller", *PYINSTALLER_ARGS],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
        raise SystemExit(f"打包失败：\n{tail}")
    if not EXE.is_file():
        raise SystemExit(f"打包返回成功但没有产物：{EXE}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def verify() -> None:
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="ua-verify-") as home:
        env = {
            **os.environ,
            "UA_HOME": home,
            # 只验"能起来"，不验模型能答：给一组假配置，让 Runtime.create() 过关。
            "UA_LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "UA_LLM_API_KEY": "sk-verify",
            "UA_LLM_MODEL": "verify",
        }
        proc = subprocess.Popen(
            [str(EXE), "--no-window", "--port", str(port)],
            cwd=DIST,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            if not _healthy(f"{url}/healthz", timeout_s=45):
                log = Path(home) / "logs" / "app.log"
                detail = (
                    log.read_text(encoding="utf-8", errors="replace")[-2000:]
                    if log.exists()
                    else "(无日志)"
                )
                raise SystemExit(f"打包产物起不来，看日志：\n{detail}")
            with urllib.request.urlopen(f"{url}/", timeout=5) as resp:
                html = resp.read().decode("utf-8", "replace")
            if "<div id=" not in html and "<script" not in html:
                raise SystemExit("产物能起服务，但前端 dist 没进去（访问 / 不是页面）")
        finally:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
            else:  # pragma: no cover - 只在 Windows 上验证过
                proc.terminate()


def report() -> None:
    files = [f for f in DIST.rglob("*") if f.is_file()]
    total = sum(f.stat().st_size for f in files)
    print(f"产物：{DIST}")
    print(f"      {total / 1048576:.1f} MB / {len(files)} 个文件")
    print(f"      主程序 {EXE.name} {EXE.stat().st_size / 1048576:.1f} MB")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包桌面端并自检")
    parser.add_argument("--no-verify", action="store_true", help="跳过产物自检")
    args = parser.parse_args(argv)

    build()
    if not args.no_verify:
        print("自检：用产物起一次后端并打 /healthz …", flush=True)
        verify()
        print("自检通过")
    report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
