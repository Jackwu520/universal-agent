"""刷新架构图里的规模数字。

`docs/ARCHITECTURE.html` 的数据块里有每个包的行数与文件数，这些数字会随代码
变化。手工维护必然过期，所以留一个一键刷新：

    python scripts/gen_arch.py            # 改写文件
    python scripts/gen_arch.py --check    # 只报告，不写；过期则退出码 1

**能力描述（caps）不在这里生成**——那是人写的，也是这张图真正有价值的部分。
脚本只碰数字，不碰文字，避免把"能做什么"改成一堆自动摘要。

只改数据块里的数字，不动 HTML/CSS/JS，也不重新序列化 JSON：格式保持原样，
diff 里只出现变了的那几个数字。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "universal_agent"
PAGE = ROOT / "docs" / "ARCHITECTURE.html"


def package_sizes() -> dict[tuple[str, str], tuple[int, int]]:
    """{(group, pkg): (行数, 文件数)}"""
    sizes: dict[tuple[str, str], tuple[int, int]] = {}
    for group_dir in sorted(SRC.iterdir()):
        if not group_dir.is_dir() or group_dir.name.startswith("__"):
            continue
        for pkg in sorted(group_dir.iterdir()):
            if not pkg.is_dir() or not (pkg / "__init__.py").is_file():
                continue
            files = [f for f in pkg.rglob("*.py") if "__pycache__" not in f.parts]
            lines = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files)
            sizes[(group_dir.name, pkg.name)] = (lines, len(files))
    return sizes


def world_sizes() -> dict[str, int]:
    """{world 名: 行数}"""
    root = SRC / "app" / "worlds"
    out: dict[str, int] = {}
    for pkg in sorted(root.iterdir()):
        if not pkg.is_dir() or not (pkg / "__init__.py").is_file():
            continue
        files = [f for f in pkg.rglob("*.py") if "__pycache__" not in f.parts]
        out[pkg.name] = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="刷新架构图的规模数字")
    parser.add_argument("--check", action="store_true", help="只报告差异，不写文件")
    args = parser.parse_args(argv)

    if not PAGE.is_file():
        print(f"找不到 {PAGE.relative_to(ROOT)}", file=sys.stderr)
        return 2

    text = PAGE.read_text(encoding="utf-8")
    original = text
    changes: list[str] = []

    # 包：一行里同时有 pkg / lines / files，按包名精确定位。
    for (group, pkg), (lines, files) in package_sizes().items():
        pattern = re.compile(
            rf'("pkg": "{re.escape(pkg)}", "lines": )(\d+)(, "files": )(\d+)'
        )
        match = pattern.search(text)
        if not match:
            print(f"数据块里没有 {group}/{pkg}，请先手动补上这个包", file=sys.stderr)
            continue
        old_lines, old_files = int(match.group(2)), int(match.group(4))
        if (old_lines, old_files) != (lines, files):
            changes.append(f"{group}/{pkg}: {old_lines}/{old_files} → {lines}/{files}")
            text = pattern.sub(rf"\g<1>{lines}\g<3>{files}", text, count=1)

    # 世界：同样是一行，按 name 定位。
    for name, lines in world_sizes().items():
        pattern = re.compile(
            rf'("name": "{re.escape(name)}", "tools": \d+, "lines": )(\d+)'
        )
        match = pattern.search(text)
        if not match:
            print(f"数据块里没有 world {name}，请先手动补上", file=sys.stderr)
            continue
        old = int(match.group(2))
        if old != lines:
            changes.append(f"world/{name}: {old} → {lines}")
            text = pattern.sub(rf"\g<1>{lines}", text, count=1)

    if not changes:
        print("架构图的规模数字已经是最新的。")
        return 0

    for line in changes:
        print(line)

    if args.check:
        print(f"\n共 {len(changes)} 处过期。跑 `python scripts/gen_arch.py` 刷新。")
        return 1

    if text != original:
        PAGE.write_text(text, encoding="utf-8")
        print(f"\n已写回 {PAGE.relative_to(ROOT)}（{len(changes)} 处）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
