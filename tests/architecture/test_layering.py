"""分层守门：28 个功能域，用 AST 扫描 import 方向，而不是靠自觉。

R1 重组后不再有"分区"——顶层就是 28 个功能域，每个域一个依赖坐标。
真正的依赖方向编码在 `RANK` 里：数字小的在下，只能被上面依赖。

    kernel        0   不认识任何域：不变式、错误、ID、时钟、事件总线
    model         1   模型接入、路由、提示词
    security      2   这一步能不能做
    tool          3   工具运行时          config         3   配置
    observability 4   副作用与观察
    memory        5   长期记忆            session        6   会话事实
    experience    7   经验沉淀            context        8   上下文装配
    agent         9   智能体循环          skill          9   技能
    attachment    9   附件                orchestration  9   多智能体编排
    task          10  任务驱动            subagent       10  子智能体
    scheduler     11  调度
    event         12  外部事件            heartbeat      12  心跳
    notification  12  通知
    proactive     13  主动运行体系        world          13  外部世界
    integration   13  外部接入            mcp            14  MCP 协议
    voice         14  语音交互：ASR / TTS 引擎适配与语音会话编排
    interfaces    15  HTTP / CLI / 桌面
    bootstrap     16  组合根：唯一知道"这是一个产品"的地方

规则：**只允许指向严格更低 RANK 的域**。同层之间也不行——`tool` 与 `config`
都在第 3 层，它们之间零 import。

逆流边（指向同层或更高层）必须逐条登记在 `BACK_EDGES` 里，并写清唯一理由；
跨域私有 store 访问必须逐条登记在 `STORE_ACCESS` 里。两者都有"精确匹配"测试
钉死：新增一条就红。域级循环用 Tarjan 强连通分量检测：**任何完全由未登记边
构成的循环都直接红**——登记边是循环唯一的合法通道。

另外三条独立不变量单独守着：
- 业务核心（rank < 15）不得依赖入口点（interfaces / bootstrap）；
- `kernel` 是全系统汇点，不认识任何域；
- 旧技术分区（agent/xx、extensions、platform/infrastructure…）不得复活。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "universal_agent"
ROOT = "universal_agent"

# 28 个功能域 -> 一句话职责。顶层只允许这些目录。
DOMAINS: dict[str, str] = {
    "kernel": "全系统汇点：不变式、错误、ID、时钟、事件总线、取消令牌",
    "model": "模型接入：LLM 路由、提示词、token 计费",
    "security": "这一步能不能做：策略、审批、敏感特性",
    "tool": "工具运行时：定义、类型、执行、参数 schema",
    "config": "配置读取与装配参数",
    "observability": "副作用与观察：执行、日志、指标",
    "memory": "长期记忆：条目、检索、去重",
    "session": "会话事实：消息日志、会话存储",
    "experience": "经验沉淀：从会话与记忆中提炼可复用经验",
    "context": "上下文装配：把事实组装成模型可见的上下文",
    "agent": "智能体循环：调模型、执行工具、回填结果",
    "skill": "技能：能力包与技能运行时",
    "attachment": "附件：存储与检索",
    "task": "任务：驱动、作业、验证、记忆渲染",
    "subagent": "子智能体：派生、工具、生命周期",
    "scheduler": "调度：定时任务、提醒、触发引擎",
    "event": "事件子系统：外部事件触发",
    "heartbeat": "心跳：周期性运行",
    "notification": "通知：契约、策略、投递、渠道与业务路由",
    "proactive": "主动运行体系：主动认领与发起",
    "world": "六类被操作的外部系统",
    "integration": "外部服务接入",
    "mcp": "MCP 协议接入",
    "voice": "语音交互：语音识别/合成引擎适配与语音会话编排",
    "orchestration": "多智能体编排：任务台账、结算判定、监督器与看护（与外部 Agent CLI 接入解耦）",
    "agenthub": "外部编码智能体接入：本机 Agent CLI 的发现、外部单聊与多智能体群聊",
    "interfaces": "人和设备从哪里进来：HTTP / CLI / 桌面",
    "bootstrap": "组合根：唯一知道「这是一个产品」的地方",
}

RANK: dict[str, int] = {
    "kernel": 0,
    "model": 1,
    "security": 2,
    "tool": 3,
    "config": 3,
    "observability": 4,
    "memory": 5,
    "session": 6,
    "experience": 7,
    "context": 8,
    "agent": 9,
    "skill": 9,
    "attachment": 9,
    "orchestration": 9,
    "agenthub": 10,
    "task": 10,
    "subagent": 10,
    "scheduler": 11,
    "event": 12,
    "heartbeat": 12,
    "notification": 12,
    "proactive": 13,
    "world": 13,
    "integration": 13,
    "mcp": 14,
    "voice": 14,
    "interfaces": 15,
    "bootstrap": 16,
}

# 被明确允许的逆流边。每一对都必须能说出"为什么它不是错误"。
BACK_EDGES: dict[tuple[str, str], str] = {
    ("context", "task"): (
        "task/memory/render.py 是会话事实的只读投影：context 装配上下文时"
        "借用它的渲染器把任务历史投进上下文，不产生任何写回。"
    ),
    ("agent", "task"): (
        "同上：agent 循环需要把任务历史渲染进模型可见上下文，"
        "只读 task.memory.render，不依赖任务驱动与状态机。"
    ),
    ("memory", "task"): (
        "同上：memory 检索时借 task.memory.render 渲染任务型条目，只读投影，不产生任何写回。"
    ),
    ("task", "notification"): (
        "任务终态链（rounds.py 的 finalize/followup）直接调用通知域公共适配层"
        " emit_task_notice 与 NoticeType 契约：终态补偿通知是任务域的职责语义，"
        "经组合根中转只会让 bootstrap 知道太多任务内部终态细节；通知核心仍不反向"
        "依赖任务域。"
    ),
    ("observability", "session"): (
        "metrics.py 从 session 事件派生指标：指标是事实的投影，"
        "不是可观察性反向依赖会话；把它挪进 session 才算真正消除，"
        "但 metrics 聚合的是全部域的事件，留在 observability 才是归属。"
    ),
    ("notification", "interfaces"): (
        "notification/routes.py 是通知域的 HTTP 适配层，复用 interfaces/api 的公共"
        " ApiDeps 依赖袋；通知核心（contracts/service/store/attention/channels）"
        "不依赖任何入口框架。由 test_notification_core_boundaries 单独守住。"
    ),
    ("interfaces", "bootstrap"): (
        "入口点调用组合根：cli/api/desktop 的 main() 必须知道 Runtime.create 在哪。"
        "这是 main() 模式，不是分层倒置——bootstrap 反向不 import 任何 interface。"
    ),
}

# 跨域私有 store 访问。X 域直接 import Y 域的 store 模块 = 绕过 Y 的公共接口，
# 必须逐条登记。bootstrap 是组合根：装配就是它的职责，整体豁免。
STORE_ACCESS: dict[tuple[str, str], str] = {
    ("event", "scheduler"): (
        "外部事件触发复用统一触发契约与存储（TriggerRecord / SchedulerStore），"
        "避免为事件触发重复实现触发状态机与幂等机制。"
    ),
    ("proactive", "scheduler"): (
        "主动任务与调度触发共享同一张任务表：proactive 认领的就是 scheduler 的"
        "待触发记录，拆开存储只会制造双写。"
    ),
    ("experience", "memory"): (
        "经验沉淀读取记忆条目：经验是记忆的二次提炼，读原始条目比走公共"
        "检索接口少一层为读而设的 DTO。"
    ),
    ("experience", "session"): (
        "经验溯源读取会话记录：origin/hint 要回看会话原文才能定位经验出处。"
    ),
    ("agenthub", "session"): (
        "群聊编排直接读写会话元数据里的参与者与写令牌（SessionMeta.participants / "
        "Participant）：写令牌必须和 participant 同字段原子落盘，拆成公共读接口再写"
        "会出现『已有令牌但任务未建』的中间态。"
    ),
    ("interfaces", "agenthub"): (
        "Agent Hub 管理路由（发现/启用/自定义 CLI）直接读写 agents.json 的 AgentHubStore："
        "store 本身就是对外的管理面，再包一层只会复制它的全部方法。"
    ),
    ("interfaces", "orchestration"): (
        "编排 HTTP 路由与编排报告 CLI 直接读写 orchestration.db 的 OrchestrationStore："
        "任务/派发/门禁的状态迁移都在 store 内完成，接口层只做参数校验与投影，"
        "再包一层只会复制它的全部方法。"
    ),
    ("interfaces", "attachment"): (
        "HTTP 适配层直接流式转发附件存储：附件字节不走 JSON 化的公共接口，"
        "避免为下载接口复制一份内存副本。"
    ),
    ("interfaces", "memory"): (
        "HTTP 层直接查询记忆视图：routes_memory 的分页查询是只读投影，"
        "走公共接口反而要为 API 形状改 memory 的查询签名。"
    ),
}

# 业务核心域禁止依赖入口点时的文件级豁免（路由适配层）。
ENTRYPOINT_GUARD_EXEMPTS: frozenset[str] = frozenset({"notification/routes.py"})

# 顶层允许的散文件（app.py / application.py 的 SPLIT 拆分完成后应从中移除）。
TOP_LEVEL_FILES: frozenset[str] = frozenset({"__init__.py", "__main__.py"})

# 旧技术分区：R1 重组后不得复活。同一业务能力只能有一个物理实现。
LEGACY_PARTITIONS: tuple[str, ...] = (
    "extensions",
    "agent/kernel",
    "agent/intelligence",
    "agent/context",
    "agent/runtime",
    "platform/infrastructure",
    "platform/configuration",
    "platform/events",
    "platform/plugins",
    "platform/bootstrap",
    "platform/infrastructure/notifications",
    "interfaces/notifications",
)


# --------------------------------------------------------------- 扫描器


def domain_of_module(module: str) -> str | None:
    """`universal_agent.session.log` -> `session`。域外模块返回 None。"""
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != ROOT:
        return None
    domain = parts[1]
    return domain if domain in RANK else None


def domain_of(path: Path) -> str | None:
    """`session/store.py` -> `session`；顶层散文件返回 None。"""
    parts = path.relative_to(SRC).parts
    if len(parts) < 2:
        return None
    domain = parts[0]
    return domain if domain in RANK else None


def _imported_modules(tree: ast.AST) -> set[str]:
    """这个文件 import 了哪些具体模块（细粒度判定用）。"""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def _imported(tree: ast.AST) -> set[str]:
    """这个文件 import 了哪些**域**（域内互引不算）。"""
    found: set[str] = set()
    for module in _imported_modules(tree):
        domain = domain_of_module(module)
        if domain:
            found.add(domain)
    return found


def _imported_store_domains(tree: ast.AST) -> set[str]:
    """这个文件触到的**其他域的 store 模块**（`universal_agent.<d>.<...>.store`）。"""
    found: set[str] = set()
    for module in _imported_modules(tree):
        parts = module.split(".")
        if len(parts) < 3 or parts[0] != ROOT or parts[1] not in RANK:
            continue
        if any(seg == "store" for seg in parts[2:]):
            found.add(parts[1])
    return found


def _allowed(domain: str) -> set[str]:
    lower = {d for d, rank in RANK.items() if rank < RANK[domain]}
    return lower | {dst for (src, dst) in BACK_EDGES if src == domain}


def violations_in_source(source: str, domain: str) -> list[str]:
    imported = _imported(ast.parse(source)) - {domain}
    return sorted(f"{domain} -> {other}" for other in imported - _allowed(domain))


def collect_edges(root: Path = SRC) -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        domain = domain_of(path)
        if domain is None:
            continue
        for other in _imported(ast.parse(path.read_text(encoding="utf-8"))):
            if other != domain:
                edges.add((domain, other))
    return edges


def collect_violations(root: Path = SRC) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        domain = domain_of(path)
        if domain is None:
            continue
        found.extend(violations_in_source(path.read_text(encoding="utf-8"), domain))
    return found


def _strongly_connected(nodes: set[str], edges: set[tuple[str, str]]) -> list[set[str]]:
    """Tarjan 强连通分量，返回 size > 1 的分量（即存在域级循环）。"""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for src, dst in sorted(edges):
        adj[src].append(dst)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = 0
    sccs: list[set[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal counter
        index[v] = low[v] = counter
        counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj[v]:
            if w not in index:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: set[str] = set()
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.add(w)
                if w == v:
                    break
            sccs.append(comp)

    for v in sorted(nodes):
        if v not in index:
            strongconnect(v)
    return [c for c in sccs if len(c) > 1]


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


def test_no_unregistered_cycles() -> None:
    """域级循环必须经过至少一条登记边。

    登记边（BACK_EDGES / STORE_ACCESS）是循环唯一的合法通道：把登记边全部
    拿掉之后，剩下的前向图必须无环。Tarjan 会把任何完全由未登记边构成的
    强连通分量直接点名。登记边本身是否真的存在，由各自的精确匹配测试管。
    """
    edges = collect_edges()
    registered = set(BACK_EDGES) | set(STORE_ACCESS)
    forward_only = edges - registered
    nodes = {d for edge in forward_only for d in edge}
    cycles = _strongly_connected(nodes, forward_only)
    assert cycles == [], (
        f"存在完全由未登记边构成的域级循环：{sorted(map(sorted, cycles))}。"
        "要么修掉依赖方向，要么把环上每条边登记并写明理由。"
    )


def test_no_cross_domain_private_store_access() -> None:
    """跨域 store 访问一条都不许悄悄多出来，登记的也不许是僵尸。"""
    actual: dict[tuple[str, str], list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        domain = domain_of(path)
        if domain is None or domain == "bootstrap":  # 组合根装配豁免
            continue
        for other in _imported_store_domains(ast.parse(path.read_text(encoding="utf-8"))):
            if other != domain:
                actual.setdefault((domain, other), []).append(
                    f"{path.relative_to(SRC).as_posix()} -> {other}.store"
                )
    undeclared = {k: v for k, v in actual.items() if k not in STORE_ACCESS}
    zombie = sorted(set(STORE_ACCESS) - set(actual))
    assert not undeclared and not zombie, (
        f"未登记的跨域 store 访问：{undeclared}；已登记但代码里不存在：{zombie}"
    )


def test_business_core_may_not_depend_on_entrypoints() -> None:
    """rank < 15 的所有域不得 import interfaces / bootstrap。

    入口点是树的顶端，业务核心反过来 import 它，"可拔掉的入口"就成了空话。
    唯一豁免是 `notification/routes.py`——HTTP 适配层复用公共依赖袋，
    已在 BACK_EDGES 里单独登记理由。
    """
    entrypoints = ("interfaces", "bootstrap")
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        domain = domain_of(path)
        if domain is None or domain in entrypoints:
            continue
        rel = path.relative_to(SRC).as_posix()
        if rel in ENTRYPOINT_GUARD_EXEMPTS:
            continue
        for module in _imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
            for entry in entrypoints:
                full = f"{ROOT}.{entry}"
                if module == full or module.startswith(full + "."):
                    offenders.append(f"{rel} -> {module}")
    assert offenders == [], (
        f"业务核心依赖了入口点：{offenders}。"
        "要么把共享契约下放到更低层，要么登记文件级豁免并写明理由。"
    )


def test_kernel_depends_on_nothing() -> None:
    """kernel 是全系统的汇点：import 项目内其他域都是设计错误（域内互引不算）。"""
    offenders: list[str] = []
    for path in sorted((SRC / "kernel").rglob("*.py")):
        others = _imported(ast.parse(path.read_text(encoding="utf-8"))) - {"kernel"}
        if others:
            rel = path.relative_to(SRC).as_posix()
            offenders.append(f"{rel} -> {sorted(others)}")
    assert offenders == []


# --------------------------------------------------------------- 目录与矩阵自洽


def test_top_level_is_exactly_the_registered_domains() -> None:
    """顶层目录必须恰好是 RANK 里登记的 28 个域。

    一旦有人图省事在顶层建第 29 个目录，树就不再表达职责划分，而且它会落进
    `domain_of` 的 None 分支，被所有规则静默跳过——一个新包可以毫无约束地
    import 任何东西，而测试全绿。
    """
    actual_dirs = {p.name for p in SRC.iterdir() if p.is_dir() and not p.name.startswith("_")}
    actual_files = {p.name for p in SRC.iterdir() if p.is_file()}
    assert actual_dirs == set(RANK), (
        f"多出来：{sorted(actual_dirs - set(RANK))}；少了：{sorted(set(RANK) - actual_dirs)}"
    )
    stray = actual_files - TOP_LEVEL_FILES
    assert stray == set(), f"顶层出现未登记的散文件：{sorted(stray)}"


def test_legacy_partitions_are_gone() -> None:
    """旧技术分区不得复活：同一业务能力只能有一个物理实现。"""
    alive = [p for p in LEGACY_PARTITIONS if (SRC / p).exists()]
    assert alive == [], f"旧分区目录复活了：{alive}"


def test_no_module_directory_shadowing() -> None:
    """`X.py` 与 `X/` 不得并存：同名目录会遮蔽同名模块。

    Python 的包优先于同名模块——迁移残留的空包会让新模块"看起来存在、
    import 永远失败"。这是 R1 迁移中真实发生过的事故，固化为守门规则。
    """
    bad: list[str] = []
    for init in sorted(SRC.rglob("__init__.py")):
        pkg = init.parent
        sibling = pkg.with_suffix(".py")
        if sibling.exists():
            bad.append(f"{sibling.relative_to(SRC)} 与 {pkg.relative_to(SRC)}/ 并存")
    assert bad == []


def test_every_domain_has_a_purpose_docstring() -> None:
    """每个域的 `__init__.py` 都要有一句"我是干什么的"，占位符不算。"""
    bad: list[str] = []
    for domain in RANK:
        init = SRC / domain / "__init__.py"
        doc = (ast.get_docstring(ast.parse(init.read_text(encoding="utf-8"))) or "").strip()
        if not doc:
            bad.append(f"{domain}/__init__.py 没有说明")
        elif doc.startswith("(由搬迁填入)"):
            bad.append(f"{domain}/__init__.py 还是占位符")
    assert bad == []


def test_no_relative_imports() -> None:
    """相对导入会让"改包名"从机械替换变成手工活。全项目统一用绝对路径。"""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                offenders.append(f"{path.relative_to(SRC).as_posix()}:{node.lineno}")
    assert offenders == []


# --------------------------------------------------------------- notification 域边界


def test_notification_core_boundaries() -> None:
    """通知核心不得依赖入口框架、Agent 循环或 bootstrap 装配实现。

    `routes.py` 是 HTTP 适配层，允许使用 FastAPI；其余模块只允许依赖
    kernel / model 契约与通知域自身。
    """
    forbidden = (
        f"{ROOT}.interfaces",
        f"{ROOT}.agent",
        f"{ROOT}.bootstrap",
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


# --------------------------------------------------------------- 扫描器自测


def test_scanner_detects_deliberate_reverse_import() -> None:
    """扫描器本身也要被测：否则它永远是绿的。"""
    source = "from universal_agent.task.loop import Agent\n"
    assert violations_in_source(source, "kernel") == ["kernel -> task"]


def test_scanner_recognizes_registered_back_edge() -> None:
    """登记过的逆流边要真的被放行，否则 BACK_EDGES 只是装饰。"""
    source = "from universal_agent.task.memory.render import render_task_history\n"
    assert violations_in_source(source, "context") == []


def test_same_rank_domains_may_not_import_each_other() -> None:
    """同层互不依赖：tool 与 config 都停在第 3 层，之间零 import。"""
    source = "from universal_agent.config.loader import load\n"
    assert violations_in_source(source, "tool") == ["tool -> config"]


def test_lower_domains_may_depend_on_models() -> None:
    """security 为了 StrictModel 依赖 model 是允许的（RANK 2 > 1）。"""
    source = "from universal_agent.model.types import StrictModel\n"
    assert violations_in_source(source, "security") == []


def test_store_scanner_ignores_same_domain_and_bootstrap() -> None:
    """store 扫描器：域内访问与组合根装配都不算跨域。"""
    same = "from universal_agent.scheduler.store import SchedulerStore\n"
    assert _imported_store_domains(ast.parse(same)) == {"scheduler"}
    root_wiring = "from universal_agent.memory.store import MemoryStore\n"
    assert _imported_store_domains(ast.parse(root_wiring)) == {"memory"}
