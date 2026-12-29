"""原地更新已安装的 Universal Agent（不跑安装向导、不动用户数据）。

用法：
    installer\\update.bat                     # 双击即可
    .venv\\Scripts\\python.exe installer\\update.py --dir="D:\\Universal Agent"
    .venv\\Scripts\\python.exe installer\\update.py --no-build --no-launch

流程：定位安装目录 -> 停止运行中的程序与常驻后端 -> 重新打包/编译安装器 ->
Inno Setup 静默覆盖升级（/SILENT /DIR）-> 启动。

为什么用静默安装器覆盖而不是 robocopy：Inno Setup 会同步更新卸载注册表里的
版本号、保持快捷方式唯一，并处理文件占用；用户数据始终固定在
%LOCALAPPDATA%\\UniversalAgent，与安装目录解耦，覆盖不会碰到 .env 和会话。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import winreg
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER_DIR = ROOT / "installer"
DIST = ROOT / "dist"
APP_ID = "{7C4E9A62-3B18-4D5F-9A21-8E0C6F2B41D0}"
EXE_NAME = "UniversalAgent.exe"


def find_iscc() -> Path:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise SystemExit("[错误] 未找到 Inno Setup 6，请先安装：https://jrsoftware.org/isinfo.php")


def _valid_dir(path: str | Path | None) -> Path | None:
    if not path:
        return None
    candidate = Path(str(path).strip().strip('"'))
    if (candidate / EXE_NAME).is_file():
        return candidate
    return None


def find_install_dir(explicit: str | None = None) -> Path:
    """按 参数 -> 卸载注册表 -> 常见位置 的顺序定位已安装目录。"""
    found = _valid_dir(explicit)
    if found is not None:
        return found

    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        # 优先命中固定 AppId 的子键，其次按 DisplayName 匹配
        for sub in (f"{APP_ID}_is1",):
            try:
                with winreg.OpenKey(hive, f"{uninstall}\\{sub}") as key:
                    location = winreg.QueryValueEx(key, "InstallLocation")[0]
                found = _valid_dir(location)
                if found is not None:
                    return found
            except OSError:
                pass
        try:
            with winreg.OpenKey(hive, uninstall) as key:
                index = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, index)
                        index += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(key, sub) as item:
                            name = winreg.QueryValueEx(item, "DisplayName")[0]
                    except OSError:
                        continue
                    if "Universal Agent" not in str(name):
                        continue
                    try:
                        with winreg.OpenKey(key, sub) as item:
                            for value in ("InstallLocation", "UninstallString"):
                                try:
                                    raw = winreg.QueryValueEx(item, value)[0]
                                except OSError:
                                    continue
                                if (
                                    value == "UninstallString"
                                    and "unins000.exe" in str(raw).lower()
                                ):
                                    raw = str(raw).strip().strip('"')
                                    raw = str(Path(raw).parent)
                                found = _valid_dir(raw)
                                if found is not None:
                                    return found
                    except OSError:
                        continue
        except OSError:
            continue

    for base in (
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
    ):
        found = _valid_dir(Path(base) / "Universal Agent" if base else None)
        if found is not None:
            return found

    raise SystemExit(
        "[错误] 找不到已安装的 Universal Agent。\n"
        '       请用 --dir="<安装目录>" 指定，例如：\n'
        '       installer\\update.bat "D:\\Universal Agent"'
    )


def stop_running(target: Path) -> None:
    exe = target / EXE_NAME
    if exe.is_file():
        subprocess.run(
            [str(exe), "--stop"],
            cwd=target,
            timeout=15,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    # 关闭桌面窗口进程（--stop 只停常驻后端，窗口本身还需退出才能覆盖 exe）
    subprocess.run(
        ["taskkill", "/IM", EXE_NAME, "/F"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # 等进程真正消失再覆盖/重启：Windows 上 taskkill /F 是异步的，
    # 立刻启动新实例会撞上未释放的单写者锁，弹「后端提前退出(退出码 5)」。
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        alive = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {EXE_NAME}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        if EXE_NAME.lower() not in alive.lower():
            return
        time.sleep(0.2)


def build_package() -> Path:
    from universal_agent.interfaces.desktop import pack

    print("[1/3] 打包桌面程序（前端构建 + PyInstaller + 启动自检）...", flush=True)
    rc = pack.main([])
    if rc != 0:
        raise SystemExit("[失败] 桌面程序打包未通过。")

    iscc = find_iscc()
    version = pack.project_version()
    setup = DIST / f"UniversalAgent-{version}-win64-Setup.exe"
    print(f"[2/3] 编译安装程序 -> {setup.name} ...", flush=True)
    subprocess.run(
        [str(iscc), "/Q", f"/DAppVersion={version}", str(INSTALLER_DIR / "UniversalAgent.iss")],
        cwd=ROOT,
        check=True,
    )
    if not setup.is_file():
        raise SystemExit(f"[失败] 没有生成安装包：{setup}")
    return setup


def upgrade(target: Path, setup: Path, *, launch: bool) -> None:
    print(f"[3/3] 静默覆盖升级 -> {target} ...", flush=True)
    # Inno Setup 对带空格的路径要求把整个 "/DIR=..." 作为一个带引号的参数
    subprocess.run(
        [str(setup), "/SILENT", f'"/DIR={target}"'],
        cwd=ROOT,
        check=True,
    )
    if not (target / EXE_NAME).is_file():
        raise SystemExit(f"[失败] 升级后目标目录缺少 {EXE_NAME}：{target}")
    print(f"[完成] 已更新到 {target}", flush=True)
    print("       数据目录（.env / 会话 / 记忆）未改动：%LOCALAPPDATA%\\UniversalAgent", flush=True)
    if launch:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen(
            [str(target / EXE_NAME)],
            cwd=target,
            creationflags=flags,
            close_fds=True,
        )
        print("       已重新启动。", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="原地更新已安装的 Universal Agent")
    parser.add_argument("--dir", help="安装目录（默认自动从卸载注册表探测）")
    parser.add_argument("--no-build", action="store_true", help="跳过打包，直接用现有 dist 安装包")
    parser.add_argument("--no-launch", action="store_true", help="更新完成后不自动启动")
    args = parser.parse_args(argv)

    target = find_install_dir(args.dir)
    print(f"安装目录：{target}", flush=True)
    stop_running(target)

    if args.no_build:
        from universal_agent.interfaces.desktop import pack

        setup = DIST / f"UniversalAgent-{pack.project_version()}-win64-Setup.exe"
        if not setup.is_file():
            raise SystemExit(f"[错误] 找不到安装包：{setup}（不要传 --no-build）")
    else:
        setup = build_package()

    upgrade(target, setup, launch=not args.no_launch)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))
    raise SystemExit(main())
