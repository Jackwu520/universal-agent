"""仓库布局守门：新加的 5 个运行区不能变成"另一种说法"。

`src/universal_agent/` 之下有 `test_layering.py` 守着依赖方向。这个文件守的是
**分区之外**的那几个区：`applications/` `bundles/` `profiles/` `config/` `data/`。

它们都是**声明**：profile 是一组环境变量预设，bundle 是"这个组合包装了什么"，
config 是配置项的参考模板。声明最容易出的问题是漂移——写的时候是真的，
半年后代码改了而 YAML 没人动，于是它变成一份好看的谎。所以这里逐项钉住：

1. 顶层必须正好是 5 个代码分区 + 5 个运行区；
2. profile / config 里出现的每个 `UA_*` 键，必须在 `platform/configuration/config.py`
   里真的被读到（不是靠记忆写的键名）；
3. bundle 里写的世界名必须真的存在于 `extensions/worlds/`；
4. 每个 profile 都有对应的 `applications/<name>/main.py` 在用；
5. 测试文件必须都在 5 个桶里，`tests/` 根下不许再躺 `test_*.py`；
6. `docs/` 只能是六个桶，文档不许躺回根下——平铺的 docs 等于没有分类。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "universal_agent"
CONFIG = SRC / "platform" / "configuration" / "config.py"

PARTITIONS = {"agent", "extensions", "security", "platform", "interfaces"}
RUN_AREAS = {"applications", "bundles", "profiles", "config", "data"}

BUCKETS = {"unit", "integration", "plugins", "e2e", "architecture"}

# 文档六个桶。桶名回答的是"这份文档要回答什么问题"，见 `docs/README.md`。
DOC_BUCKETS = {"architecture", "contracts", "plugins", "development", "guides", "operations"}

ENV_KEY = re.compile(r"\bUA_[A-Z0-9_]+\b")
PROFILE_LINE = re.compile(r"^(UA_[A-Z0-9_]+)\s*:", re.MULTILINE)


def known_env_keys() -> set[str]:
    """`config.py` 源码里出现过的所有 `UA_*`。键名靠这个对账，不靠人记。"""
    return set(ENV_KEY.findall(CONFIG.read_text(encoding="utf-8")))


def test_top_level_areas_are_exactly_as_documented() -> None:
    """5 个代码分区在 `src/` 下，5 个运行区在仓库根。

    两组不要混：`agent/` 在 `src/universal_agent/` 里，不在仓库根——
    仓库根是"怎么跑"，`src/` 下才是"是什么"。
    """
    actual = {
        p.name
        for p in ROOT.iterdir()
        if p.is_dir() and not p.name.startswith((".", "_"))
    }
    for area in RUN_AREAS:
        assert area in actual, f"仓库根缺少 `{area}/`"

    for part in PARTITIONS:
        assert (SRC / part).is_dir(), f"`src/universal_agent/{part}/` 不存在"

    stray = {
        p.name
        for p in SRC.iterdir()
        if p.is_dir() and not p.name.startswith("__")
    } - PARTITIONS
    assert stray == set(), f"`src/universal_agent/` 下多出非分区目录：{sorted(stray)}"


def test_every_profile_key_is_actually_read() -> None:
    known = known_env_keys()
    bad: list[str] = []
    profiles = sorted((ROOT / "profiles").glob("*.yaml"))
    assert profiles, "profiles/ 里一份方案都没有"
    for path in profiles:
        for key in PROFILE_LINE.findall(path.read_text(encoding="utf-8")):
            if key not in known:
                bad.append(f"profiles/{path.name}: {key}")
    assert bad == [], f"这些键 config.py 里根本没读，写了也不会生效：{bad}"


def test_config_template_keys_are_actually_read() -> None:
    known = known_env_keys()
    template = ROOT / "config" / "default.yaml"
    bad = [
        key
        for key in PROFILE_LINE.findall(template.read_text(encoding="utf-8"))
        if key not in known
    ]
    assert bad == [], f"config/default.yaml 里有编造的键：{bad}"


def test_bundle_worlds_exist() -> None:
    worlds = {p.name for p in (SRC / "extensions" / "worlds").iterdir() if p.is_dir()}
    bad: list[str] = []
    for path in sorted((ROOT / "bundles").rglob("bundle.yaml")):
        text = path.read_text(encoding="utf-8")
        for name in re.findall(r"^\s*-\s*name:\s*(\w+)", text, re.MULTILINE):
            if name not in worlds:
                bad.append(f"{path.parent.name}: {name}")
    assert bad == [], f"组合包引用了不存在的世界：{bad}"


def test_bundle_env_keys_are_actually_read() -> None:
    known = known_env_keys()
    bad: list[str] = []
    for path in sorted((ROOT / "bundles").rglob("bundle.yaml")):
        text = path.read_text(encoding="utf-8")
        for key in set(ENV_KEY.findall(text)):
            if key not in known:
                bad.append(f"{path.parent.name}: {key}")
    assert bad == [], f"组合包里写了 config.py 不认识的键：{bad}"


def test_every_profile_has_an_application() -> None:
    """每个运行方案都要有一个能跑它的入口，否则这份方案就是死的。"""
    missing: list[str] = []
    for path in sorted((ROOT / "profiles").glob("*.yaml")):
        entry = ROOT / "applications" / path.stem / "main.py"
        if not entry.is_file():
            missing.append(f"profiles/{path.name} 没有 applications/{path.stem}/main.py")
            continue
        source = entry.read_text(encoding="utf-8")
        if f'apply_profile("{path.stem}")' not in source:
            missing.append(f"applications/{path.stem}/main.py 没有加载 profile `{path.stem}`")
    assert missing == [], "\n".join(missing)


def test_applications_are_syntactically_valid() -> None:
    """入口脚本必须能编译——它们不在 `src/` 下，pytest 与 mypy 都不会碰它们。"""
    bad: list[str] = []
    for path in sorted((ROOT / "applications").rglob("*.py")):
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            bad.append(f"{path.relative_to(ROOT).as_posix()}: {exc}")
    assert bad == [], "\n".join(bad)


def test_profiles_loader_can_parse_every_profile() -> None:
    """用真的解析器跑一遍，而不是只看正则能不能匹配。"""
    import sys

    sys.path.insert(0, str(ROOT / "applications"))
    from runtime_profile import parse_profile

    for path in sorted((ROOT / "profiles").glob("*.yaml")):
        values = parse_profile(path)
        assert values, f"profiles/{path.name} 解析出 0 项"


def test_data_layout_exists() -> None:
    for sub in ("memory", "sessions", "storage"):
        assert (ROOT / "data" / sub).is_dir(), f"data/{sub}/ 不存在"


def test_tests_are_all_in_a_bucket() -> None:
    """测试分桶之后，根目录不许再躺 `test_*.py`。

    允许躺在根下的话，新写的测试会因为"最省事"而全留在根下，桶就慢慢空掉，
    而"跑哪一桶"这个问题也就没有答案了。
    """
    tests = ROOT / "tests"
    strays = sorted(p.name for p in tests.glob("test_*.py"))
    assert strays == [], f"这些测试没有分桶：{strays}"

    for bucket in BUCKETS:
        assert (tests / bucket).is_dir(), f"tests/{bucket}/ 不存在"

    for bucket in BUCKETS:
        assert list((tests / bucket).glob("test_*.py")), f"tests/{bucket}/ 里一个测试都没有"


def test_docs_are_exactly_six_buckets() -> None:
    """`docs/` 不许再是平铺的杂物间。

    `docs/` 根下只留 `README.md`（六桶导览）：md 一旦允许躺回根下，
    新文档就会因为"最省事"而全留在根下，桶慢慢空掉，"查文档去哪找"就没有答案——
    和 `tests/` 分桶是同一个道理。
    """
    docs = ROOT / "docs"
    actual = {p.name for p in docs.iterdir() if p.is_dir()}
    assert actual == DOC_BUCKETS, f"docs/ 的桶不对：多了 {sorted(actual - DOC_BUCKETS)}，少了 {sorted(DOC_BUCKETS - actual)}"

    loose = sorted(
        p.name for p in docs.iterdir() if p.is_file() and p.name != "README.md"
    )
    assert loose == [], f"这些文档没分桶：{loose}"


def test_map_lives_in_architecture() -> None:
    """逐文件索引必须在 `docs/architecture/MAP.md`。

    路径写死在这里不是冗余：`test_docs_layout.py` 用同一个常量，两处一起改才叫搬家，
    只改一处就是把守门测试和它守的东西一起搬走了。
    """
    assert (ROOT / "docs" / "architecture" / "MAP.md").is_file()


def test_docs_readme_lists_every_bucket() -> None:
    """`docs/README.md` 是导览，桶里加了东西却不写进导览，等于没有导览。"""
    index = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    for bucket in DOC_BUCKETS:
        assert f"{bucket}/" in index, f"docs/README.md 没提 `{bucket}/`"
