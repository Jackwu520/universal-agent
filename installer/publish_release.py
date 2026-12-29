"""把最新桌面程序发布到 GitHub Releases，供已安装用户自动更新。

用法：
    .venv\\Scripts\\python.exe installer\\publish_release.py                 # 打包+编译+发 Release
    .venv\\Scripts\\python.exe installer\\publish_release.py --notes "修复 xxx"
    .venv\\Scripts\\python.exe installer\\publish_release.py --no-build      # 用现有 dist 发布
    .venv\\Scripts\\python.exe installer\\publish_release.py --dry-run       # 只生成 latest.json

前置：本机已登录 `gh`（https://cli.github.com/），且有该仓库的 Release 权限。
客户端通过 releases/latest/download/latest.json 读取版本清单，无需知道 tag。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

REPO = "Jackwu520/universal-agent"
DIST = ROOT / "dist"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_if_needed(version: str) -> Path:
    import os

    setup = DIST / f"UniversalAgent-{version}-win64-Setup.exe"
    from universal_agent.interfaces.desktop import pack

    rc = pack.main([])
    if rc != 0:
        raise SystemExit("[失败] 桌面程序打包未通过。")
    iscc = None
    for base in (
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("LOCALAPPDATA", ""),
    ):
        if not base:
            continue
        candidate = Path(base) / "Inno Setup 6" / "ISCC.exe"
        if candidate.is_file():
            iscc = candidate
            break
        candidate = Path(base) / "Programs" / "Inno Setup 6" / "ISCC.exe"
        if candidate.is_file():
            iscc = candidate
            break
    if iscc is None:
        raise SystemExit("[失败] 未找到 Inno Setup 6 的 ISCC.exe")
    subprocess.run(
        [str(iscc), "/Q", f"/DAppVersion={version}", str(ROOT / "installer/UniversalAgent.iss")],
        cwd=ROOT,
        check=True,
    )
    if not setup.is_file():
        raise SystemExit(f"[失败] 未生成安装包：{setup}")
    return setup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="发布 Universal Agent 到 GitHub Releases")
    parser.add_argument("--version", help="版本号（默认读 pyproject.toml）")
    parser.add_argument("--notes", default="", help="本次更新说明")
    parser.add_argument(
        "--mirror",
        action="append",
        default=[],
        help="附加国内/内网下载镜像（可重复传；GitHub CDN 不通时客户端自动回退）",
    )
    parser.add_argument("--no-build", action="store_true", help="跳过打包，直接发布现有 dist")
    parser.add_argument("--dry-run", action="store_true", help="只生成 latest.json，不上传")
    args = parser.parse_args(argv)

    from universal_agent.interfaces.desktop import pack

    version = args.version or pack.project_version()
    setup = DIST / f"UniversalAgent-{version}-win64-Setup.exe"
    if not args.no_build:
        setup = build_if_needed(version)
    if not setup.is_file():
        raise SystemExit(f"[错误] 找不到安装包：{setup}（先打包，或不要传 --no-build）")

    tag = f"v{version}"
    manifest = {
        "version": version,
        "setup": setup.name,
        "sha256": sha256_file(setup),
        "size": setup.stat().st_size,
        "download_url": f"https://github.com/{REPO}/releases/download/{tag}/{setup.name}",
        "mirrors": args.mirror,
        "notes": args.notes or f"Universal Agent {version}",
        "published_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    manifest_path = DIST / "latest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"清单已生成：{manifest_path}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0

    check = subprocess.run(
        ["gh", "release", "view", tag, "--repo", REPO],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if check.returncode == 0:
        cmd = [
            "gh",
            "release",
            "upload",
            tag,
            str(setup),
            str(manifest_path),
            "--repo",
            REPO,
            "--clobber",
        ]
    else:
        cmd = [
            "gh",
            "release",
            "create",
            tag,
            str(setup),
            str(manifest_path),
            "--repo",
            REPO,
            "--title",
            f"Universal Agent {version}",
            "--notes",
            manifest["notes"],
        ]
    subprocess.run(cmd, cwd=ROOT, check=True)
    print(f"[完成] 已发布 {tag}：客户端启动时会自动检测到 {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
