"""分层守门：用 AST 扫描 import 方向，而不是靠自觉。

`ARCHITECTURE.md` §3.5 的依赖方向是硬约束。人写代码时会为了方便反向 import，
所以要有机器拦。这里只检查项目内 import（`universal_agent.*`），第三方不管。

目录形态是三层分组：`core/` → `agent/` → `app/`，包名在第二段。

    universal_agent.core.kernel.x      core 组，层 = kernel
    universal_agent.agent.tools.types  agent 组，层 = tools
    universal_agent.app.worlds.mobile  app 组，层 = worlds

规则仍然按**层名**写（不按组名），因为"tools 不能 import runtime"这条约束
跟它们被分在哪个目录无关。分组只是让人一眼看见方向。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "universal_agent"

# 分组目录 -> 它下面允许出现的包。反过来就是"这个包属于哪个组"。
GROUPS: dict[str, set[str]] = {
    "core": {"kernel", "llm", "policy", "session", "execution", "observability"},
    "agent": {"tools", "memory", "extensions", "runtime"},
    "app": {"worlds", "visual", "product"},
}
GROUP_OF: dict[str, str] = {pkg: group for group, pkgs in GROUPS.items() for pkg in pkgs}

# 每层允许依赖的层（含自身）。没列出的层默认只能依赖 kernel。
#
# 方向（等价于目录方向 core/ → agent/ → app/）：
#       kernel ← llm ← session ← runtime ← product
#       kernel ← policy ← tools ← extensions
#       kernel ← execution ← tools
# 反向依赖一律禁止：session 不能知道 runtime 的存在，tools 不能 import runtime。
_LOWER = {"kernel"}
ALL_LAYERS = {
    "kernel",
    "llm",
    "session",
    "policy",
    "execution",
    "tools",
    "extensions",
    "memory",
    "observability",
    "worlds",
    "visual",
    "runtime",
    "product",
}

ALLOWED: dict[str, set[str]] = {
    "kernel": {"kernel"},
    "llm": {"kernel", "llm"},
    "session": {"kernel", "llm", "session"},
    "policy": {"kernel", "llm", "policy"},
    "execution": {"kernel", "llm", "execution"},
    "tools": {"kernel", "llm", "policy", "execution", "tools"},
    "extensions": {"kernel", "llm", "policy", "execution", "tools", "runtime"} | {"extensions"},
    # memory / extensions 依赖 runtime 的**唯一原因**是 `runtime.prompt.ContextSource`——
    # 那是它们要实现/使用的协议，不是 Agent Loop。runtime 反向绝不依赖它们，见下方守卫。
    "memory": {"kernel", "llm", "policy", "execution", "tools", "runtime", "memory"},
    "observability": {"kernel", "llm", "session", "observability"},
    # 一个 world 只向下依赖"怎么定义工具、怎么判权限、怎么落副作用"，
    # 不知道 Agent 怎么跑（runtime）、对话怎么记（session）、产品怎么装（product）。
    "worlds": {"kernel", "llm", "policy", "execution", "tools", "worlds"},
    # visual 与 worlds 是兄弟：一个往 registry 里塞工具、一个塞图表的渲染契约。
    # 两者都只向下依赖，不许知道 runtime / session / product。
    "visual": {"kernel", "llm", "policy", "execution", "tools", "visual"},
    "runtime": {
        "kernel",
        "llm",
        "session",
        "policy",
        "execution",
        "tools",
        "runtime",
    },
    "product": ALL_LAYERS,
}

# 这些层如果 import 了别的层，就是架构回归，必须红。用来防止"顺手 import"绕过上面的大集合。
FORBIDDEN_EXAMPLES = [
    ("session", "runtime"),
    ("tools", "runtime"),
    ("execution", "tools"),
    ("llm", "tools"),
    ("policy", "tools"),
    ("runtime", "extensions"),
    ("runtime", "memory"),
    ("runtime", "product"),
    ("session", "tools"),
    ("worlds", "runtime"),
    ("worlds", "session"),
    ("worlds", "product"),
    ("visual", "runtime"),
    ("visual", "session"),
    ("visual", "product"),
]

ROOT = "universal_agent"


def _layer_of(path: Path) -> str:
    """`core/kernel/x.py` -> kernel；`core/__init__.py` 与根文件 -> `__root__`。

    第一段是分组名时要往下一段看，否则会把整个 core/ 当成一层。
    """
    parts = path.relative_to(SRC).parts
    if len(parts) > 2 and parts[0] in GROUPS:
        return parts[1]
    if len(parts) > 1 and parts[0] in GROUP_OF:
        return parts[0]
    return "__root__"


def _layer_of_module(module: str) -> str | None:
    """`universal_agent.core.kernel.x` -> kernel。不在已知包里则 None。

    以前直接取 `parts[1]`；加了分组之后中间多一段，必须跳过组名。
    未知包（比如 `universal_agent.plugins` 这种 entry-point 组名）返回 None，
    不能被误判成某一层。
    """
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != ROOT:
        return None
    if parts[1] in GROUPS:
        return parts[2] if len(parts) > 2 and parts[2] in GROUPS[parts[1]] else None
    return parts[1] if parts[1] in GROUP_OF else None


def _imported_layers(tree: ast.AST) -> set[str]:
    layers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            layer = _layer_of_module(node.module)
            if layer:
                layers.add(layer)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                layer = _layer_of_module(alias.name)
                if layer:
                    layers.add(layer)
    return layers


def violations_in_source(source: str, layer: str) -> list[str]:
    allowed = ALLOWED.get(layer, {"kernel"})
    return sorted(f"{layer} -> {other}" for other in _imported_layers(ast.parse(source)) - allowed)


def collect_violations(root: Path = SRC) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        layer = _layer_of(path)
        if layer == "__root__":
            continue
        found.extend(violations_in_source(path.read_text(encoding="utf-8"), layer))
    return found


def _imported_worlds(tree: ast.AST) -> set[str]:
    """这个文件 import 了哪些 world 包（`universal_agent.app.worlds.<name>...`）。"""
    found: set[str] = set()
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        for module in modules:
            parts = module.split(".")
            if len(parts) >= 4 and parts[0] == ROOT and parts[1] == "app" and parts[2] == "worlds":
                found.add(parts[3])
    return found


def test_worlds_do_not_import_each_other() -> None:
    """worlds 之间禁止互相 import。

    `home` 的状态机被 `mobile` 直接引用之后，改一个字段要问"会不会影响手机"——
    而两个世界唯一的共同点只是"都是被操作的外部系统"。共享的东西应该上浮到
    `tools` / `policy` / `kernel`，不能靠横向 import 抄近路。
    """
    root = SRC / "app" / "worlds"
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if len(relative.parts) == 1:  # worlds/__init__.py 本身不属于任何 world
            continue
        own = relative.parts[0]
        for other in _imported_worlds(ast.parse(path.read_text(encoding="utf-8"))):
            if other != own:
                violations.append(f"{own} -> {other}")
    assert violations == []


def test_world_isolation_checker_catches_violation() -> None:
    """扫描器本身也要被测：否则 worlds 之间那条规则永远是绿的。"""
    source = "from universal_agent.app.worlds.home.mock import build_mock_home_tools\n"
    imported = _imported_worlds(ast.parse(source))
    assert imported == {"home"}
    # 站在 mobile 的位置看，这就是一次跨 world 依赖。
    assert [world for world in imported if world != "mobile"] == ["home"]


def test_no_reverse_imports() -> None:
    assert collect_violations() == []


def test_scanner_detects_deliberate_reverse_import() -> None:
    """扫描器本身也要被测：否则它永远是绿的。"""
    source = "from universal_agent.agent.runtime.agent import Agent\n"

    assert violations_in_source(source, "kernel") == ["kernel -> runtime"]


def test_session_may_depend_on_llm_types() -> None:
    source = "from universal_agent.core.llm.types import Message\n"

    assert violations_in_source(source, "session") == []


def test_llm_may_not_depend_on_session() -> None:
    source = "import universal_agent.core.session.log\n"

    assert violations_in_source(source, "llm") == ["llm -> session"]


def test_key_layers_never_depend_upward() -> None:
    """抽查几条最容易"顺手就写了"的向上依赖。"""
    for layer, upper in FORBIDDEN_EXAMPLES:
        source = f"from universal_agent.{GROUP_OF[upper]}.{upper}.anything import X\n"
        assert violations_in_source(source, layer) == [f"{layer} -> {upper}"], layer


def test_only_grouped_packages_at_top_level() -> None:
    """顶层只允许 `core/` `agent/` `app/` 三个目录，不许再冒出新包。

    这条是给"目录树就是架构图"兜底的：一旦有人图省事在顶层建第 14 个包，
    树就不再表达依赖方向，而且它会默认落在最底层（`ALLOWED` 里查不到）。
    """
    bare = sorted(
        p.name
        for p in SRC.iterdir()
        if p.is_dir() and not p.name.startswith("__") and p.name not in GROUPS
    )
    assert bare == [], f"顶层出现了未分组的包：{bare}，请放进 core/ agent/ app/ 之一"


def test_groups_match_reality() -> None:
    """`GROUPS` 里写的包必须真实存在，且组名与 `GROUP_OF` 自洽。"""
    for group, pkgs in GROUPS.items():
        for pkg in pkgs:
            assert (SRC / group / pkg).is_dir(), f"{group}/{pkg} 不存在"
            assert GROUP_OF[pkg] == group
