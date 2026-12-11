"""架构图守门：`docs/architecture/ARCHITECTURE.html` 必须与真实模块结构一致。

这份图和 `docs/architecture/MAP.md` 分工不同：MAP 是逐文件索引（查"改 X 动哪里"），
这张图是**能力视图**（看"每个模块能做什么、一次请求怎么走"）。

图烂掉的代价比地图更大——它是给人看的第一眼印象，写错了会让人对整个系统
产生错误心智模型。所以和 `test_layering.py` 守依赖、`test_docs_layout.py` 守地图
一样，这里用测试守图：

1. 图的 `packages` 必须与真实包集合**完全相同**（多一个、少一个都红）；
2. 每个包至少一条能力描述，summary 不能空；
3. `worlds` 必须与 `app/worlds/` 下的真实目录完全相同；
4. 每个非空 world 必须有对应的 `world · <name>` 工具组，且工具数一致；
5. 规模数字（行数 / 文件数）偏离真实值超过 50% 就算过期。

最后一条用容差而不是精确相等，是为了不让"改十行代码"就红一次；
但如果一个包涨了／缩了一半，说明它的职能已经变了，该重新看图了。

刷新数字：`python scripts/gen_arch.py --refresh`
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "universal_agent"
PAGE = ROOT / "docs" / "architecture" / "ARCHITECTURE.html"

# 容忍规模数字漂移的比例。超过它才判定"这张图已经不代表现在的代码"。
DRIFT = 0.5

_FLOW_KINDS = {"core", "agent", "app", "io"}


def page_text() -> str:
    assert PAGE.is_file(), "docs/architecture/ARCHITECTURE.html 不见了——这是给人看的第一眼印象"
    return PAGE.read_text(encoding="utf-8")


def arch_data() -> dict:
    """取出页面里的数据块。

    图和渲染代码分离：改图只改这块 JSON，布局由 JS 按数据重排。
    """
    match = re.search(
        r'<script type="application/json" id="arch-data">\s*(\{.*?\})\s*</script>',
        page_text(),
        flags=re.DOTALL,
    )
    assert match, "找不到 id=arch-data 的 JSON 数据块"
    return json.loads(match.group(1))


def real_packages() -> set[tuple[str, str]]:
    """真实存在的（分区, 子包）对。

    只有**带代码**的子包才进图：一个除 `__init__.py` 之外什么都没有的预留位，
    放进能力视图只是一排空卡片，反而稀释了这张图的信息密度（它们在地图的
    §1/§3 里登记着）。所以口径是"有模块才算"——某个预留位落了第一个模块，
    这条断言就会红，逼着同时更新架构图。
    """
    found: set[tuple[str, str]] = set()
    for part in sorted(SRC.iterdir()):
        if not part.is_dir() or part.name.startswith("__"):
            continue
        for sub in sorted(part.iterdir()):
            if not sub.is_dir() or sub.name.startswith("__"):
                continue
            has_code = any(
                f.name != "__init__.py" for f in sub.rglob("*.py") if "__pycache__" not in f.parts
            )
            if has_code:
                found.add((part.name, sub.name))
    return found


def package_size(group: str, pkg: str) -> tuple[int, int]:
    """子包自身的规模。路径恒为 `分区/子包`——图里的 group 就是分区名。"""
    files = [f for f in (SRC / group / pkg).rglob("*.py") if "__pycache__" not in f.parts]
    lines = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files)
    return lines, len(files)


# `extensions/worlds/contracts` 是公共契约的预留位，不是"世界"本身。
NOT_A_WORLD = {"contracts"}


def real_worlds() -> set[str]:
    return {
        p.name
        for p in (SRC / "extensions" / "worlds").iterdir()
        if p.is_dir() and (p / "__init__.py").is_file() and p.name not in NOT_A_WORLD
    }


@pytest.fixture(scope="module")
def data() -> dict:
    return arch_data()


def test_page_has_required_sections(data: dict) -> None:
    for key in ("packages", "groups", "worlds", "tool_groups", "flow"):
        assert key in data, f"数据块缺 `{key}`"


def test_packages_match_reality_exactly(data: dict) -> None:
    """图里的包集合必须与真实目录**完全相同**。

    这是"加了模块必须更新架构图"的强制点：新建一个包而没写进图，这里就红。
    """
    documented = {(p["group"], p["pkg"]) for p in data["packages"]}
    real = real_packages()

    missing = sorted(f"{g}/{p}" for g, p in real - documented)
    phantom = sorted(f"{g}/{p}" for g, p in documented - real)

    assert missing == [], f"这些包没进架构图，请补进 docs/architecture/ARCHITECTURE.html：{missing}"
    assert phantom == [], f"架构图里有不存在的包：{phantom}"


def test_no_duplicate_packages(data: dict) -> None:
    seen: set[tuple[str, str]] = set()
    for p in data["packages"]:
        key = (p["group"], p["pkg"])
        assert key not in seen, f"{key} 在图里出现了两次"
        seen.add(key)


def test_every_package_describes_its_capability(data: dict) -> None:
    """每个包必须说清"能做什么"。只写名字的图没有价值。"""
    empty = [
        f"{p['group']}/{p['pkg']}"
        for p in data["packages"]
        if not str(p.get("summary", "")).strip() or not p.get("caps")
    ]
    assert empty == [], f"这些包没有能力描述：{empty}"

    blank = [
        f"{p['group']}/{p['pkg']}"
        for p in data["packages"]
        if any(not str(c).strip() for c in p["caps"])
    ]
    assert blank == [], f"这些包有空白的能力条目：{blank}"


def test_package_sizes_are_not_stale(data: dict) -> None:
    """规模数字偏离超过 DRIFT 就算过期——职能已经变了，该重新看图。"""
    stale: list[str] = []
    for p in data["packages"]:
        lines, files = package_size(p["group"], p["pkg"])
        for key, actual in (("lines", lines), ("files", files)):
            shown = p.get(key, 0)
            if actual == 0:
                continue
            if abs(shown - actual) / actual > DRIFT:
                stale.append(f"{p['group']}/{p['pkg']}.{key}：图里 {shown}，实际 {actual}")
    assert stale == [], "架构图的规模数字已过期，跑 `python scripts/gen_arch.py --refresh`：\n" + "\n".join(stale)


def test_worlds_match_reality(data: dict) -> None:
    documented = {w["name"] for w in data["worlds"]}
    real = real_worlds()
    assert documented == real, (
        f"图里的世界与 app/worlds/ 不一致：缺 {sorted(real - documented)}，"
        f"多 {sorted(documented - real)}"
    )


def test_every_world_has_matching_tool_group(data: dict) -> None:
    """每个真的会出工具的世界，都要在下方工具清单里有一组。"""
    groups = {g["label"]: g for g in data["tool_groups"]}
    problems: list[str] = []
    for w in data["worlds"]:
        if w["tools"] == 0:
            continue
        label = next(
            (lbl for lbl in groups if lbl.startswith(f"world · {w['name']}")),
            None,
        )
        if label is None:
            problems.append(f"world `{w['name']}` 有 {w['tools']} 个工具，但工具清单里没有这一组")
        elif groups[label]["count"] != w["tools"]:
            problems.append(
                f"world `{w['name']}` 工具数不一致：worlds 里 {w['tools']}，"
                f"工具组里 {groups[label]['count']}"
            )
    assert problems == [], "\n".join(problems)


def test_tool_groups_are_well_formed(data: dict) -> None:
    for g in data["tool_groups"]:
        assert g["count"] > 0, f"工具组 `{g['label']}` 数量为 0"
        assert g["names"], f"工具组 `{g['label']}` 没有列出任何工具名"
        assert g["count"] >= len(g["names"]), (
            f"工具组 `{g['label']}` 声明 {g['count']} 个，却列了 {len(g['names'])} 个名字"
        )


def test_flow_only_uses_known_layers(data: dict) -> None:
    """流程图里的标签只能是四层之一，不能写错层名。"""
    unknown: list[str] = []
    for row in data["flow"]:
        for item in row["items"]:
            label, kind = item[0], item[1]
            if kind not in _FLOW_KINDS:
                unknown.append(f"{label}（{kind}）")
    assert unknown == [], f"流程图用了未知的层标记：{unknown}"


def test_groups_cover_all_packages(data: dict) -> None:
    """每个包所属的组都必须在 `groups` 里有一句"这一层是什么"。"""
    declared = set(data["groups"])
    used = {p["group"] for p in data["packages"]}
    assert used <= declared, f"有包落在未声明的组里：{sorted(used - declared)}"
    for group, info in data["groups"].items():
        assert str(info.get("nature", "")).strip(), f"组 `{group}` 没有说明这一层是什么"


def test_page_renders_from_data_not_hardcoded_blocks() -> None:
    """图主体必须由 JS 从数据块渲染，不能在 HTML 里手写死。

    手写的块改一处漏一处，就是 `ARCHITECTURE.md` 旧 §4 烂掉的方式。
    这里做一个弱检查：`<body>` 里不应该直接出现包名＋行数的硬编码组合。
    """
    text = page_text()
    body = text.split("<body>", 1)[1].split("<script", 1)[0]
    for pkg in ("kernel", "context", "runtime", "worlds", "bootstrap"):
        pattern = re.compile(rf"{pkg}/\s*</?[a-z]+[^>]*>\s*\d")
        assert not pattern.search(body), f"`{pkg}` 的行数被硬编码在 HTML 里了，应该走数据块"
