"""分层守门：用 AST 扫描 import 方向，而不是靠自觉。

**分区不是依赖顺序。** 顶层 5 个分区（agent / extensions / security / platform /
interfaces）回答的是"这属于谁的职责"，同一分区内部可能同时存在最底层和最高层。
真正的依赖方向编码在 `RANK` 里——坐标是**分区下的子包**：

    agent/kernel             0   不认识模型 / 工具 / 会话 / 世界
    agent/intelligence       1   模型接入、路由、提示词
    security                 2   这一步能不能做
    platform/infrastructure  3   副作用与观察：执行、日志、指标
    platform/configuration   3   配置
    platform/services        3   服务容器（当前只有测试用）
    platform/events          3   事件子系统归属地（当前为空）
    platform/plugins         3   插件运行系统（当前为空）
    extensions/capabilities  4   工具运行时、内置工具、技能
    agent/context            5   会话事实、上下文装配、记忆
    extensions/integrations  5   MCP / 外部服务接入
    extensions/worlds        5   六类被操作的外部系统
    agent/runtime            6   Agent 循环、任务、运行状态
    interfaces               7   HTTP / CLI / 桌面
    platform/bootstrap       8   组合根：唯一知道"这是一个产品"的地方

规则：**只允许指向严格更低 RANK 的坐标**。同层之间也不行——`agent/context`、
`extensions/integrations`、`extensions/worlds` 都在第 5 层，它们之间零 import。

逆流边（指向同层或更高层）必须逐条登记在 `BACK_EDGES` 里，并写清唯一理由。
`test_back_edges_are_exactly_the_documented_ones` 会把它们钉死：新增一条就红。

另外一条**跨分区**规则单独守着：`agent` 是本体，`extensions` 是可拔掉的，
所以本体只能看扩展的契约，不能看扩展的实现（`PARTITION_RULES`）。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "universal_agent"
ROOT = "universal_agent"

# 5 个分区。顶层只允许这些目录。
PARTITIONS: dict[str, str] = {
    "notification": "通知功能域：通知契约、策略、投递、渠道与业务路由",
    "agent": "智能体本体：不知道自己在哪个产品里跑",
    "extensions": "可拔掉的扩展：能力、世界、外部接入",
    "security": "这一步能不能做",
    "platform": "技术平台：不知道「智能体」要做什么",
    "interfaces": "人和设备从哪里进来",
}

# 扁平分区：内部子包不单独排序，整区共用一个 `RANK` 坐标。
FLAT_PARTITIONS: frozenset[str] = frozenset({"security", "interfaces", "notification"})

# 依赖坐标 -> 层级。数字小的在下，只能被上面依赖。
RANK: dict[str, int] = {
    "agent/kernel": 0,
    "notification": 3,
    "agent/intelligence": 1,
    "security": 2,
    "platform/infrastructure": 3,
    "platform/configuration": 3,
    "platform/services": 3,
    "platform/events": 3,
    "platform/plugins": 3,
    "extensions/capabilities": 4,
    "agent/context": 5,
    "extensions/integrations": 5,
    "extensions/worlds": 5,
    "agent/runtime": 6,
    "interfaces": 7,
    "platform/bootstrap": 8,
}

# 被明确允许的逆流边。每一对都必须能说出"为什么它不是错误"。
BACK_EDGES: dict[tuple[str, str], str] = {
    ("platform/infrastructure", "agent/context"): (
        "observability/metrics.py 从 session 事件派生指标。指标是事实的投影，"
        "不是基础设施反过来依赖上下文；把它挪进 agent/context/session 才算真正消除。"
    ),
    ("interfaces", "platform/bootstrap"): (
        "入口点调用组合根：cli/api/desktop 的 main() 必须知道 Runtime.create 在哪。"
        "这是 main() 模式，不是分层倒置——bootstrap 反向不 import 任何 interface。"
    ),
    ("notification", "interfaces"): (
        "notification/routes.py 是通知域的 HTTP 适配层，复用 interfaces/api 的公共"
        " ApiDeps 依赖袋；通知核心（contracts/service/store/attention/adapters/channels）"
        "不依赖任何入口框架。由 test_notification_core_boundaries 单独守住。"
    ),
    ("platform/events", "platform/infrastructure"): (
        "TASK-04 外部事件触发复用统一触发契约与存储（TriggerRecord / TriggerStatus / "
        "SchedulerStore / UnifiedScheduler 派发契约），避免为事件触发重复实现触发"
        "状态机与幂等机制；两者同属 platform 基础设施层（同 RANK 3），不是跨层逆流。"
    ),
}

# 跨分区规则：agent 只能看 extensions 的「契约」，不能看实现。
# 键 = 分区对，值 = 允许的具体模块前缀；不在前缀里的实现依赖必须在下面登记例外。
PARTITION_RULES: dict[tuple[str, str], tuple[str, ...]] = {
    ("agent", "extensions"): ("universal_agent.extensions.capabilities.contracts",),
}

# 已登记的跨分区实现依赖。每条都要说清"为什么它不该被挪走"。
PARTITION_EXCEPTIONS: dict[tuple[str, str], dict[str, str]] = {
    ("agent", "extensions"): {
        "agent/runtime/agent_loop/loop.py": (
            "import 的是 ToolExecutor——循环的「手」。循环的职责就是"
            "「调模型 → 执行工具 → 回填结果」，把执行器挪去 agent/runtime 会让"
            "extensions/capabilities 反向依赖 runtime。登记为已知张力："
            "严格实现「本体不认识扩展」需要先给 ToolExecutor 提一个 Protocol。"
        ),
    },
}


def coord_of_module(module: str) -> str | None:
    """`universal_agent.agent.context.session.log` -> `agent/context`。未知返回 None。"""
    parts = module.split(".")
    if len(parts) < 3 or parts[0] != ROOT:
        return None
    top, sub = parts[1], parts[2]
    key = f"{top}/{sub}" if top in ("agent", "extensions", "platform") else top
    return key if key in RANK else None


def coord_of(path: Path) -> str | None:
    """`agent/context/session/log.py` -> `agent/context`；扁平分区顶层文件返回分区名。"""
    parts = path.relative_to(SRC).parts
    if len(parts) == 2 and parts[0] in FLAT_PARTITIONS:
        return parts[0]
    if len(parts) < 3:
        return None
    top, sub = parts[0], parts[1]
    key = f"{top}/{sub}" if top in ("agent", "extensions", "platform") else top
    return key if key in RANK else None


def _imported(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        for module in modules:
            coord = coord_of_module(module)
            if coord:
                found.add(coord)
    return found


def _imported_modules(tree: ast.AST) -> set[str]:
    """这个文件 import 了哪些具体模块（用于跨分区规则的细粒度判定）。"""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def _allowed(coord: str) -> set[str]:
    lower = {c for c, rank in RANK.items() if rank < RANK[coord]}
    return lower | {dst for (src, dst) in BACK_EDGES if src == coord}


def violations_in_source(source: str, coord: str) -> list[str]:
    imported = _imported(ast.parse(source)) - {coord}
    return sorted(f"{coord} -> {other}" for other in imported - _allowed(coord))


def collect_edges(root: Path = SRC) -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        coord = coord_of(path)
        if coord is None:
            continue
        for other in _imported(ast.parse(path.read_text(encoding="utf-8"))):
            if other != coord:
                edges.add((coord, other))
    return edges


def collect_violations(root: Path = SRC) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        coord = coord_of(path)
        if coord is None:
            continue
        found.extend(violations_in_source(path.read_text(encoding="utf-8"), coord))
    return found


def _imported_worlds(tree: ast.AST) -> set[str]:
    """这个文件 import 了哪些 world（`universal_agent.extensions.worlds.<name>...`）。"""
    found: set[str] = set()
    for module in _imported_modules(tree):
        parts = module.split(".")
        if len(parts) >= 5 and parts[:3] == [ROOT, "extensions", "worlds"]:
            found.add(parts[3])
    return found


# --------------------------------------------------------------- 真实代码的约束


def test_no_reverse_imports() -> None:
    assert collect_violations() == []


def test_back_edges_are_exactly_the_documented_ones() -> None:
    """逆流边一条都不许悄悄多出来。

    这条比 `test_no_reverse_imports` 更严：它连"被 ALLOWED 放过"的边也数。
    有人要加新的逆流依赖，必须来改 `BACK_EDGES` 并写下理由。
    """
    actual = {(src, dst) for (src, dst) in collect_edges() if RANK[dst] >= RANK[src]}
    assert actual == set(BACK_EDGES), (
        f"未登记的逆流边：{sorted(actual - set(BACK_EDGES))}；"
        f"已登记但代码里不存在：{sorted(set(BACK_EDGES) - actual)}"
    )


def test_kernel_depends_on_nothing() -> None:
    """agent/kernel 是全系统的汇点：import 项目内其他坐标都是设计错误（包内部互引不算）。"""
    offenders: list[str] = []
    for path in sorted((SRC / "agent" / "kernel").rglob("*.py")):
        others = _imported(ast.parse(path.read_text(encoding="utf-8"))) - {"agent/kernel"}
        if others:
            rel = path.relative_to(SRC).as_posix()
            offenders.append(f"{rel} -> {sorted(others)}")
    assert offenders == []


def test_agent_only_touches_extension_contracts() -> None:
    """本体只该看到扩展的契约，不该看到实现。

    `extensions` 是可拔掉的：如果 Agent 循环 import 了某个工具的实现，
    那个工具就不再"可拔"——拔掉它循环就 import 失败。所以这条比 RANK 更严：
    RANK 只要求"扩展在本体下面"，这里要求"只允许 contracts"。
    """
    allowed = PARTITION_RULES[("agent", "extensions")]
    exceptions = PARTITION_EXCEPTIONS[("agent", "extensions")]
    offenders: list[str] = []
    for path in sorted((SRC / "agent").rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in exceptions:
            continue
        for module in _imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
            if module == "universal_agent.extensions" or module.startswith(
                "universal_agent.extensions."
            ):
                if not any(module == p or module.startswith(p + ".") for p in allowed):
                    offenders.append(f"{rel} -> {module}")
    assert offenders == [], (
        f"agent 依赖了扩展的实现：{offenders}。"
        "要么把契约提到 agent/kernel/contracts，要么登记进 PARTITION_EXCEPTIONS。"
    )


def test_agent_may_use_extension_contracts() -> None:
    """扫描器本身也要被测：契约是允许的。"""
    source = "from universal_agent.extensions.capabilities.contracts.types import ToolOutcome\n"
    assert _imported_modules(ast.parse(source)) == {
        "universal_agent.extensions.capabilities.contracts.types"
    }
    prefixes = PARTITION_RULES[("agent", "extensions")]
    assert any(
        "universal_agent.extensions.capabilities.contracts.types".startswith(p) for p in prefixes
    )


def test_worlds_do_not_import_each_other() -> None:
    """worlds 之间禁止互相 import。

    `home` 的状态机被 `mobile` 直接引用之后，改一个字段要问"会不会影响手机"——
    而两个世界唯一的共同点只是"都是被操作的外部系统"。共享的东西应该上浮到
    `extensions/capabilities` / `security` / `agent/kernel`，不能靠横向 import 抄近路。
    """
    root = SRC / "extensions" / "worlds"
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
    source = "from universal_agent.extensions.worlds.home.mock import build_mock_home_tools\n"
    imported = _imported_worlds(ast.parse(source))
    assert imported == {"home"}
    # 站在 mobile 的位置看，这就是一次跨 world 依赖。
    assert [world for world in imported if world != "mobile"] == ["home"]


def test_scanner_detects_deliberate_reverse_import() -> None:
    """扫描器本身也要被测：否则它永远是绿的。"""
    source = "from universal_agent.agent.runtime.agent_loop.loop import Agent\n"

    assert violations_in_source(source, "agent/kernel") == ["agent/kernel -> agent/runtime"]


def test_same_rank_packages_may_not_import_each_other() -> None:
    """同层互不依赖：agent/context、extensions/integrations、extensions/worlds 都停在第 5 层。"""
    source = "from universal_agent.extensions.worlds.web.model import Page\n"

    assert violations_in_source(source, "agent/context") == ["agent/context -> extensions/worlds"]


def test_lower_packages_may_depend_on_models() -> None:
    """security 为了 StrictModel 依赖 agent/intelligence 是允许的（RANK 2 > 1）。"""
    source = "from universal_agent.agent.intelligence.contracts.types import StrictModel\n"

    assert violations_in_source(source, "security") == []


def test_context_may_not_depend_on_runtime() -> None:
    """会话事实层不许反向依赖循环：否则"历史"就变成"循环的产物"。"""
    source = "import universal_agent.agent.runtime.agent_loop.loop\n"

    assert violations_in_source(source, "agent/context") == ["agent/context -> agent/runtime"]


def test_no_relative_imports() -> None:
    """相对导入会让"改包名"从机械替换变成手工活。全项目统一用绝对路径。"""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                offenders.append(f"{path.relative_to(SRC).as_posix()}:{node.lineno}")
    assert offenders == []


# --------------------------------------------------------------- 目录与矩阵自洽


def test_top_level_is_exactly_the_registered_partitions() -> None:
    """顶层只允许 PARTITIONS 里登记的目录。

    一旦有人图省事在顶层建第 6 个区，树就不再表达职责划分，
    而且它会落进 `coord_of` 的 None 分支，被所有规则静默跳过——
    一个新包可以毫无约束地 import 任何东西，而测试全绿。
    """
    actual = {p.name for p in SRC.iterdir() if p.is_dir() and not p.name.startswith("__")}
    assert actual == set(PARTITIONS), (
        f"多出来：{sorted(actual - set(PARTITIONS))}；少了：{sorted(set(PARTITIONS) - actual)}"
    )


def test_rank_matches_reality() -> None:
    """RANK 里写的坐标必须真实存在。"""
    for coord in RANK:
        assert (SRC / coord).is_dir(), f"{coord}/ 不存在"


def test_every_package_has_a_purpose_docstring() -> None:
    """每个包都要有一句"我是干什么的"，占位符不算。

    覆盖到**所有**子包（不只 RANK 里那 15 个）——占位包是架构最诚实的部分：
    它明说"这里还没东西"，比一个假装有实现的空壳好。
    """
    bad: list[str] = []
    for init in sorted(SRC.rglob("__init__.py")):
        rel = init.parent.relative_to(SRC).as_posix()
        doc = (ast.get_docstring(ast.parse(init.read_text(encoding="utf-8"))) or "").strip()
        if not doc:
            bad.append(f"{rel}/__init__.py 没有说明")
        elif doc.startswith("(由搬迁填入)"):
            bad.append(f"{rel}/__init__.py 还是占位符")
    assert bad == []


def test_every_subpackage_is_a_coordinate() -> None:
    """分区下的每个子包都必须在 RANK 里有一个坐标。

    漏登记的子包会被 `coord_of` 判成 None，于是它的 import 一条都不检查——
    这是这套守门最容易出现的假绿。

    `security` 与 `interfaces` 是**扁平分区**：它们的子包（policy / approval /
    api / cli ...）不是一个独立层级，整区共用一个坐标。理由是这两个区的内部
    子包只按"这件事属于谁"切分，彼此之间本来就有依赖（api 要 cli 的会话概念），
    强行给它们排序只会造出假约束。
    """
    missing: list[str] = []
    for part in PARTITIONS:
        if part in FLAT_PARTITIONS:
            continue
        for d in sorted((SRC / part).iterdir()):
            if not d.is_dir() or d.name.startswith("__"):
                continue
            coord = f"{part}/{d.name}"
            if coord not in RANK:
                missing.append(coord)
    assert missing == [], f"这些子包没有依赖坐标：{missing}"


# --------------------------------------------------------------- notification 域边界


def test_notification_core_boundaries() -> None:
    """通知核心不得依赖入口框架、Agent Loop 或 bootstrap 装配实现。

    `routes.py` 是 HTTP 适配层，允许使用 FastAPI；其余模块只允许依赖 kernel /
    model 契约与通知域自身。
    """
    forbidden = (
        "universal_agent.interfaces",
        "universal_agent.agent.runtime",
        "universal_agent.platform.bootstrap",
    )
    offenders: list[str] = []
    for path in sorted((SRC / "notification").rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == "notification/routes.py":
            continue
        for module in _imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
            if any(module == p or module.startswith(p + ".") for p in forbidden):
                offenders.append(f"{rel} -> {module}")
    assert offenders == [], offenders


def test_notification_has_no_legacy_package() -> None:
    """旧通知包不得重新出现：同一业务能力只能有一个物理实现。"""
    legacy = [
        SRC / "platform" / "infrastructure" / "notifications",
        SRC / "interfaces" / "notifications",
    ]
    assert [p.as_posix() for p in legacy if p.exists()] == []
