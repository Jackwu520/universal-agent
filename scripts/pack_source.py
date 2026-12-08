"""把项目打成源码包。

默认排除：测试、参考仓库（vendored 第三方代码）、构建产物、密钥与运行时数据。
输出到工作区**外面**，免得打出来的包下次又被扫进去。

用法：
    python scripts/pack_source.py                # 生成 zip 到 <项目上级>/industry-agent-package/
    python scripts/pack_source.py --dry-run      # 只看会打进去什么
    python scripts/pack_source.py --out D:/x     # 指定输出目录
    python scripts/pack_source.py --keep-tests   # 连 tests/ 一起打
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARC_PREFIX = ROOT.name

# 顶层要收进来的目录（相对项目根）。没列出来的就是不打包的。
INCLUDE_DIRS = [
    "src",
    "scripts",
    "docs",
    "voice-gateway",
    "frontend",
    "iot",
    ".iot/mobile_world",
    ".iot/mobile_runtime",
]
ROOT_FILES = [
    "README.md",
    "ARCHITECTURE.md",
    "DECISIONS.md",
    "pyproject.toml",
    ".gitignore",
    "UniversalAgent.spec",
    "start.bat",
]

# 任何层级都跳过的目录名
SKIP_DIR_NAMES = {
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pio",
    ".git",
    ".pytest_cache",
    ".idea",
    ".mypy_cache",
    ".ruff_cache",
    ".ua",
    ".workbuddy",
    ".ua-shots",
    ".zcode",
}
# 只在项目根这一层跳过的目录（frontend/dist 要留，根 dist 不留）
SKIP_AT_ROOT = {"dist", "build", "runs", "_archive", "_reference"}
# 这些相对路径整棵剪掉：git 里本来就是忽略的固件工具链
SKIP_PATH_PREFIX = [
    ".iot/pinky",
    ".iot/android",
    ".iot/emu",
    ".iot/wifi_test",
    ".iot/venv",
    ".iot/device_profile",
]
SKIP_FILE_PATTERNS = [
    "*.pyc",
    "*.pyo",
    "*.zip",
    "*.lnk",
    "*.log",
    ".DS_Store",
    "Thumbs.db",
    # 密钥与本地探测产物（与 .gitignore 一致，绝不进包）
    ".env",
    "models.json",
    "probe.json",
    "probe_tmp.json",
    "resp1.json",
    "r.json",
]


def collect(*, keep_tests: bool) -> list[tuple[Path, str]]:
    skip_dirs = set(SKIP_DIR_NAMES)
    if not keep_tests:
        skip_dirs.add("tests")

    def walk(base: Path):
        for dirpath, dirnames, filenames in os.walk(base):
            current = Path(dirpath)
            rel_dir = current.relative_to(ROOT).as_posix()

            kept = []
            for d in dirnames:
                rel = d if rel_dir == "." else f"{rel_dir}/{d}"
                if d in skip_dirs:
                    continue
                if rel in SKIP_AT_ROOT:
                    continue
                if any(rel == p or rel.startswith(p + "/") for p in SKIP_PATH_PREFIX):
                    continue
                kept.append(d)
            dirnames[:] = kept

            for f in filenames:
                if any(fnmatch.fnmatch(f, pat) for pat in SKIP_FILE_PATTERNS):
                    continue
                p = current / f
                yield p, p.relative_to(ROOT).as_posix()

    items: list[tuple[Path, str]] = []
    for name in ROOT_FILES:
        p = ROOT / name
        if p.is_file():
            items.append((p, name))
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if base.is_dir():
            items.extend(walk(base))
    return sorted(items, key=lambda x: x[1])


def main() -> int:
    ap = argparse.ArgumentParser(description="把项目打成源码包（排除测试与参考仓库）")
    ap.add_argument("--out", default=str(ROOT.parent / "industry-agent-package"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-tests", action="store_true")
    args = ap.parse_args()

    items = collect(keep_tests=args.keep_tests)
    total = sum(p.stat().st_size for p, _ in items)
    print(f"待打包：{len(items)} 个文件，{total / 1048576:.1f} MB（未压缩）")

    if args.dry_run:
        by_top: dict[str, list[int]] = {}
        for p, rel in items:
            top = rel.split("/")[0] if "/" in rel else "(根文件)"
            bucket = by_top.setdefault(top, [0, 0])
            bucket[0] += 1
            bucket[1] += p.stat().st_size
        for top, (n, sz) in sorted(by_top.items(), key=lambda kv: -kv[1][1]):
            print(f"  {sz / 1048576:8.2f} MB {n:5} 个  {top}")
        return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = date.today().strftime("%Y%m%d")
    zip_path = out_dir / f"{ARC_PREFIX}-src-{stamp}.zip"

    manifest = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p, rel in items:
            zf.write(p, f"{ARC_PREFIX}/{rel}")
            manifest.append(f"{p.stat().st_size:>9}  {rel}")

    size = zip_path.stat().st_size
    print(f"已生成：{zip_path}")
    print(f"  文件数 {len(items)}　压缩后 {size / 1048576:.1f} MB　压缩率 {size / total:.0%}")

    man = out_dir / f"{ARC_PREFIX}-src-{stamp}.manifest.txt"
    man.write_text(
        f"{ARC_PREFIX} 源码包 {stamp}\n"
        f"文件数 {len(items)}　原始 {total / 1048576:.1f} MB　压缩后 {size / 1048576:.1f} MB\n"
        f"已排除：{'tests/、' if not args.keep_tests else ''}参考仓库、构建产物、密钥与运行时数据\n\n"
        + "\n".join(manifest)
        + "\n",
        encoding="utf-8",
    )
    print(f"  清单：{man}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
