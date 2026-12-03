"""分层守门：用 AST 扫描 import 方向，而不是靠自觉。

`ARCHITECTURE.md` §3.5 的依赖方向是硬约束。人写代码时会为了方便反向 import，
所以要有机器拦。这里只检查项目内 import（`universal_agent.*`），第三方不管。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "universal_agent"

# 每层允许依赖的层（含自身）。没列出的层默认只能依赖 kernel。
#
# 方向：kernel ← llm ← session ← runtime ← product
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
]

ROOT = "universal_agent"


def _layer_of(path: Path) -> str:
    parts = path.relative_to(SRC).parts
    return parts[0] if len(parts) > 1 else "__root__"


def _imported_layers(tree: ast.AST) -> set[str]:
    layers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            if parts[0] == ROOT and len(parts) > 1:
                layers.add(parts[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == ROOT and len(parts) > 1:
                    layers.add(parts[1])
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


def test_no_reverse_imports() -> None:
    assert collect_violations() == []


def test_scanner_detects_deliberate_reverse_import() -> None:
    """扫描器本身也要被测：否则它永远是绿的。"""
    source = "from universal_agent.runtime.agent import Agent\n"

    assert violations_in_source(source, "kernel") == ["kernel -> runtime"]


def test_session_may_depend_on_llm_types() -> None:
    source = "from universal_agent.llm.types import Message\n"

    assert violations_in_source(source, "session") == []


def test_llm_may_not_depend_on_session() -> None:
    source = "import universal_agent.session.log\n"

    assert violations_in_source(source, "llm") == ["llm -> session"]


def test_key_layers_never_depend_upward() -> None:
    """抽查几条最容易"顺手就写了"的向上依赖。"""
    for layer, upper in FORBIDDEN_EXAMPLES:
        source = f"from universal_agent.{upper}.anything import X\n"
        assert violations_in_source(source, layer) == [f"{layer} -> {upper}"], layer
