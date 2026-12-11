"""地图守门：`docs/architecture/MAP.md` 与真实文件树必须一致。

`ARCHITECTURE.md` 的旧 §4 烂过一次——列了 14 个不存在的文件，漏了 62 个真实文件，
结果"审计不了代码"的根因就是这张地图和代码不同步。人肉维护地图一定会烂，
所以这里像 `test_layering.py` 守依赖那样守地图：

1. 地图提到的每个 `.py` 必须真实存在（没有虚构、没有错字）；
2. 每个真实 `.py` 必须被地图提到（没有漏登记）；
3. 地图里的带路径引用（`core/session/log.py`、`builtin/files.py`）必须真的对得上。

规则：加 / 删 / 重命名任何一个 `.py`，同一次提交里改 `docs/architecture/MAP.md`。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "universal_agent"
MAP = ROOT / "docs" / "architecture" / "MAP.md"

# `__init__.py` 是包的骨架，不是"需要被查找的模块"；`__main__.py` 是入口。
# 两者都不进地图的逐文件索引，也不参与"是否漏登记"的对账。
SKIP = {"__init__.py", "__main__.py"}

# 地图也会引用包外的文件（守门测试、脚本）。它们不属于 `src/`，不参与对账。
EXTERNAL_PREFIXES = ("tests/", "scripts/", ".ua/")

GROUPS = {
    "agent",
    "extensions",
    "security",
    "platform",
    "interfaces",
}


def real_modules() -> set[str]:
    """项目里真实存在的模块文件名（不含 `__init__.py`）。"""
    return {p.name for p in SRC.rglob("*.py") if p.name not in SKIP}


def real_paths() -> set[str]:
    """`src/` 下所有 `.py` 的相对路径（POSIX 分隔，**含** `__init__.py`）。

    校验地图里的带路径引用时要用全集：`agent/tools/builtin/__init__.py`
    确实存在，只是不单独登记。
    """
    return {p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py")}


def map_body() -> str:
    """地图正文（§1–§4）。

    §5 是"当年烂成什么样"的复盘，会**故意**提到 `compaction.py` / `contracts.py`
    这些不存在的文件名，所以不参与对账。
    """
    return MAP.read_text(encoding="utf-8").split("\n## 5.")[0]


def documented_refs() -> set[str]:
    """地图里所有反引号包起来的 `.py` 引用，去掉包外文件与命令行。

    带空格的是命令（`` `python scripts/gen_arch.py` ``），不是文件路径。
    """
    refs = set(re.findall(r"`([^`]+\.py)`", map_body()))
    return {
        ref
        for ref in refs
        if not ref.startswith(EXTERNAL_PREFIXES) and " " not in ref
    }


def documented_names() -> set[str]:
    return {ref.split("/")[-1] for ref in documented_refs()} - SKIP


def test_map_exists() -> None:
    assert MAP.is_file(), "docs/architecture/MAP.md 不见了——它是审计的入口"


def test_map_has_no_phantom_files() -> None:
    """地图不能提不存在的文件。错字在这里暴露，而不是在下一个人 grep 的时候。"""
    phantom = sorted(documented_names() - real_modules())
    assert phantom == [], f"地图提到了不存在的文件：{phantom}"


def test_map_has_no_unlisted_files() -> None:
    """真实文件不能漏登记。漏了就等于"看不见"，等于审计不了。"""
    missing = sorted(real_modules() - documented_names())
    assert missing == [], f"这些文件没进 docs/architecture/MAP.md：{missing}（新增文件请同时改地图）"


def test_map_paths_point_to_real_locations() -> None:
    """带路径的引用要对得上真实位置，防止重排后地图还写着旧路径。

    两种写法都要管：绝对组路径 `core/session/log.py`，和包内相对路径 `builtin/files.py`。
    """
    real = real_paths()
    wrong: list[str] = []
    for ref in sorted(documented_refs()):
        if "/" not in ref:
            continue
        if ref in real:
            continue
        # 也允许包内相对写法：`builtin/files.py` 只要求它是某个真实路径的后缀。
        if any(path.endswith("/" + ref) for path in real):
            continue
        wrong.append(ref)
    assert wrong == [], f"地图里的路径找不到对应文件：{wrong}"


def test_top_level_tree_in_map_matches_groups() -> None:
    """地图开头那张三层树必须和真实目录一致。"""
    body = map_body()
    for group in GROUPS:
        assert f"{group}/" in body, f"地图没提 {group}/"
        assert (SRC / group).is_dir(), f"{group}/ 目录不存在"
    listed = set(re.findall(r"^├── (\w+)/", body, flags=re.MULTILINE))
    listed |= set(re.findall(r"^└── (\w+)/", body, flags=re.MULTILINE))
    if listed:  # 树存在时才对账，允许地图只用表格
        assert listed == GROUPS, f"地图的顶层树与真实分组不一致：{sorted(listed)}"
