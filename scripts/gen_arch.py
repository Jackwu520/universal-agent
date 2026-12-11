"""刷新架构图里的规模数字。

`docs/architecture/ARCHITECTURE.html` 的数据块里有每个子包的行数与文件数，这些数字会随代码
变化。手工维护必然过期，所以留一个一键刷新：

    python scripts/gen_arch.py            # 改写文件
    python scripts/gen_arch.py --check    # 只报告，不写；过期则退出码 1

**能力描述（caps）不在这里生成**——那是人写的，也是这张图真正有价值的部分。
脚本只碰数字，不碰文字，避免把"能做什么"改成一堆自动摘要。

数据块是 JSON，所以这里按 JSON 解析再回写，而不是用正则去抠单行字段：
上一版用正则匹配 `"pkg": "x", "lines": N` 这种**单行**写法，
数据块改成缩进多行之后，正则静默失配、脚本一眼看上去还在正常工作——
这是"工具坏了但没人发现"的典型。JSON 解析对排版不敏感。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "universal_agent"
PAGE = ROOT / "docs" / "architecture" / "ARCHITECTURE.html"

DATA_RE = re.compile(
    r'(<script type="application/json" id="arch-data">\s*)(\{.*?\})(\s*</script>)',
    re.DOTALL,
)


def size_of(path: Path) -> tuple[int, int]:
    files = [f for f in path.rglob("*.py") if "__pycache__" not in f.parts]
    return sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files), len(files)


def package_sizes() -> dict[tuple[str, str], tuple[int, int]]:
    """{(分区, 子包): (行数, 文件数)}。

    只统计**带代码**的子包——与 `tests/test_arch_diagram.py::real_packages` 同口径。
    只有 `__init__.py` 的预留位不进图。
    """
    sizes: dict[tuple[str, str], tuple[int, int]] = {}
    for part in sorted(SRC.iterdir()):
        if not part.is_dir() or part.name.startswith("__"):
            continue
        for sub in sorted(part.iterdir()):
            if not sub.is_dir() or sub.name.startswith("__"):
                continue
            has_code = any(f.name != "__init__.py" for f in sub.rglob("*.py"))
            if has_code:
                sizes[(part.name, sub.name)] = size_of(sub)
    return sizes


# `extensions/worlds/contracts` 是公共契约的预留位，不是"世界"本身。
NOT_A_WORLD = {"contracts"}


def world_sizes() -> dict[str, int]:
    """{world 名: 行数}"""
    root = SRC / "extensions" / "worlds"
    out: dict[str, int] = {}
    for pkg in sorted(root.iterdir()):
        if not pkg.is_dir() or not (pkg / "__init__.py").is_file():
            continue
        if pkg.name in NOT_A_WORLD:
            continue
        out[pkg.name] = size_of(pkg)[0]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="刷新架构图的规模数字")
    parser.add_argument("--check", action="store_true", help="只报告差异，不写文件")
    args = parser.parse_args(argv)

    if not PAGE.is_file():
        print(f"找不到 {PAGE.relative_to(ROOT)}", file=sys.stderr)
        return 2

    text = PAGE.read_text(encoding="utf-8")
    match = DATA_RE.search(text)
    if not match:
        print("找不到 id=arch-data 的 JSON 数据块", file=sys.stderr)
        return 2

    data = json.loads(match.group(2))
    changes: list[str] = []
    problems: list[str] = []

    sizes = package_sizes()
    shown = {(p["group"], p["pkg"]) for p in data["packages"]}
    for key in sorted(sizes):
        if key not in shown:
            problems.append(f"数据块里没有 {key[0]}/{key[1]}，请先手动补上这个包（含 summary 与 caps）")
    for key in sorted(shown - set(sizes)):
        problems.append(f"数据块里有不存在的包 {key[0]}/{key[1]}（或它已没有代码）")

    for p in data["packages"]:
        key = (p["group"], p["pkg"])
        if key not in sizes:
            continue
        lines, files = sizes[key]
        if (p.get("lines"), p.get("files")) != (lines, files):
            changes.append(f"{key[0]}/{key[1]}: {p.get('lines')}/{p.get('files')} → {lines}/{files}")
            p["lines"], p["files"] = lines, files

    w_sizes = world_sizes()
    documented = {w["name"] for w in data["worlds"]}
    for name in sorted(set(w_sizes) - documented):
        problems.append(f"数据块里没有 world {name}，请先手动补上")
    for name in sorted(documented - set(w_sizes)):
        problems.append(f"数据块里有不存在的 world {name}")

    for w in data["worlds"]:
        lines = w_sizes.get(w["name"])
        if lines is None:
            continue
        if w.get("lines") != lines:
            changes.append(f"world/{w['name']}: {w.get('lines')} → {lines}")
            w["lines"] = lines

    for line in problems:
        print(f"[缺] {line}", file=sys.stderr)

    if not changes:
        print("架构图的规模数字已经是最新的。")
        return 1 if problems else 0

    for line in changes:
        print(line)

    if args.check:
        return 1

    body = json.dumps(data, ensure_ascii=False, indent=2)
    PAGE.write_text(text[: match.start(2)] + body + text[match.end(2) :], encoding="utf-8")
    print(f"已写入 {PAGE.relative_to(ROOT)}")
    return 1 if problems else 0
