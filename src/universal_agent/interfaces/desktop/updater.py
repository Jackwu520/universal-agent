"""桌面端自动更新（GitHub Releases 清单 + 静默覆盖安装）。

设计要点：
- 版本清单固定在 `latest.json`，由 `installer/publish_release.py` 随新版安装包一起上传；
  用 `releases/latest/download/latest.json` 这个稳定地址，客户端无需知道 tag。
- 更新包就是完整 Setup.exe（约 38MB），校验 SHA-256 后用 `/SILENT "/DIR=..."` 覆盖升级；
  用户数据固定在 %LOCALAPPDATA%\\UniversalAgent，与安装目录解耦，不会被覆盖碰到。
- 覆盖正在运行的 exe 必须由**独立进程**执行：`--apply-update` 启动一个 detached 的
  同款 exe，等原后端退出后跑安装器，再拉起新版本。
- 网络异常只影响更新提示，绝不影响主程序启动；可用 UA_UPDATE_MANIFEST_URL 改更新源。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MANIFEST_URL = (
    "https://github.com/Jackwu520/universal-agent/releases/latest/download/latest.json"
)
REPO_API = "https://api.github.com/repos/Jackwu520/universal-agent"
CACHE_TTL_S = 6 * 3600
_UA = "UniversalAgent-Updater/1.0"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def install_dir() -> Path | None:
    """只返回打包后 exe 所在目录；源码运行时不适用原地自更新。"""
    if not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable).resolve().parent


def local_version(base: Path | None = None) -> str:
    """打包时由 pack.py 写入安装目录的 version.txt；源码运行时回退到 pyproject。"""
    root = base if base is not None else install_dir()
    if root is not None:
        marker = root / "version.txt"
        if marker.is_file():
            return marker.read_text(encoding="utf-8").strip()
    from universal_agent.interfaces.desktop.pack import project_version

    return project_version()


def _version_tuple(raw: str) -> tuple[Any, ...]:
    """把 '0.1.0.dev1' / '1.2.3' 拆成可比较的 (数字..., 阶段, 序号)。"""
    text = raw.strip().lstrip("vV")
    match = re.match(r"^(\d+(?:\.\d+)*)(?:\.?(a|b|rc|dev|post)(\d*))?", text)
    if match is None:
        return ((0,), "dev", 0)
    parts = tuple(int(x) for x in match.group(1).split("."))
    stage = match.group(2) or "final"
    num = int(match.group(3) or 0)
    # final > post > rc > b > a > dev
    rank = {"dev": 0, "a": 1, "b": 2, "rc": 3, "final": 4, "post": 5}[stage]
    return (parts, rank, num)


def is_newer(remote: str, local: str) -> bool:
    return _version_tuple(remote) > _version_tuple(local)


def manifest_url() -> str:
    return os.environ.get("UA_UPDATE_MANIFEST_URL", "").strip() or DEFAULT_MANIFEST_URL


def _manifest_via_api(timeout: float) -> dict[str, Any]:
    """用 api.github.com 读取 latest.json 资产（部分网络只放行 API 域名）。"""
    headers = {"User-Agent": _UA, "Accept": "application/vnd.github+json"}
    with urllib.request.urlopen(
        urllib.request.Request(f"{REPO_API}/releases/latest", headers=headers), timeout=timeout
    ) as resp:
        release = json.loads(resp.read(256 * 1024).decode("utf-8"))
    asset = next((a for a in release.get("assets", []) if a.get("name") == "latest.json"), None)
    if asset is None:
        raise ValueError("最新 Release 没有 latest.json")
    with urllib.request.urlopen(
        urllib.request.Request(
            f"{REPO_API}/releases/assets/{asset['id']}",
            headers={"User-Agent": _UA, "Accept": "application/octet-stream"},
        ),
        timeout=timeout,
    ) as resp:
        payload = json.loads(resp.read(64 * 1024).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("latest.json 不是 JSON 对象")
    return payload


def fetch_manifest(url: str | None = None, timeout: float = 6.0) -> dict[str, Any]:
    explicit = bool(url) or bool(os.environ.get("UA_UPDATE_MANIFEST_URL", "").strip())
    data: dict[str, Any] | None = None
    errors: list[str] = []
    if not explicit:
        try:
            data = _manifest_via_api(timeout)
        except Exception as exc:
            errors.append(f"API: {exc}")
    if data is None:
        target = url or manifest_url()
        req = urllib.request.Request(
            target, headers={"User-Agent": _UA, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(64 * 1024).decode("utf-8"))
        except Exception as exc:
            errors.append(f"清单: {exc}")
            raise OSError("；".join(errors)) from exc
    if not isinstance(data, dict) or not data.get("version") or not data.get("setup"):
        raise ValueError("更新清单缺少 version 或 setup 字段")
    return data


def setup_download_url(manifest: dict[str, Any], from_url: str | None = None) -> str:
    direct = str(manifest.get("download_url") or "").strip()
    if direct:
        return direct
    parsed = urllib.parse.urlparse(from_url or manifest_url())
    base = parsed._replace(path=parsed.path.rsplit("/", 1)[0] + "/")
    return urllib.parse.urljoin(base.geturl(), str(manifest["setup"]))


def download_setup(manifest: dict[str, Any], dest_dir: Path, from_url: str | None = None) -> Path:
    """按主地址 -> mirrors -> 推导地址依次下载，首个 SHA-256 校验通过即返回。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = str(manifest["setup"])
    if Path(name).name != name or not name.lower().endswith(".exe"):
        raise ValueError(f"非法的安装包文件名：{name!r}")
    dest = dest_dir / name
    expected = str(manifest.get("sha256") or "").strip().lower()
    candidates = [
        str(manifest.get("download_url") or "").strip(),
        *(str(item).strip() for item in manifest.get("mirrors") or []),
        setup_download_url(manifest, from_url),
    ]
    seen: set[str] = set()
    errors: list[str] = []
    for url in candidates:
        if not url or url in seen:
            continue
        seen.add(url)
        digest = hashlib.sha256()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
            actual = digest.hexdigest()
            if expected and actual != expected:
                raise ValueError(f"SHA-256 不匹配（期望 {expected[:12]}…，实际 {actual[:12]}…）")
            return dest
        except Exception as exc:
            dest.unlink(missing_ok=True)
            errors.append(f"{url.split('/')[2]}: {exc}")
    raise OSError("所有更新地址都不可用：" + "；".join(errors))


def cache_file(home: Path) -> Path:
    return Path(os.environ.get("UA_DATA_DIR", str(home / "data"))) / "update-check.json"


def read_cache(home: Path) -> dict[str, Any] | None:
    path = cache_file(home)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_cache(home: Path, payload: dict[str, Any]) -> None:
    path = cache_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def status(home: Path, *, force: bool = False, timeout: float = 6.0) -> dict[str, Any]:
    """返回界面用的更新状态；网络失败时只带 error 字段，不抛异常。"""
    current = local_version()
    cached = read_cache(home)
    age = time.time() - float(cached.get("checked_at", 0)) if cached else CACHE_TTL_S + 1
    if force or age > CACHE_TTL_S or not cached or cached.get("current") != current:
        try:
            manifest = fetch_manifest(timeout=timeout)
            payload: dict[str, Any] = {
                "current": current,
                "checked_at": time.time(),
                "latest": manifest.get("version"),
                "notes": manifest.get("notes", ""),
                "size": manifest.get("size"),
                "available": is_newer(str(manifest["version"]), current),
                "error": None,
            }
            write_cache(home, payload)
            cached = payload
        except Exception as exc:
            cached = {
                "current": current,
                "checked_at": time.time(),
                "latest": None,
                "notes": "",
                "size": None,
                "available": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
    result = dict(cached)
    result["current"] = current
    result["source"] = manifest_url()
    return result


def _wait_pid(pid: int, timeout_s: float = 45.0) -> None:
    """等触发更新的后端进程真正退出，避免安装器撞上文件占用。"""
    if pid <= 0:
        return
    if sys.platform == "win32":
        windll: Any = getattr(ctypes, "windll", None)
        kernel: Any = windll.kernel32
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return
        try:
            kernel.WaitForSingleObject(handle, int(timeout_s * 1000))
        finally:
            kernel.CloseHandle(handle)


def apply_update(setup: Path, target: Path, *, wait_pid: int = 0, launch: bool = True) -> int:
    """独立进程执行：等旧进程退出 -> 停后端 -> 静默覆盖 -> 重新启动。"""
    _wait_pid(wait_pid)
    exe = target / "UniversalAgent.exe"
    if exe.is_file():
        subprocess.run(
            [str(exe), "--stop"],
            cwd=target,
            timeout=15,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
    subprocess.run(
        ["taskkill", "/IM", "UniversalAgent.exe", "/F"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
    )
    result = subprocess.run(
        [str(setup), "/SILENT", f'"/DIR={target}"'],
        cwd=target,
        check=False,
        creationflags=_NO_WINDOW,
    )
    if result.returncode != 0:
        return result.returncode
    if launch:
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | _NO_WINDOW
        )
        subprocess.Popen(
            [str(target / "UniversalAgent.exe")],
            cwd=target,
            creationflags=flags,
            close_fds=True,
        )
    return 0


def spawn_applier(setup: Path, target: Path, wait_pid: int) -> None:
    """从后端进程拉起独立的更新执行器，随后后端即可安全退出。"""
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | _NO_WINDOW
    )
    subprocess.Popen(
        [
            str(target / "UniversalAgent.exe"),
            "--apply-update",
            str(setup),
            "--apply-dir",
            str(target),
            "--apply-pid",
            str(wait_pid),
        ],
        cwd=target,
        creationflags=flags,
        close_fds=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
