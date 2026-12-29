"""Memory：跨会话的长期笔记。

三个刻意的取舍：

1. **文件是唯一事实**（JSONL，追加写）。没有向量库：V1 的检索是关键词打分，
   这能在几百条笔记上给出可解释的结果；引入 embedding 会带来"为什么它没检索到"的
   不可解释性，而那时还没有评估手段。
2. **写入是显式的**。模型必须调 `memory_write`，Runtime 不会偷偷把对话存成记忆——
   自动记忆的失败模式是"记住了错误的东西，且永远在上下文里"。
3. **注入有上限**。每次只注入最相关的几条。记忆无限增长会把上下文预算吃光，
   而这个代价是静默的（表现为"模型开始忘事"）。

改与删落成**操作日志折叠**（`MemoryOp`）：文件仍然只追加，加载时按顺序回放出当前状态。
代价是文件会变长（墓碑留着），换来的是"改/删"不必重写文件——重写一旦在写到一半时崩，
丢的不是一次修改而是整份记忆。

折叠是**单向**的：一条记录一旦被遗忘或被替代，就进入 `retired`，后面再出现它的
`update` 行一律跳过。没有这条规则，"退役"只是"当前看不见"，一行顺序错乱的旧日志
就能把用户明确删掉的东西重新塞回 prompt——而那是这个系统里最不能出错的方向。
"""

from __future__ import annotations

import logging
import platform
import re
import secrets
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from pydantic import ConfigDict, Field

from universal_agent.memory.scope import (
    WORKSPACE_SCOPE,
    MemoryScope,
    normalize_scope,
)
from universal_agent.model.prompt import (
    ContextSource,
    SourceBlock,
)
from universal_agent.model.types import StrictModel
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_ASCII_TOKEN = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
# 中文的最小切分单位。2 = 二元组：见 `tokenize`。
_CJK_GRAM = 2

_LOGGER = logging.getLogger(__name__)

# 记忆的四种身份。这不是标签的同义词：`tags` 是自由检索用的关键词，`kind` 决定
# **注入策略**——规则与偏好不参与检索打分、按写入顺序全量注入，事实与经历参与检索。
# 把它们混在一起用 tags 表达，会让"别动 D 盘备份"这条规矩和"部署用 uvicorn"享受
# 同样的竞争条件，而前者的价值恰恰与查询词的字面重合度无关。
#
# `experience` 与 `fact` 虽然都是 `inject="search"`，检索入口却必须分开：
# 事实是"已知为真"，经历是"试过、可能对也可能过时"，混在一个结果列表里，
# 模型没有依据区分该信到几分。
MemoryKind = Literal["fact", "rule", "preference", "experience"]


@dataclass(frozen=True, slots=True)
class MemoryKindPolicy:
    """一类记忆的归属：默认落在哪个作用域、怎么进 prompt。

    `inject` 只有两种取值，它描述的是**路由**而不是预算：
    `always` 走全量注入（规则、偏好），`search` 只在检索命中时才进 prompt（事实）。
    预算在 `RULE_BUDGET_CHARS` / `PREFERENCE_BUDGET_CHARS` / `FACT_BUDGET_CHARS`，
    与这里分开——"认不认得出它"和"放不放得下它"是两件事。
    """

    scope: str
    inject: Literal["always", "search"]


# 这张表是**唯一**的归属定义：`remember()` 的默认 scope 从它取，工具侧的
# `WriteArgs` 没有任何 scope 参数，于是"一条新记忆落在哪"完全由服务端这张表决定，
# 模型连表达偏好的机会都没有。
#
# 三种目前都落 `workspace`，但那是**当前**的选择而不是 kind 的属性：`preference`
# 将来若有了真正的用户身份，改的是这一格，而不是散落在调用点的默认值。
MEMORY_KINDS: dict[str, MemoryKindPolicy] = {
    "rule": MemoryKindPolicy(scope=WORKSPACE_SCOPE, inject="always"),
    "preference": MemoryKindPolicy(scope=WORKSPACE_SCOPE, inject="always"),
    "fact": MemoryKindPolicy(scope=WORKSPACE_SCOPE, inject="search"),
    # 经历与事实一样走检索，差别在三处：独立的检索入口、独立的生命周期（候选/确认/否决）、
    # 以及 `applies_to` 的硬过滤。`inject="search"` 在这里还有一个额外含义——
    # `MemorySource` 三段各自写死了自己的 kind，所以它连"被误注入"的机会都没有。
    "experience": MemoryKindPolicy(scope=WORKSPACE_SCOPE, inject="search"),
}

# 记录的来源。目前只作审计字段：不参与检索、不参与注入、不参与权限。
# 现在就让它影响行为，会逼出一套没人验证过的策略——"用户手写的优先"听起来对，
# 但用户手写的也可能是一年前的错误事实。
MEMORY_SOURCES = ("agent", "user", "system")


def normalize_source(raw: str) -> str:
    value = (raw or "").strip() or "agent"
    if value not in MEMORY_SOURCES:
        raise ValueError(f"unknown memory source: {raw!r}")
    return value


class MemoryNotFound(KeyError):
    """id 从未存在过。继承 `KeyError` 是既有契约：`memory_update` 靠它翻成"找不到"。"""


class MemoryInactive(MemoryNotFound):
    """id 曾经存在，但已被遗忘或被替代。

    继承 `MemoryNotFound`（因而也是 `KeyError`）：对"改/删一条不存在的记忆"这件事，
    上层本来就该给同一个结论。区分开来只是为了给模型一句更准确的话，而不是为了让
    它多一条能走的路径。
    """


class MemoryForbidden(Exception):
    """记录存在，但不在本次调用的 `scopes` 里。

    刻意**不**继承 `KeyError`：工具里现成的 `except KeyError: return "memory not
    found"` 会把它悄悄吞成"不存在"，于是越权被伪装成一个不存在的 bug。让它独立，
    任何漏处理都会显式炸出来。
    """


class MemoryScopeMismatch(ValueError):
    """要替代的记录与新记录不在同一个 scope。第一版只允许同 scope 替代。"""


class MemoryBudgetError(ValueError):
    """写入或更新会超出注入预算。

    `reason` 区分"规则总预算已满"（`"rule"`）与"偏好单条太长"（`"preference"`）；
    所有入口共用同一套判定，只需把 `str(exc)` 交给调用方即可。
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# ————————————————————————— 经历（experience） —————————————————————————
#
# 为什么这些字段挂在 `MemoryRecord.experience` 上而不是另开一张表：一条经历首先
# 是一条记忆——它和事实共享 id、文本、scope、写入时间、退役语义。把它们拆成两套存储，
# "改一条记忆"和"改一条经历"就会有两份实现、两个回放器、两条越权路径。
#
# 为什么不塞进 `tags`（`exp:confirmed` 这类标记）：标签是自由检索词，`search` 会
# 把它算进词面重合度；更关键的是适用条件必须能**机器判定**（见 `AppliesTo`），
# 而字符串标签只能被人读懂。

ExperienceType = Literal["solution", "procedure", "pitfall"]
ExperienceStatus = Literal["candidate", "confirmed", "rejected"]


class AppliesTo(StrictModel):
    """机器可过滤的适用范围。空集合一律表示"不限"，而不是"什么都不适用"。

    留这四个维度不是预留，是因为它们各自对应一类真实的"同一条经验在这里对、
    在那里错"：换工具（`adb` 换成 `scrcpy`）、换执行环境（手机 vs 桌面）、
    换系统（`shutdown /s` 在 Linux 上不存在）、换项目（路径前缀根本不在这个仓库）。

    取值一律小写、去空白，由 `norm_list` 归一。`paths` 是**工作区相对**前缀：
    存绝对路径等于把本机目录结构写进记忆文件，而且换机器就全失效。
    """

    tools: tuple[str, ...] = ()
    worlds: tuple[str, ...] = ()
    os: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()


class Origin(StrictModel):
    """证据出处：哪次会话的哪几个事件。

    `session_id` **不由模型提供**，由 `write` handler 从 `ToolContext` 取——
    模型可以编一个不存在的会话 id，但它编不出"当前这个会话"。
    `seqs` 是模型指认的事件序号，服务端校验它们真实存在且类型吻合（E1）。

    **刻意没有 `verified` 之类的字段**：验证是一次动作，不是一个状态。存一个布尔值，
    旧记录读出来就会带一个"没验证过"的默认值，而它看起来与"验证过"只差一个真值——
    于是迟早有人把它当事实读。出处的可信度由"谁能写它"保证（只有校验过的路径能写），
    不由一个可以被随便赋值的字段保证。
    """

    session_id: str
    seqs: tuple[int, ...] = ()
    turn: int | None = None


class OriginVerifier(Protocol):
    """来源校验端口。

    为什么是 Protocol 而不是直接依赖 `experience.origin`：记忆的存储不该知道会话事实
    长什么样。这条边一旦反过来，`store.py` 就会 import 会话层，而"写入记忆"从此需要
    一份可读的事件日志——单测、迁移、离线修复全都会被拖上。

    实现方（`experience/origin.py`）返回**已经构造好的** `Origin` 元组：记忆层拿到的
    就是可以直接落盘的东西，它无从判断也不需要判断来源真假。校验不通过时实现方抛
    `ValueError`（`OriginRejected` 是它的子类），handler 现有的 `except ValueError`
    就把它翻成一条工具失败——不需要在记忆层多认一个异常类型。
    """

    async def __call__(
        self, *, session_id: str, seqs: tuple[int, ...], turn: int | None
    ) -> tuple[Origin, ...]: ...


class EvidenceVerifier(Protocol):
    """证据引用校验端口：那句"原文"到底在不在被引用的事件里。

    与 `OriginVerifier` 分成两个端口而不是塞进一个回调，因为它们是两件事：
    前者回答"这条出处能不能落盘"，后者回答"这条结论有没有原文支撑"。合成一个的
    后果是签名里多一个只有一半调用者会用的参数，而忘传时的表现是"静默不校验"。

    实现方抛 `ValueError` 表示引用不成立（`EvidenceRejected` 是它的子类），
    handler 现有的 `except ValueError` 就翻成一条工具失败。
    """

    async def __call__(self, *, session_id: str, seqs: tuple[int, ...], quote: str) -> None: ...


class Evidence(StrictModel):
    """证据统计。**不是一个 0~1 的置信度**。

    一个小数既没有对应的事实，也没有校准的手段：0.7 和 0.8 的区别凭什么？
    能数出来的只有两个整数——按这条经验做成功了几次、失败了几次。它们能被人复核，
    也能在两条经历冲突时并排比较。
    """

    successes: int = 0
    failures: int = 0


class ExperienceMeta(StrictModel):
    """一条经历的元数据。挂在 `MemoryRecord.experience` 上，其他 kind 为 `None`。

    `status` 的迁移规则写在 `MemoryStore.confirm_experience` / `reject_experience`
    里，是**服务端**的唯一权威：`remember()` 无论如何都把新记录的 status 压成
    `candidate`，所以"创建一条已确认的经历"这条路径在代码里不存在。
    """

    type: ExperienceType
    status: ExperienceStatus = "candidate"
    # 自然语言适用条件。与 `applies_to` 分工：后者能机器过滤，前者给模型读。
    # 两者都要有——只有机器条件时模型不知道该在什么情形下用，只有自然语言时过滤不了。
    conditions: tuple[str, ...] = ()
    applies_to: AppliesTo = Field(default_factory=AppliesTo)
    origin: tuple[Origin, ...] = ()
    evidence: Evidence = Field(default_factory=Evidence)
    # 下面两个字段是"观察 / 推断"分离的落点。默认空串让加字段之前的记录不必迁移，
    # 也让"这条经验没有附引用"这件事在数据上读得出来——而不是伪装成"引用为空"。
    #
    # `observed` 是**逐字摘录**（写入时由 EvidenceVerifier 核对过）；`inference` 是
    # 由观察推出、但没有被原文直接证明的部分。展示侧必须给后者带"推断（未验证）"，
    # 否则它迟早被当成观察事实读。
    observed: str = ""
    inference: str = ""
    updated_at: datetime | None = None


def norm_list(raw: str | Collection[str]) -> tuple[str, ...]:
    """把逗号分隔串或集合归一成小写去重的元组，空项丢弃。

    逗号是给模型看的入参格式（与 `tags` 一致），集合是内部传参用的形态。
    归一放在这里而不是各工具里：四个字段各写一遍，迟早有一个忘了 `lower()`，
    于是 `Windows` 和 `windows` 变成两个条件，过滤时谁也不命中。
    """
    items = raw.split(",") if isinstance(raw, str) else raw
    seen: list[str] = []
    for item in items:
        value = item.strip().lower()
        if value and value not in seen:
            seen.append(value)
    return tuple(seen)


# `AppliesTo` 四个维度的中文名。给工具输出用：模型看到"范围未校验：系统"比看到
# "unverified: os" 更容易判断这条经验该不该信。
_APPLIES_LABELS: dict[str, str] = {
    "tools": "工具",
    "worlds": "环境",
    "os": "系统",
    "paths": "路径",
}


def current_os() -> str:
    """本机系统的 `AppliesTo.os` 取值（小写，与 `norm_list` 同一套写法）。

    用 `platform.system()` 而不是 `sys.platform`：记忆里存的是 "windows"/"linux"/
    "darwin"，与 `ExperienceWriteArgs.os` 的说明逐字一致，人也能直接读懂。
    取不到就返回 "unknown"——那会让所有带 `os` 条件的经验都判为不匹配，而"不匹配"
    在检索侧是"不返回"，比"全都返回"保守。
    """
    return platform.system().strip().lower() or "unknown"


def _path_prefix_hit(recorded: str, given: str) -> bool:
    """两个路径前缀是否指向同一片区域。任一方是另一方的前缀即算命中。

    双向都要判：记录里存 "src"，调用方给 "src/agent/loop.py" 要命中（记录更粗）；
    记录里存 "src/agent"，调用方只给 "src" 也要命中（调用方更粗）——只判单向的话，
    用户说"我要改 src 下的东西"就永远看不到那条针对 src/agent 的经验。
    反斜杠归一成斜杠：Windows 上写出来的路径不该因为分隔符不同而失效。
    """
    left = recorded.strip().replace("\\", "/").strip("/")
    right = given.strip().replace("\\", "/").strip("/")
    if not left or not right:
        return False
    return left == right or right.startswith(left + "/") or left.startswith(right + "/")


def applies_to_gap(
    applies: AppliesTo, requested: dict[str, Collection[str]]
) -> tuple[bool, tuple[str, ...]]:
    """`applies_to` 与本次调用给出的范围对得上吗；哪些维度没校验成。

    返回 `(是否适用, 未能校验的维度标签)`。三条规则：

    1. 记录上这一维是空集合 = 不限，永远适用（`AppliesTo` 的既有语义）。
    2. 记录上有值、调用**没给** = 不据此判定适用，而是列进"未校验"。凭空假设匹配
       成功，等于告诉模型"这条经验适用于当前情形"，而它其实只对了一半——所以
       这条经验仍然返回，但输出里必须写明哪一维没核对过。
    3. 记录上有值、调用也给了、且不相交 = 不适用，整条排除。

    `paths` 用前缀语义而不是集合相等，见 `_path_prefix_hit`。其余三维是枚举值，
    相等即命中。
    """
    unverified: list[str] = []
    for dim, label in _APPLIES_LABELS.items():
        recorded = norm_list(getattr(applies, dim))
        given = norm_list(requested.get(dim, ()))
        if not recorded:
            continue
        if not given:
            unverified.append(label)
            continue
        if dim == "paths":
            hit = any(_path_prefix_hit(left, right) for left in recorded for right in given)
        else:
            hit = bool(set(recorded) & set(given))
        if not hit:
            return False, ()
    return True, tuple(unverified)


class MemoryRecord(StrictModel):
    id: str
    text: str
    tags: tuple[str, ...] = ()
    created: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # 默认 `fact` 是兼容契约：加这个字段之前写下的记录全部是事实，
    # 默认值让它们不必迁移就能按原语义读出来。
    kind: MemoryKind = "fact"
    # 下面三个字段是阶段 1 加的，一律**追加在末尾**：新键不影响 `head -1` / `grep`
    # 看到的前五列，旧文件也不必迁移。
    #
    # `scope` 默认 `workspace`：加这个字段之前，记忆文件就放在工作区里，"属于当前
    # 工作区"是对旧数据唯一正确的解释。`source` 默认 `agent`：旧记录全部由
    # `memory_write` 工具写入。
    scope: str = WORKSPACE_SCOPE
    source: str = "agent"
    # 这条记录替代了谁。反向指针（"我被谁替代了"）**不存**：它要第二次写入，
    # 且两次写之间可能崩，于是漂移。反查 `supersedes == id` 就够了，n 只有几十。
    supersedes: str | None = None
    # 经历的元数据。`None` = 这条记录不是经历（规则/偏好/事实全是 None）。
    # 默认值让加这个字段之前写下的行不必迁移就能按原语义读出来。
    experience: ExperienceMeta | None = None


class MemoryOp(StrictModel):
    """一行操作日志。文件里存的是事件，`MemoryRecord` 是折叠出来的当前状态。

    `op` 有默认值 `"put"`：`MemoryOp` 之前写下的行没有这个字段，它们就是 put。
    给它默认值而不是"缺字段就特殊处理"，是因为兼容要在**解析层**解决——
    否则每个读文件的地方都得再记一次这条历史。

    `text`/`tags` 有默认值，是为了让墓碑行（`forget`）不必携带已经被丢弃的内容。
    `created` 对 put/update 而言是**记忆的**创建时间而不是事件时间：
    折叠要能还原出与写入时一模一样的记录，否则 reload 一次 `created` 就漂了。

    **唯一一个放宽了未知字段的模型**。`StrictModel` 的立场是"多余字段说明适配器
    写错了"，但这一行的契约不是"适配器给我的数据"，而是"磁盘上的历史"：多一个
    键只意味着这条记录来自更晚的版本，正确响应是尽量读出来。而 `_load` 对
    `ValueError` 是 `continue`——保持 forbid 会让新文件被旧代码静默丢掉整行，
    回滚一次就"记忆变少了"，且没有一条日志。
    """

    model_config = ConfigDict(extra="ignore")

    op: Literal["put", "update", "forget"] = "put"
    id: str
    text: str = ""
    tags: tuple[str, ...] = ()
    created: datetime
    kind: MemoryKind = "fact"
    scope: str = WORKSPACE_SCOPE
    source: str = "agent"
    supersedes: str | None = None
    # 经历的元数据。加在**末尾**：`head -1` / `grep` 看到的前几列位置不变，
    # 旧文件也不必迁移（缺字段读成 None）。非经历记录写盘时是 `"experience":null`，
    # 与 `supersedes` 的既有形态一致，旧代码读到它只会当成一个未知键忽略。
    experience: ExperienceMeta | None = None


def tokenize(text: str) -> list[str]:
    """英文按词、中文按**二元组**。

    V1 是"中文按字"（`[\\u4e00-\\u9fff]` 单个字符）。那样做的直接后果是**任何中文
    查询都能撞上任何中文记忆**：一段二十字的用户消息里必然有"的/是/个/在"，而记忆
    里也有，于是 `overlap >= 1` 恒成立，检索退化成"按时间取最近 N 条"——实测中
    「帮我把今天下午的会议纪要整理成邮件发出去」与「aaaaaaaa」返回的是同一批记录。

    二元组（"部署""署方""方式"）把区分度抬到词一级，又不需要分词词典：词边界上的
    一个假词（"署方"）不会同时出现在两段无关文本里，所以它只增加噪声、不制造假命中。
    单字的连续片段直接丢掉——一个"的"字命中不代表任何相关性。

    为什么不是三元组：中文词长以二字为主，"部署""缓存""端口"都是二元；三元会把
    "部署用 uvicorn"里的"部署用"当成一个不可拆的单元，反而降低召回。
    """
    lowered = text.lower()
    tokens = _ASCII_TOKEN.findall(lowered)
    for run in _CJK_RUN.findall(lowered):
        if len(run) < _CJK_GRAM:
            continue
        tokens.extend(run[i : i + _CJK_GRAM] for i in range(len(run) - _CJK_GRAM + 1))
    return tokens


# 绝对相关性闸门：查询词至少命中几个才算"相关"。
#
# 只靠"重合度 > 0"是不够的——那正是 V1 的病。但只靠一个固定数字也不够：查询越长，
# 撞上一个高频二元组（"这个""我们""可以"）的概率越高，而那种命中不携带信息。
# 所以下限随查询长度分档抬升，而不是按"重合率"卡：长查询里一个真正相关的短事实
# （"备份怎么做" vs "备份用 robocopy 增量同步"）重合率只有 1/4，按比率卡会把它判死。
#
# 分档点在 6 而不是 5：五个词的查询里往往只有一个实词（"再帮我看看 D 盘"），
# 要求两个命中等于要求它把填充词也命中，而"盘"在记录里是以"盘的"这个二元组出现的，
# 按二元组永远对不上。宁可让五个词的查询宽松一点——它的候选集本来也小。
_SEARCH_MIN_OVERLAP: tuple[tuple[int, int], ...] = ((6, 2), (10, 3))


# P1-2：受控同义词表。只覆盖"用户换一种说法问同一件事"的高频改写，不做通用同义词
# 词典、不接向量模型——那会把检索层的确定性换成不可归因的相似度。新增词条必须有
# 明确的一对一语义，且只在**查询侧**扩展，记录正文不被改写。
_QUERY_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("连不上", "连接失败 断开 无法连接"),
    ("连上", "连接 恢复"),
    ("外设", "设备 串口 USB"),
    ("怎么弄", "如何处理 方法"),
    ("不好使", "失败 不可用 异常"),
    ("用不了", "失败 不可用 异常"),
)


def expand_query(text: str) -> str:
    """把常见口语改写展开成同义说法，保留原词（原词命中仍参与打分加权）。"""
    expanded = text
    for phrase, synonyms in _QUERY_SYNONYMS:
        if phrase in expanded:
            expanded = expanded.replace(phrase, f"{phrase} {synonyms}")
    return expanded


def min_overlap(tokens: int) -> int:
    """查询有 `tokens` 个词时，至少命中几个才算相关。

    1~5 个词：1 个。查询本身就很短，再要求两个等于要求"整句都命中"。
    6~9 个词：2 个。
    10 个词以上：3 个——长句里的填充词（"帮我""一下""这个"）必须被数量抵消掉。
    """
    required = 1
    for floor, need in _SEARCH_MIN_OVERLAP:
        if tokens >= floor:
            required = need
    return required


def searchable_text(record: MemoryRecord) -> str:
    """一条记录参与词面匹配的全部文本。

    经历把 `conditions` 也算进来：适用条件是"什么时候该用这条经验"的自然语言描述，
    而它常常比正文更贴近用户当下的问法（正文写"先建再取"，条件写"目标文件不存在时"）。
    标签同理——它本来就是给检索用的关键词。
    """
    parts = [record.text, " ".join(record.tags)]
    if record.experience is not None:
        parts.append(" ".join(record.experience.conditions))
    return " ".join(part for part in parts if part)


class MemoryStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._records: list[MemoryRecord] = []
        # 曾存在、当前无效的 id。遗忘与被替代都落在这里，单调增长（只有 put 能清）。
        # 它和 `_records` 必须由同一批方法维护：只更新一半，就会出现"这个进程看不见、
        # 重启后看得见"这种最难查的分歧。
        self._retired: set[str] = set()
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists():
            return
        # 折叠而不是 append：同一 id 可以出现多次（put 之后 update），最后一次生效。
        # dict 的插入顺序就是首次出现的顺序，update 覆盖已有键不会把它挪到末尾——
        # `recent()` 依赖这个顺序，否则改一条记忆就会把它顶到"最新"。
        folded: dict[str, MemoryRecord] = {}
        retired: set[str] = set()
        for line in self._path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            try:
                op = MemoryOp.model_validate_json(line)
            except ValueError:
                # 单行损坏不影响其余记忆：记忆是辅助信息，不该阻断主流程。
                continue
            if op.op == "forget":
                folded.pop(op.id, None)
                retired.add(op.id)
                continue
            if op.op == "update" and op.id in retired:
                # 退役之后的孤儿 update：拒绝复活。这一行可能来自顺序错乱的旧日志，
                # 也可能来自一次写到一半的会话；无论来源，用户已经明确不要它了。
                continue
            record = MemoryRecord(
                id=op.id,
                text=op.text,
                tags=op.tags,
                created=op.created,
                kind=op.kind,
                scope=op.scope,
                source=op.source,
                supersedes=op.supersedes,
                experience=op.experience,
            )
            if record.supersedes and record.supersedes != record.id:
                # 先退役目标，再落自己：两步都是 pop/add，与 forget 的顺序无关。
                folded.pop(record.supersedes, None)
                retired.add(record.supersedes)
            folded[op.id] = record
            # `put` 是权威赋值：允许把某个 id 从退役状态里捞回来。这是**唯一**的复活
            # 通道，而运行时用不上它（id 是随机新生的）——它存在只是为了让人手工追加
            # 一行 put 就能恢复。反过来让 put 也输给 retired，一次真实的 id 碰撞就会
            # 让 `remember()` 写成功、重启后消失。
            retired.discard(op.id)
        self._records = list(folded.values())
        self._retired = retired

    def _append(self, op: MemoryOp) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        before = self._path.stat().st_size if self._path.exists() else 0
        separator = ""
        if before:
            with self._path.open("rb") as handle:
                handle.seek(-1, 2)
                if handle.read(1) != b"\n":
                    separator = "\n"
        try:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(separator + op.model_dump_json() + "\n")
        except OSError:
            # 半行 JSON 的危害不止"这条丢了"：下一次追加会直接接在半行后面，于是
            # **下一条**也变成非法行一起丢。截回写入前的字节数，把损失压成一条。
            self._rollback(before)
            raise

    def _rollback(self, size: int) -> None:
        """尽力把文件截回 `size`。失败只记日志：调用方要抛的仍是原始的写错误。"""
        try:
            with self._path.open("r+b") as handle:
                handle.truncate(size)
        except OSError:
            _LOGGER.warning("memory rollback failed; tail may be corrupt: %s", self._path)

    def _index_of(self, memory_id: str, scopes: Collection[str] | None) -> int:
        """定位一条**可操作**的记录。改与删的唯一闸门。

        三类结果刻意分开：命中且可见 → 下标；命中但越权 → `MemoryForbidden`；
        没命中 → `MemoryInactive`（曾存在）或 `MemoryNotFound`（从未存在）。
        顺序不能换——先查活动记录才有"命中"可谈，命中后立刻查可见性，否则
        "知道 id 就能跨 scope 改删"就成了默认行为。
        """
        for index, record in enumerate(self._records):
            if record.id == memory_id:
                if scopes is not None and record.scope not in scopes:
                    raise MemoryForbidden(memory_id)
                return index
        if memory_id in self._retired:
            raise MemoryInactive(memory_id)
        raise MemoryNotFound(memory_id)

    def _fresh_id(self) -> str:
        """生成一个本文件里**从未出现过**的 id（活动集合与退役集合都避开）。

        4 字节（`token_hex(4)`）在几千条记录上碰撞概率可以忽略，但"可以忽略"不是
        "不会发生"，而两种撞法的后果都不该靠概率：
        撞上一条**活着**的记录，回放层会把它覆盖掉——没有任何报错，用户只是某天发现
        某条记忆的内容悄悄变了；撞上一条**退役**的记录，等于把用户明确删掉的东西
        顶回来。两件都发生在最不该出错的地方，所以这里显式避开。
        """
        for _ in range(8):
            candidate = f"m_{secrets.token_hex(4)}"
            if candidate not in self._retired and all(
                record.id != candidate for record in self._records
            ):
                return candidate
        # 8 次全撞（32 位空间里的生日悖论要几十万条才会到这个量级）：直接加宽，
        # 而不是在这里抛异常——写一条笔记不该因为概率失败。
        return f"m_{secrets.token_hex(16)}"

    def _retire(self, memory_id: str) -> None:
        """把一条记录移出活动集合并打上退役标记。

        只 `del` 不插回：`recent()` 依赖 list/dict 的插入序，一次"删了再插"就会把
        老记录顶到"最新"。
        """
        self._retired.add(memory_id)
        for index, record in enumerate(self._records):
            if record.id == memory_id:
                del self._records[index]
                return

    @staticmethod
    def _make_candidate(
        kind: MemoryKind, experience: ExperienceMeta | None
    ) -> ExperienceMeta | None:
        """把外部传入的经历元数据压成候选，或对非经历记录拒绝它。

        `status` 在这里被**强制改写**，与 scope 的处理同一思路：调用方连表达
        "我要创建一条已确认的经历"的机会都不该有。`updated_at` 同时刷新——
        创建也是一次更新，留空会让审核列表排不出先后。
        """
        if kind != "experience":
            if experience is not None:
                raise ValueError(
                    f"experience metadata is only allowed on kind='experience', not {kind!r}"
                )
            return None
        if experience is None:
            raise ValueError(
                "kind='experience' requires experience metadata (type/applies_to/origin)"
            )
        return experience.model_copy(
            update={"status": "candidate", "updated_at": datetime.now(UTC)}
        )

    def remember(
        self,
        text: str,
        tags: tuple[str, ...] = (),
        *,
        kind: MemoryKind = "fact",
        scope: str | None = None,
        source: str = "agent",
        supersedes: str | None = None,
        scopes: Collection[str] | None = None,
        experience: ExperienceMeta | None = None,
    ) -> MemoryRecord:
        record_text = text.strip()
        if not record_text:
            raise ValueError("memory text must not be empty")
        # `scope=None` 表示"按这一类的归属走"（见 `MEMORY_KINDS`）。默认值不能写成
        # `WORKSPACE_SCOPE`：那样"改偏好的默认作用域"就得改函数签名，而签名的默认值
        # 是调用方看得见、却改不动的东西。
        policy = MEMORY_KINDS.get(kind)
        if policy is None:
            raise ValueError(
                f"unknown memory kind: {kind!r}; known: {', '.join(sorted(MEMORY_KINDS))}"
            )
        record_scope = normalize_scope(scope if scope is not None else policy.scope)
        record_source = normalize_source(source)
        record_experience = self._make_candidate(kind, experience)

        # 替代的三个条件（活动 / 可见 / 同 scope）必须在**落盘之前**判完。
        # 放到后面就会出现"文件里已经躺着一行指向越权目标的 put"——回放层无法拒绝
        # 它（回放是全域的），越权于是被永久固化进日志。
        target: MemoryRecord | None = None
        if supersedes:
            target = self._records[self._index_of(supersedes, scopes)]
            if target.scope != record_scope:
                raise MemoryScopeMismatch(
                    f"cannot supersede {supersedes}: "
                    f"target scope {target.scope!r} differs from {record_scope!r}"
                )

        record = MemoryRecord(
            id=self._fresh_id(),
            text=record_text,
            tags=tags,
            kind=kind,
            scope=record_scope,
            source=record_source,
            supersedes=target.id if target is not None else None,
            experience=record_experience,
        )
        # 先落盘，再动内存：文件写失败时内存必须一点没变，否则"这次记下了"是假的，
        # 而下次启动会诚实地告诉模型它没记下。
        self._append(
            MemoryOp(
                op="put",
                id=record.id,
                text=record.text,
                tags=record.tags,
                created=record.created,
                kind=record.kind,
                scope=record.scope,
                source=record.source,
                supersedes=record.supersedes,
                experience=record.experience,
            )
        )
        self._records.append(record)
        if target is not None:
            self._retire(target.id)
        return record

    def update(
        self,
        memory_id: str,
        text: str | None = None,
        tags: tuple[str, ...] | None = None,
        *,
        kind: MemoryKind | None = None,
        scopes: Collection[str] | None = None,
    ) -> MemoryRecord:
        """改一条已存在的记忆。`created` 保持不变：改的是内容，不是"何时记下的"。"""
        if text is None and tags is None and kind is None:
            raise ValueError("nothing to update")
        index = self._index_of(memory_id, scopes)
        current = self._records[index]
        new_text = current.text if text is None else text.strip()
        if not new_text:
            raise ValueError("memory text must not be empty")
        new_kind = current.kind if kind is None else kind
        if new_kind != current.kind and (
            current.experience is not None or new_kind == "experience"
        ):
            # 类别不是标签：它决定注入策略，也决定"要不要元数据"。允许互转会造出
            # 两种坏记录——有元数据的 fact（元数据永远没人读）和没有元数据的
            # experience（`confirm_experience` 当场炸）。改类别请新建一条。
            raise ValueError(
                "cannot change the kind of an experience record; write a new record instead"
            )
        updated = MemoryRecord(
            id=current.id,
            text=new_text,
            tags=current.tags if tags is None else tags,
            created=current.created,
            kind=new_kind,
            scope=current.scope,
            source=current.source,
            supersedes=current.supersedes,
            experience=current.experience,
        )
        # 落盘行带上的是**记录**的 created 而非此刻：折叠要能还原出同一个对象。
        self._append(
            MemoryOp(
                op="update",
                id=updated.id,
                text=updated.text,
                tags=updated.tags,
                created=updated.created,
                kind=updated.kind,
                scope=updated.scope,
                source=updated.source,
                supersedes=updated.supersedes,
                experience=updated.experience,
            )
        )
        # 原地覆盖：list 下标赋值不动位置，`recent()` 的"首次出现序"因此不受影响。
        self._records[index] = updated
        return updated

    def forget(self, memory_id: str, *, scopes: Collection[str] | None = None) -> None:
        """遗忘一条记忆。只追加墓碑行：原文仍留在文件里，人工可恢复。"""
        self._index_of(memory_id, scopes)
        self._append(MemoryOp(op="forget", id=memory_id, created=datetime.now(UTC)))
        self._retire(memory_id)

    # —— 经历：状态机 ——
    #
    # 三个状态迁移只有四个入口：`remember`（新记录，强制 candidate）、
    # `confirm_experience`、`reject_experience`、`update_experience`。
    # 没有"按重复次数自动确认"的路径，也没有"把 rejected 重新激活"的路径——
    # 这不是还没做，是规则本身：一条被用户拒绝过的经历，只有在用户改主意时
    # 才该回来，而"用户改主意"在当前架构里没有可机器识别的形态。

    def experiences(
        self,
        *,
        status: ExperienceStatus | None = None,
        exp_type: ExperienceType | None = None,
        scopes: Collection[str] | None = None,
    ) -> list[MemoryRecord]:
        """按状态/类型筛经历，保持写入顺序（不按最近优先）。

        顺序稳定与 `rules()` 同理：审核列表每次刷新都换一个次序，用户就无法
        "从上往下过一遍"。筛选参数只是收窄，不改变次序。
        """
        records = self._pool("experience", scopes)
        if status is not None:
            records = [
                record
                for record in records
                if record.experience is not None and record.experience.status == status
            ]
        if exp_type is not None:
            records = [
                record
                for record in records
                if record.experience is not None and record.experience.type == exp_type
            ]
        return records

    def search_experiences(
        self,
        query: str,
        limit: int = 5,
        *,
        exp_type: ExperienceType | None = None,
        tools: Collection[str] = (),
        worlds: Collection[str] = (),
        os: Collection[str] = (),
        paths: Collection[str] = (),
        scopes: Collection[str] | None = None,
    ) -> list[MemoryRecord]:
        """按"相关性 + 适用范围"检索经历。**只返回 confirmed。**

        状态过滤写死在这里，不交给调用方：`experience_search` 是唯一入口，但它不是
        唯一的调用者（将来的子代理、诊断脚本、离线工具都会走 store）。闸门放在 store，
        任何新入口都自动继承"候选与否决永远不可消费"这条规则——反过来把 `status`
        做成参数，第一次有人传 "candidate" 时，`always_confirm` 那条防线就废了。

        与 `search()` 的两处差别，都不是风格问题：

        1. **适用范围是硬过滤**，不是加分项。一条"在 adb 上先 kill-server"的经验，
           在当前任务是读文件时被召回，模型会照做，而它做的是另一件事。
        2. **查询为空返回空列表**。`search()` 的调用方是注入侧，那里"没有相关"可以
           接受；这里若返回全部 confirmed，等于把审核队列直接倒给模型。

        `applies_to` 的四个维度各自可选：空集合 = 不限。调用方没给的维度不参与
        判定，只在结果里标注"未校验"（见 `applies_to_gap`）——见该函数的第 2 条规则。
        """
        requested: dict[str, Collection[str]] = {
            "tools": tools,
            "worlds": worlds,
            "os": os,
            "paths": paths,
        }
        pool = self.experiences(status="confirmed", exp_type=exp_type, scopes=scopes)
        terms = tokenize(query)
        if not terms:
            return []
        base = set(terms)
        wanted = set(tokenize(expand_query(query)))
        required = min_overlap(len(base))  # 闸门按原词长度，扩展不得抬高门槛
        scored: list[tuple[float, MemoryRecord]] = []
        for record in pool:
            meta = record.experience
            if meta is None:  # pragma: no cover - `experiences()` 已按 kind 过滤
                continue
            if not applies_to_gap(meta.applies_to, requested)[0]:
                continue
            body = set(tokenize(searchable_text(record)))
            overlap = len(wanted & body)
            if overlap < required:
                continue
            direct = len(base & body)
            scored.append((overlap / (len(wanted) ** 0.5) + direct * 0.5, record))
        # 同分按写入时间新的在前：两条经验都对时，后来那条通常是对前一条的修正。
        scored.sort(key=lambda item: (item[0], item[1].created), reverse=True)
        return [record for _, record in scored[:limit]]

    def confirm_experience(
        self, memory_id: str, *, scopes: Collection[str] | None = None
    ) -> MemoryRecord:
        """候选 → 已确认。**这是唯一能让一条经历进入正常检索的入口。**

        为什么不允许"创建时就是 confirmed"：经历的价值完全建立在"有人核对过"上。
        一旦存在一条绕过核对的创建路径，它迟早会被走到，而走到的表现是
        "记忆里有一条谁也没确认过的经验，正在指导下一步操作"。
        """
        index = self._index_of(memory_id, scopes)
        meta = self._require_experience(self._records[index], memory_id)
        if meta.status != "candidate":
            raise ValueError(
                f"experience {memory_id} is {meta.status}; only a candidate can be confirmed"
            )
        return self._write_experience(
            index, meta.model_copy(update={"status": "confirmed", "updated_at": datetime.now(UTC)})
        )

    def reject_experience(
        self, memory_id: str, *, scopes: Collection[str] | None = None
    ) -> MemoryRecord:
        """候选 → 已否决。**不删除**：留着状态才能避免同一个候选被反复提出。"""
        index = self._index_of(memory_id, scopes)
        meta = self._require_experience(self._records[index], memory_id)
        if meta.status != "candidate":
            raise ValueError(
                f"experience {memory_id} is {meta.status}; only a candidate can be rejected"
            )
        return self._write_experience(
            index, meta.model_copy(update={"status": "rejected", "updated_at": datetime.now(UTC)})
        )

    def update_experience(
        self,
        memory_id: str,
        *,
        text: str | None = None,
        exp_type: ExperienceType | None = None,
        conditions: tuple[str, ...] | None = None,
        applies_to: AppliesTo | None = None,
        scopes: Collection[str] | None = None,
    ) -> MemoryRecord:
        """改内容，不动状态。

        状态不在这里改是刻意的：把"改文字"和"改信任级别"合成一个入口之后，
        一次措辞修正就能顺手把候选提成已确认——而这两件事该由两次不同意图的操作完成。
        """
        if text is None and exp_type is None and conditions is None and applies_to is None:
            raise ValueError("nothing to update")
        index = self._index_of(memory_id, scopes)
        current = self._records[index]
        meta = self._require_experience(current, memory_id)
        if meta.status == "rejected":
            raise ValueError(f"experience {memory_id} was rejected; forget it or propose a new one")
        new_text = current.text if text is None else text.strip()
        if not new_text:
            raise ValueError("memory text must not be empty")
        patched = meta.model_copy(
            update={
                "type": meta.type if exp_type is None else exp_type,
                "conditions": meta.conditions if conditions is None else conditions,
                "applies_to": meta.applies_to if applies_to is None else applies_to,
                "updated_at": datetime.now(UTC),
            }
        )
        return self._write_experience(index, patched, text=new_text)

    @staticmethod
    def _require_experience(record: MemoryRecord, memory_id: str) -> ExperienceMeta:
        if record.experience is None:
            raise ValueError(f"memory {memory_id} is not an experience")
        return record.experience

    def _write_experience(
        self, index: int, meta: ExperienceMeta, *, text: str | None = None
    ) -> MemoryRecord:
        current = self._records[index]
        updated = current.model_copy(
            update={"experience": meta, "text": current.text if text is None else text}
        )
        self._append(
            MemoryOp(
                op="update",
                id=updated.id,
                text=updated.text,
                tags=updated.tags,
                created=updated.created,
                kind=updated.kind,
                scope=updated.scope,
                source=updated.source,
                supersedes=updated.supersedes,
                experience=updated.experience,
            )
        )
        self._records[index] = updated
        return updated

    def all(self) -> list[MemoryRecord]:
        return list(self._records)

    def get(self, memory_id: str, *, scopes: Collection[str] | None = None) -> MemoryRecord:
        """按 id 取一条可见记录。走与改/删同一个闸门，所以越权与不存在的语义一致。

        加这个方法是因为工具层不该自己拼 `_index_of` + 下标取值的组合：那个组合
        一旦与 store 的内部结构分叉（比如以后记录改存 dict），越权检查就会静默失效。
        """
        return self._records[self._index_of(memory_id, scopes)]

    def retired(self) -> set[str]:
        """当前退役的 id。给测试与诊断用，不参与注入。"""
        return set(self._retired)

    def _pool(self, kind: MemoryKind | None, scopes: Collection[str] | None) -> list[MemoryRecord]:
        """按身份与作用域筛出可检索的集合。`None` = 不筛（低层 API 的默认）。

        作用域过滤集中在这一处：四个读方法都从这里出发，才不会出现"漏改一个方法
        就漏掉一次越权"。`scopes` 由调用方注入（工具与 `MemorySource` 传
        `MemoryScope.visible`），`MemoryStore` 自己不认识 Scope——它一旦持有 scope，
        就有了第二个可变持有者。
        """
        records = (
            self._records
            if scopes is None
            else [record for record in self._records if record.scope in scopes]
        )
        if kind is None:
            return records
        return [record for record in records if record.kind == kind]

    def recent(
        self,
        limit: int = 5,
        *,
        kind: MemoryKind | None = None,
        scopes: Collection[str] | None = None,
    ) -> list[MemoryRecord]:
        return self._pool(kind, scopes)[-limit:][::-1]

    def rules(self, *, scopes: Collection[str] | None = None) -> list[MemoryRecord]:
        """全部规则，按写入顺序。

        不按"最近优先"排：规则的呈现顺序必须只由写入时间决定。若顺序随调用变化，
        system 的这段文本每次都可能不同，而它在最前面——一次无谓的变化就把整条
        前缀缓存作废。这里返回的是稳定的、与查询无关的序列。
        """
        return self._pool("rule", scopes)

    def preferences(
        self, *, scopes: Collection[str] | None = None, limit: int | None = None
    ) -> list[MemoryRecord]:
        """偏好，按写入顺序；`limit` 给定时取**最新**的 N 条（仍是升序）。

        和 `rules()` 一样是稳定序列（理由见上：system 前缀一旦抖动就废掉整条缓存），
        唯一的变量是 `limit`——而它只在写入新偏好时才改变结果，不是每轮都变。

        为什么不学 `recent()` 倒序：注入的文本要读起来像一个列表，而"最新的一条排在
        最前面"在偏好上只会让模型以为那是"最重要的一条"。
        """
        records = self._pool("preference", scopes)
        return records if limit is None else records[-limit:]

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        kind: MemoryKind | None = None,
        scopes: Collection[str] | None = None,
        exclude: Collection[str] = (),
    ) -> list[MemoryRecord]:
        """按关键词检索。`kind` 收窄候选集，默认 `None` = 全部。

        为什么需要 `kind`：规则已经由 `_rule_section` **全量、无条件**注入一次了。
        若检索再把它捞出来，同一条规矩会在 prompt 里出现两遍——一遍在"必须遵守的规则"，
        一遍在"相关记忆"。模型不会因为读两遍就更遵守，只会让事实的条数额度被规则挤占，
        而两者失效后果不对称（见 `RULE_BUDGET_CHARS` 的注释）。

        `memory_search` 工具仍然传 `None`：模型要能看见全部记忆才能改/删它。
        收窄是**注入策略**，不是检索能力的限制。

        `exclude` 是例外通道，目前只有一处用它：普通 `memory_search` 排除经历。
        经历有独立的检索入口（`experience_search`，见 `search_experiences`）与独立的
        可选范围（只要 confirmed），混进"记忆"的结果列表里，模型会把它当成一条已知
        事实照做。在**打分之前**排除而不是取完再过滤：后者的 `limit` 会被经历占掉名额。

        **没有相关记录就返回空列表，不退回 `recent()`。** 退回会让检索退化成"最近
        几条"：调用方以为拿到了"相关记忆"，实际拿到的是"最新记忆"，而两者在
        prompt 里长得一模一样。空结果是一个诚实的答案，调用方可以据此少注入一段。
        """
        pool = self._pool(kind, scopes)
        if exclude:
            pool = [record for record in pool if record.kind not in exclude]
        terms = tokenize(query)
        if not terms:
            # 空串、纯标点、单个汉字：没有可用的查询词。返回全部等于"这次检索没有
            # 条件"，而调用方会把它当成"这些都相关"。
            return []
        base = set(terms)
        wanted = set(tokenize(expand_query(query)))
        # 闸门按原始查询长度算：同义词扩展不能把短查询抬成长查询，
        # 否则恰好补上同义词的那条反而因为 required 变高被拒。
        required = min_overlap(len(base))
        scored: list[tuple[float, MemoryRecord]] = []
        for record in pool:
            body = set(tokenize(searchable_text(record)))
            overlap = len(wanted & body)
            # 绝对闸门：低于下限的命中不算相关。只靠排序的话，候选集永远被填满
            # （有几条就返回几条），"不相关"与"相关但排后面"就无法区分。
            if overlap < required:
                continue
            # 命中率优先于命中量；原词命中额外加权，避免泛同义词把无关记录顶到前面。
            direct = len(base & body)
            score = overlap / (len(wanted) ** 0.5) + direct * 0.5
            scored.append((score, record))
        scored.sort(key=lambda item: (item[0], item[1].created), reverse=True)
        return [record for _, record in scored[:limit]]


# 注入预算。规则、偏好、事实**各算各的**，不共享一个池子——共享会让规则变多时挤掉事实，
# 而三者的失效后果不对称：事实没注入只是"这次不知道"，偏好没注入是"这次不合你习惯"，
# 规则没注入是"这次做错事"。所以池子按后果的严重程度分开，而不是按"都是记忆"合并。
RULE_BUDGET_CHARS = 1_200
# 400 字 / 3 条是刻意的**小**：偏好是"让输出更顺手"，没有任何理由占到 system 预算的
# 更大份额。上限小还有第二个好处——它逼着 `supersedes` 被用起来：装不下时正确做法是
# 顶掉旧的，而不是让偏好表无限膨胀。
PREFERENCE_BUDGET_CHARS = 400
PREFERENCE_LIMIT = 3
FACT_BUDGET_CHARS = 2_000


def memory_line(record: MemoryRecord) -> str:
    """一条记忆在 prompt 里的样子。写入侧的超限判断必须用同一个函数，
    否则"写成功的规则一定被注入"这条不变量会因两处算式不同而悄悄破掉。"""
    return f"- ({record.created:%Y-%m-%d}) {record.text}"


def preference_line(record: MemoryRecord) -> str:
    """一条偏好在 prompt 里的样子：**带短 id**。

    规则不带 id（`memory_line`），因为规则只增不改，模型不需要指认它。偏好不同：
    用户说"以后用英文回答"时，那条"用中文回答"必须能被 `supersedes` 顶掉，而模型
    手上没有任何别的办法知道该顶掉哪个 id——先 `memory_search` 一轮也能查到，但那要
    多一次工具调用，而模型往往懒得做，于是两条互相矛盾的偏好长期并存。

    id 用方括号而不是 `id=`：与 `memory_search` 的输出格式一致，模型见过一次就认得。
    """
    return f"- [{record.id}] {record.text}"


class MemorySource(ContextSource):
    """把长期记忆渲染成 system 的一节。

    三类走三条不同的路：

    - **规则不进检索**。它的价值和查询词的字面重合度无关：用户问"帮我把桌面归档"时，
      "别动 D 盘备份"一个有效词都命中不了。所以规则按写入顺序全量取，只受预算约束。
    - **偏好也不进检索**，理由同上："回答简洁些"与任何一次提问都没有词面关系，但它
      必须每轮都在。偏好与规则唯一的差别是**预算独立**、**带 id**（见 `preference_line`）。
    - **事实走检索**，检索不到就整段不出现。不退回"最近几条"：那会让标题写着
      "相关记忆"而内容是"最新记忆"，模型分不出来（见 `_fact_section`）。

    三节在正文里的先后就是让位顺序的**反面**：规则在最前（永不让位），偏好居中
    （最后才让位），事实在最后（先让位）。`prompt._shrink_memory` 按这个顺序找切点。
    """

    name = "memory"

    def __init__(
        self,
        store: MemoryStore,
        *,
        scope: MemoryScope | None = None,
        limit: int = 4,
        max_chars: int = FACT_BUDGET_CHARS,
        rule_chars: int = RULE_BUDGET_CHARS,
        preference_limit: int = PREFERENCE_LIMIT,
        preference_chars: int = PREFERENCE_BUDGET_CHARS,
    ) -> None:
        self._store = store
        # 与 `build_memory_tools` 必须拿到**同一个对象**（装配侧负责）。`scope` 可变，
        # 所以这里存引用就够：profile 在下一个 turn 被覆写时，这里立刻看得到。
        self._scope = scope if scope is not None else MemoryScope()
        self._limit = limit
        self._max_chars = max_chars
        self._rule_chars = rule_chars
        self._preference_limit = preference_limit
        self._preference_chars = preference_chars
        self._query = ""

    def observe(self, text: str) -> None:
        self._query = text

    def contribute(self) -> SourceBlock | None:
        # 顺序即让位顺序的反面，别在这里调换：`_shrink_memory` 假定事实在最后一段。
        sections: list[str] = []
        for body in (self._rule_section(), self._preference_section(), self._fact_section()):
            if body:
                sections.append(body)
        if not sections:
            return None
        return SourceBlock(title="长期记忆", body="\n\n".join(sections))

    def _rule_section(self) -> str | None:
        # 每轮现算 visible：profile 是每轮覆写的，缓存一次就把身份钉死在第一轮。
        records = self._store.rules(scopes=self._scope.visible)
        if not records:
            return None
        lines: list[str] = []
        used = 0
        for index, record in enumerate(records):
            line = memory_line(record)
            if used + len(line) + 1 > self._rule_chars:
                # 只列第一条未展开规则的 id，避免长 id 列表挤占预算。
                # 静默截断会让"规则存在但没注入"和"规则不存在"变成同一件事。
                lines.append(
                    f"（另有 {len(records) - index} 条规则未展开，"
                    f"首条 [{record.id}]，可用 memory_search 查看）"
                )
                break
            lines.append(line)
            used += len(line) + 1
        return "必须遵守的规则（用户明确要求长期遵守）：\n" + "\n".join(lines)

    def _preference_section(self) -> str | None:
        """优先选择最新且放得下的偏好，按写入顺序展示。"""
        records = self._store.preferences(scopes=self._scope.visible)
        if not records:
            return None
        lines: list[str] = []
        used = 0
        for record in reversed(records):
            if len(lines) >= self._preference_limit:
                break
            line = preference_line(record)
            cost = len(line) + bool(lines)
            if used + cost > self._preference_chars:
                continue
            lines.append(line)
            used += cost
        ordered = list(reversed(lines))
        hidden = len(records) - len(lines)
        if hidden:
            notice = f"（另有 {hidden} 条偏好未展开，可用 memory_search 查看）"
            if used + len(notice) + bool(lines) <= self._preference_chars:
                ordered.append(notice)
        return "用户偏好：\n" + "\n".join(ordered) if ordered else None

    def _fact_section(self) -> str | None:
        # 三处都带 `kind="fact"`：规则已由 `_rule_section` 全量注入，这里再捞一次
        # 就是重复注入，还会挤掉本该给事实的条数额度。
        #
        # **检索不到就整段不出现，不退回 `recent()`。** 退回过的版本实测是这样：
        # 「帮我把今天下午的会议纪要整理成邮件发出去」注入的四条事实，与「aaaaaaaa」
        # 注入的四条**完全相同**，都是最近写入的那四条——那段标题写着"相关记忆"，
        # 内容却是"最新记忆"，而模型无从分辨。留白是诚实的：模型需要事实时会自己
        # 调 `memory_search`，而错误的"相关"会直接进它的判断依据。
        #
        # 只有一种情况仍然用 `recent()`：**这一轮没有用户输入可检索**（`_query` 为空）。
        # 那不是"检索没命中"，是"没有查询"，两者的处理不该一样。
        records = (
            self._store.search(self._query, self._limit, kind="fact", scopes=self._scope.visible)
            if self._query
            else self._store.recent(self._limit, kind="fact", scopes=self._scope.visible)
        )
        if not records:
            return None
        lines: list[str] = []
        used = 0
        for record in records:
            line = memory_line(record)
            if used + len(line) + 1 > self._max_chars:
                continue
            lines.append(line)
            used += len(line) + 1
        if not lines:
            return None
        return "相关记忆：\n" + "\n".join(lines)


def rule_usage_chars(store: MemoryStore, scopes: Collection[str] | None) -> int:
    """当前规则占用的注入预算（与 `_rule_section` 同一套算式、同一个 scope 集合）。

    `scopes` **必填**（漏传是 `TypeError`，而不是静默退化成"全域统计"）；`None` 的
    语义与 `store.rules(scopes=None)` 一致——不按作用域筛（低层 API 的"全部"）。
    统计偏小会让"写成功的规则其实注入不了"悄悄发生（正是 `RULE_BUDGET_CHARS`
    要防的那件事），偏大只是无谓地拒写。
    """
    return sum(len(memory_line(record)) + 1 for record in store.rules(scopes=scopes))


def ensure_memory_budget(
    store: MemoryStore,
    *,
    kind: MemoryKind | str,
    text: str,
    scopes: Collection[str] | None,
    supersedes: str | None = None,
    exclude_id: str | None = None,
) -> None:
    """写入/更新前的统一预算校验（不落盘；所有入口必须共用这一处）。

    - `rule`：按可见范围内规则的注入总量算。`supersedes` / `exclude_id` 指向的旧规则
      会在成功后退役，先扣掉它占的额度，否则预算满时"以旧换新"也会被误拒。
    - `preference`：只校验**单条**注入行长度。偏好不做总量拒写——条数满了的正确做法
      是顶掉旧的那条（见 `build_memory_tools.write` 的注释）。
    - `fact` / `experience`：不受注入预算约束（经历另有出处与证据校验）。

    超出时抛 `MemoryBudgetError`（`ValueError` 子类）：调用方按既有 `ValueError`
    出口转成 `is_error` 或 400，不必各自再实现一遍算法。
    """
    cleaned = text.strip()
    if kind == "rule":
        probe = MemoryRecord(id="probe", text=cleaned, created=datetime.now(UTC))
        released = 0
        replaced = {item for item in (supersedes, exclude_id) if item}
        if replaced:
            released = sum(
                len(memory_line(record)) + 1
                for record in store.rules(scopes=scopes)
                if record.id in replaced
            )
        if (
            rule_usage_chars(store, scopes) - released + len(memory_line(probe)) + 1
            > RULE_BUDGET_CHARS
        ):
            raise MemoryBudgetError(
                "rule",
                f"规则预算已满（上限 {RULE_BUDGET_CHARS} 字）。"
                "请先用 memory_search 查到 id，再 memory_update 合并或 memory_forget 删除。",
            )
    elif kind == "preference":
        probe = MemoryRecord(id="m_00000000", text=cleaned, created=datetime.now(UTC))
        if len(preference_line(probe)) + 1 > PREFERENCE_BUDGET_CHARS:
            raise MemoryBudgetError(
                "preference",
                f"这条偏好太长（单条上限 {PREFERENCE_BUDGET_CHARS} 字，含 id 前缀）。"
                "偏好要短：它每一轮都占 system 预算，写成长句会把别的偏好挤出去。",
            )


def remember_memory(
    store: MemoryStore,
    text: str,
    tags: tuple[str, ...] = (),
    *,
    kind: MemoryKind = "fact",
    scope: str | None = None,
    source: str = "agent",
    supersedes: str | None = None,
    scopes: Collection[str] | None = None,
    experience: ExperienceMeta | None = None,
) -> MemoryRecord:
    """记忆写入的唯一公共入口：预算校验后委托 `MemoryStore.remember`。"""
    ensure_memory_budget(store, kind=kind, text=text, scopes=scopes, supersedes=supersedes)
    return store.remember(
        text,
        tags,
        kind=kind,
        scope=scope,
        source=source,
        supersedes=supersedes,
        scopes=scopes,
        experience=experience,
    )


def update_memory(
    store: MemoryStore,
    memory_id: str,
    text: str | None = None,
    tags: tuple[str, ...] | None = None,
    *,
    kind: MemoryKind | None = None,
    scopes: Collection[str] | None = None,
) -> MemoryRecord:
    """记忆更新的唯一公共入口：按生效后的内容做预算校验，再委托 `MemoryStore.update`。"""
    if text is None and tags is None and kind is None:
        raise ValueError("nothing to update")
    current = store.get(memory_id, scopes=scopes)
    if current.kind != "experience":
        ensure_memory_budget(
            store,
            kind=current.kind if kind is None else kind,
            text=current.text if text is None else text,
            scopes=scopes,
            exclude_id=memory_id,
        )
    return store.update(memory_id, text, tags, kind=kind, scopes=scopes)


def forget_memory(
    store: MemoryStore, memory_id: str, *, scopes: Collection[str] | None = None
) -> None:
    """记忆删除的唯一公共入口：委托 `MemoryStore.forget`（墓碑 + 退役）。"""
    store.forget(memory_id, scopes=scopes)


def build_memory_tools(
    store: MemoryStore,
    *,
    scope: MemoryScope | None = None,
    verify_origin: OriginVerifier | None = None,
    verify_evidence: EvidenceVerifier | None = None,
) -> list[ToolDefinition]:
    from pydantic import BaseModel

    gateway = scope if scope is not None else MemoryScope()

    class WriteArgs(BaseModel):
        text: str = Field(description="要记住的事实，一句话说清")
        tags: str = Field(default="", description="逗号分隔的标签")
        # 让模型自己判断"这是规矩、偏好还是事实"，而不是靠人给它分。判错的代价不对称：
        # 把事实误记成规则会永久多占几十字；把规则误记成事实会让它检索不到。
        kind: Literal["fact", "rule", "preference"] = Field(
            default="fact",
            description=(
                "rule=用户要求长期遵守的规矩（不要做/必须做）；"
                "preference=习惯与风格偏好（说话方式/输出格式/常用工具）；fact=一般事实"
            ),
        )
        # **刻意没有 `scope` 参数**，将来也不该加：写进哪个作用域是服务端的决定
        # （`MEMORY_KINDS`），不是模型能表达的意见。模型看得见这个能力，就会开始
        # 猜"这条该写全局还是写当前项目"，而它没有任何依据做这个判断。
        supersedes: str = Field(
            default="",
            description="（可选）要替代的旧记忆 id；替代后旧的不再出现",
        )

    class SearchArgs(BaseModel):
        query: str = Field(description="检索关键词")
        limit: int = Field(default=5, ge=1, le=20)

    class UpdateArgs(BaseModel):
        id: str = Field(description="要改的记忆 id（memory_search 的输出里带）")
        text: str | None = Field(default=None, description="新的内容；不改就省略")
        tags: str | None = Field(default=None, description="新的标签，逗号分隔；不改就省略")
        kind: Literal["fact", "rule", "preference"] | None = Field(
            default=None, description="改成规则、偏好或事实；不改就省略"
        )

    class ForgetArgs(BaseModel):
        id: str = Field(description="要遗忘的记忆 id（memory_search 的输出里带）")

    # —— 经历的入参 ——
    #
    # 与记忆工具一样，**没有任何 scope 参数**；并且没有 `status` 参数：
    # 状态是服务端的状态机，不是模型能填的字段。`session_id` 也不给模型填——
    # 它由 `ToolContext` 提供，模型编不出"当前这个会话"。

    class ExperienceWriteArgs(BaseModel):
        text: str = Field(
            description=(
                "经验结论：一句可复用的做法。写'该怎么做'，不写'发生过什么'。"
                "原因只写证据直接支持的，推断放 inference 不要写成定论"
            )
        )
        type: Literal["solution", "procedure", "pitfall"] = Field(
            description="solution=条件与解法；procedure=已验证步骤；pitfall=别这么做及后果"
        )
        observed: str = Field(
            description=(
                "从被引用事件逐字摘录的原文（工具结果、报错、用户原话都行），6~300 字符，"
                "不改写、不摘要、不拼接；服务端做子串核对，核不到整条拒绝。这是唯一凭据"
            )
        )
        inference: str = Field(
            default="",
            description=(
                "（可选）由观察推出但未被原文直接证明的结论（如原因猜测），"
                "以'推断（未验证）'展示；有证据的原因直接写进 text"
            ),
        )
        conditions: str = Field(
            default="",
            description="适用条件，逗号分隔，如：需要管理员权限,设备已连 USB",
        )
        tools: str = Field(default="", description="涉及工具名，逗号分隔")
        worlds: str = Field(default="", description="执行环境：computer/home/mobile，逗号分隔")
        os: str = Field(default="", description="系统：windows/linux/darwin/android，逗号分隔")
        paths: str = Field(default="", description="工作区相对路径前缀，逗号分隔")
        seqs: str = Field(
            default="",
            description=(
                "支撑事件的会话序号，逗号分隔（对应工具结果上的 [seq=N] 前缀，observed 只抄正文；"
                "turn/start 等非工具结果不能作证据）。服务端逐条核对：须在当前会话、"
                "类型可作证据、来自本轮或上一轮，且至少有一条属于本轮；核不过整条拒绝"
            ),
        )

    class ExperienceListArgs(BaseModel):
        status: Literal["candidate", "confirmed", "rejected", "all"] = Field(
            default="candidate", description="看哪一档，默认 candidate（待审核）"
        )
        type: Literal["solution", "procedure", "pitfall"] | None = Field(
            default=None, description="按类型筛选"
        )
        limit: int = Field(default=10, ge=1, le=50)

    class ExperienceSearchArgs(BaseModel):
        """检索的入参。**刻意没有 `status`**：检索固定只搜 confirmed（见 `search_experiences`）。

        `tools`/`worlds`/`os`/`paths` 都由模型填，但它们的性质与 `WriteArgs` 的
        `scope` 不同：写进哪个作用域是服务端的决定（模型没有依据），而"这次任务涉及
        哪个工具、哪个目录"只有模型知道——它刚看过工具列表和用户给的文件名。
        服务端能做的是**不轻信**：某一维没填时，结果里会标"范围未校验"。
        """

        query: str = Field(description="现在要做什么/遇到什么，自然语言描述，别只写关键词")
        type: Literal["solution", "procedure", "pitfall"] | None = Field(
            default=None, description="只看某类"
        )
        tools: str = Field(default="", description="涉及工具名，逗号分隔")
        worlds: str = Field(default="", description="环境：computer/home/mobile，逗号分隔")
        os: str = Field(default="", description="操作系统（windows/linux/darwin），留空用本机")
        paths: str = Field(default="", description="路径或目录（工作区相对），逗号分隔")
        limit: int = Field(default=5, ge=1, le=20)

    class ExperienceIdArgs(BaseModel):
        id: str = Field(description="经历 id（见 experience_list 输出）")

    class ExperienceUpdateArgs(BaseModel):
        id: str = Field(description="经历 id")
        text: str | None = Field(default=None, description="新正文；不改省略")
        type: Literal["solution", "procedure", "pitfall"] | None = Field(
            default=None, description="新类型；不改省略"
        )
        conditions: str | None = Field(default=None, description="新适用条件；不改省略")
        tools: str | None = Field(default=None, description="新适用工具；不改省略")
        worlds: str | None = Field(default=None, description="新执行环境；不改省略")
        os: str | None = Field(default=None, description="新操作系统；不改省略")
        paths: str | None = Field(default=None, description="新路径前缀；不改省略")

    # 下面每个 handler 内部现取 `gateway.visible`，绝不在 build 期算好：同一个工具集
    # 会跨很多轮复用，而 profile 可能已经换了。
    def _not_found(memory_id: str) -> ToolOutcome:
        return ToolOutcome(
            content=f"memory not found: {memory_id}", is_error=True, value={"ok": False}
        )

    def _inactive(memory_id: str) -> ToolOutcome:
        # 文案不解释"被谁替代"：那需要读另一条记录，而模型此刻要的是"这条路走不通"。
        return ToolOutcome(
            content=f"memory not active: {memory_id} (forgotten or superseded)",
            is_error=True,
            value={"ok": False},
        )

    def _forbidden(memory_id: str) -> ToolOutcome:
        # 明说"越权"而不是伪装成"不存在"：伪装能让 id 探测失效，但会让所有调试变成
        # 谜（"我明明有 id"）。id 是 8 位 hex，且 memory_search 只吐可见范围内的 id，
        # 模型没有合法途径拿到域外 id。要改成伪装，只需把这行换成 `_not_found`。
        return ToolOutcome(
            content=f"memory not accessible from the current scope: {memory_id}",
            is_error=True,
            value={"ok": False},
        )

    def _write_failed() -> ToolOutcome:
        # 不透传异常文本：里面有本机路径。日志里记。
        return ToolOutcome(
            content="memory write failed; nothing was changed",
            is_error=True,
            value={"ok": False},
        )

    async def write(ctx: ToolContext, args: WriteArgs) -> ToolOutcome:
        tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
        target = args.supersedes.strip()
        visible = gateway.visible
        try:
            # 预算校验与落盘都在 `remember_memory` 里；这里只把异常翻成工具结果。
            record = remember_memory(
                store,
                args.text,
                tags,
                kind=args.kind,
                supersedes=target or None,
                scopes=visible,
            )
        except MemoryInactive:
            return _inactive(target)
        except MemoryNotFound:
            return _not_found(target)
        except MemoryForbidden:
            return _forbidden(target)
        except ValueError as exc:
            # 跨 scope 替代、空文本、未知 scope/source、预算超限都从这里出去：
            # 都是"这次调用不成立"，不是"系统坏了"。
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(content=f"remembered {record.id}", value={"id": record.id})

    async def search(ctx: ToolContext, args: SearchArgs) -> ToolOutcome:
        # 排除经历：它们要经过"候选 → 用户确认"才可信，而这里返回的是"已知记忆"。
        # 混在一起，模型会把一条没人确认过的经验当成事实照做。
        records = store.search(
            args.query, args.limit, scopes=gateway.visible, exclude=("experience",)
        )
        if not records:
            return ToolOutcome(content="(no matching memory)")
        # 每条带 id 与 **kind**：id 是模型改/删时的抓手，kind 是它决定"信到几分"的依据。
        # 不带 kind 时三类记录长得一模一样，于是"禁止修改 dist/"和"回答简洁些"在模型
        # 眼里是同一种东西——前者是硬约束，后者只是习惯，混为一谈的代价不对称。
        # scope 一起带上：将来出现 device:/profile: 记录时，模型能看出它属于哪一层。
        body = "\n".join(
            f"- [{r.kind}] [{r.id}] ({r.created:%Y-%m-%d}, {r.scope}) {r.text}" for r in records
        )
        return ToolOutcome(
            content=body, value={"count": len(records), "ids": [r.id for r in records]}
        )

    async def update(ctx: ToolContext, args: UpdateArgs) -> ToolOutcome:
        tags: tuple[str, ...] | None = None
        if args.tags is not None:
            tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
        try:
            record = update_memory(
                store, args.id, args.text, tags, kind=args.kind, scopes=gateway.visible
            )
        except MemoryForbidden:
            return _forbidden(args.id)
        except MemoryInactive:
            # 必须排在 `except KeyError` 前面：它是 KeyError 的子类。
            return _inactive(args.id)
        except KeyError:
            # 找不到就是找不到：顺手新建会让"改错一条"变成"多出一条"。
            return _not_found(args.id)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(content=f"updated {record.id}", value={"id": record.id})

    async def forget(ctx: ToolContext, args: ForgetArgs | ExperienceIdArgs) -> ToolOutcome:
        """memory_forget 与 experience_forget 的唯一实现（参数模型各自保留）。"""
        try:
            forget_memory(store, args.id, scopes=gateway.visible)
        except MemoryForbidden:
            return _forbidden(args.id)
        except MemoryInactive:
            return _inactive(args.id)
        except KeyError:
            return _not_found(args.id)
        except OSError:
            return _write_failed()
        return ToolOutcome(content=f"forgot {args.id}", value={"id": args.id})

    # —— 经历的 handler ——

    def _seqs(raw: str) -> tuple[int, ...]:
        """逗号分隔的事件序号。非整数直接拒——静默丢掉会让 origin 少一条证据，
        而"少一条证据"与"没这条证据"在事后追查时是两件事。"""
        items = [part.strip() for part in raw.split(",") if part.strip()]
        try:
            return tuple(int(item) for item in items)
        except ValueError:
            raise ValueError(f"seqs must be comma separated integers, got {raw!r}") from None

    def _applies(args: ExperienceWriteArgs | ExperienceUpdateArgs, base: AppliesTo) -> AppliesTo:
        """把四个逗号串合并进已有的适用范围。`None` 表示这次不动那一维。"""
        return AppliesTo(
            tools=base.tools if args.tools is None else norm_list(args.tools),
            worlds=base.worlds if args.worlds is None else norm_list(args.worlds),
            os=base.os if args.os is None else norm_list(args.os),
            paths=base.paths if args.paths is None else norm_list(args.paths),
        )

    def _experience_line(record: MemoryRecord) -> str:
        """一条经历在工具输出里的样子。

        状态与类型必须写在最前：模型读到它时第一个要判断的就是"这条可信到什么程度"。
        证据数字跟着来源一起给，是为了让"用不用"有依据，而不是"看着挺像就用"。
        """
        meta = record.experience
        if meta is None:  # pragma: no cover - `experiences()` 已按 kind 过滤
            return f"- [{record.id}] {record.text}"
        bits: list[str] = [meta.status, meta.type]
        if meta.evidence.successes or meta.evidence.failures:
            bits.append(f"成{meta.evidence.successes}/败{meta.evidence.failures}")
        head = f"- [{record.id}] ({', '.join(bits)}) {record.text}"
        detail: list[str] = []
        if meta.conditions:
            detail.append(f"适用条件：{('；'.join(meta.conditions))}")
        scope_bits = [
            f"{name}={('/'.join(value))}"
            for name, value in (
                ("工具", meta.applies_to.tools),
                ("环境", meta.applies_to.worlds),
                ("系统", meta.applies_to.os),
                ("路径", meta.applies_to.paths),
            )
            if value
        ]
        if scope_bits:
            detail.append(f"范围：{'，'.join(scope_bits)}")
        # 观察与推断**分开显示**，且推断永远带"未验证"。合成一行会让审核者读成
        # "服务端说的"——而服务端只核过前者（逐字命中），后者一个字都没核。
        if meta.observed:
            detail.append(f"观察：{meta.observed}")
        if meta.inference:
            detail.append(f"推断（未验证）：{meta.inference}")
        if meta.origin:
            origin = meta.origin[0]
            where = f"会话 {origin.session_id}"
            if origin.turn is not None:
                where += f" 第 {origin.turn} 轮"
            if origin.seqs:
                where += f" 事件 {('/'.join(str(s) for s in origin.seqs))}"
            detail.append(f"来源：{where}")
        return head + ("\n  " + "\n  ".join(detail) if detail else "")

    async def experience_write(ctx: ToolContext, args: ExperienceWriteArgs) -> ToolOutcome:
        # 没有校验器就**不许写**。默认放行等于"忘了装配"这种最普通的事故直接变成
        # 一个安全漏洞：模型随便填几个 seq，一条出处假的经历就落了盘，而且要等用户
        # 确认时才有机会被发现——那时它已经是一条待审核的候选了。
        if verify_origin is None:
            return ToolOutcome(
                content=(
                    "origin verification is not configured in this runtime: "
                    "refusing to record an experience whose evidence cannot be checked"
                ),
                is_error=True,
                value={"ok": False},
            )
        # 引用校验同理：它核的是"那句原文在不在"。没装配就不写——否则 observed
        # 会变成一个没人看的字段，而模型从"服务端会核对"里得到的约束感是假的。
        if verify_evidence is None:
            return ToolOutcome(
                content=(
                    "evidence verification is not configured in this runtime: "
                    "refusing to record an experience whose quote cannot be checked"
                ),
                is_error=True,
                value={"ok": False},
            )
        try:
            # `session_id` 与 `turn` 都来自 `ToolContext`，seqs 来自模型——三者的权限
            # 差别就在这里：模型只能指认"哪几条"，指认不了"哪一次会话"。
            seqs = _seqs(args.seqs)
            origin = await verify_origin(session_id=ctx.session_id, seqs=seqs, turn=ctx.turn)
            # 顺序固定：先核出处（seq 在不在、类型对不对），再核引用（原文在不在）。
            # 反过来的话，一个编出来的 seq 会得到"原文找不到"——查错方向完全错了。
            await verify_evidence(session_id=ctx.session_id, seqs=seqs, quote=args.observed)
            record = remember_memory(
                store,
                args.text,
                (f"experience:{args.type}",),
                kind="experience",
                scopes=gateway.visible,
                experience=ExperienceMeta(
                    type=args.type,
                    conditions=norm_list(args.conditions),
                    applies_to=_applies(args, AppliesTo()),
                    origin=origin,
                    observed=args.observed.strip(),
                    inference=args.inference.strip(),
                ),
            )
        except ValueError as exc:
            # `OriginRejected` 是 `ValueError`：来源不成立就是"这条不能记"，
            # 与"seqs 不是整数"走同一条出口，不必在记忆层多认一个异常类型。
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(
            content=(
                f"candidate {record.id} recorded (not yet usable by experience_search).\n"
                f"{_experience_line(record)}\n"
                "It becomes usable only after the user confirms it."
            ),
            value={"id": record.id, "status": "candidate"},
        )

    async def experience_list(ctx: ToolContext, args: ExperienceListArgs) -> ToolOutcome:
        status = None if args.status == "all" else args.status
        records = store.experiences(status=status, exp_type=args.type, scopes=gateway.visible)
        if not records:
            return ToolOutcome(
                content=f"(no {args.status} experience)",
                value={"count": 0, "ids": []},
            )
        records = records[-args.limit :]
        body = "\n".join(_experience_line(record) for record in records)
        return ToolOutcome(
            content=body,
            value={
                "count": len(records),
                "ids": [record.id for record in records],
                "statuses": [
                    record.experience.status if record.experience else "" for record in records
                ],
            },
        )

    async def experience_search(ctx: ToolContext, args: ExperienceSearchArgs) -> ToolOutcome:
        # `os` 留空就用本机实际系统：这一维服务端知道真相，让模型猜只会猜错。
        # 另外三维（工具/环境/路径）只有模型知道，服务端不替它填，也不假装校验过。
        requested: dict[str, Collection[str]] = {
            "tools": norm_list(args.tools),
            "worlds": norm_list(args.worlds),
            "os": norm_list(args.os) or (current_os(),),
            "paths": norm_list(args.paths),
        }
        records = store.search_experiences(
            args.query,
            args.limit,
            exp_type=args.type,
            tools=requested["tools"],
            worlds=requested["worlds"],
            os=requested["os"],
            paths=requested["paths"],
            scopes=gateway.visible,
        )
        if not records:
            # 空结果要**明确说出来**，而不是回一段"可能相关"的最近经验：后者会让模型
            # 以为系统推荐了它，而推荐依据根本不存在。
            return ToolOutcome(
                content="(no matching confirmed experience)", value={"count": 0, "ids": []}
            )
        lines: list[str] = []
        for record in records:
            meta = record.experience
            line = _experience_line(record)
            if meta is not None:
                _, gap = applies_to_gap(meta.applies_to, requested)
                if gap:
                    # 这一维记录里有值、调用没给：不据此排除，但也**不能装作核对过**。
                    line += f"\n  ⚠ 范围未校验：{'、'.join(gap)}（调用未提供，是否适用需自己判断）"
            lines.append(line)
        return ToolOutcome(
            content="\n".join(lines),
            value={
                "count": len(records),
                "ids": [record.id for record in records],
                "statuses": [
                    record.experience.status if record.experience else "" for record in records
                ],
            },
        )

    async def experience_confirm(ctx: ToolContext, args: ExperienceIdArgs) -> ToolOutcome:
        try:
            record = store.confirm_experience(args.id, scopes=gateway.visible)
        except MemoryForbidden:
            return _forbidden(args.id)
        except MemoryInactive:
            return _inactive(args.id)
        except KeyError:
            return _not_found(args.id)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(
            content=f"confirmed {record.id}; it can now be found by experience_search",
            value={"id": record.id, "status": "confirmed"},
        )

    async def experience_reject(ctx: ToolContext, args: ExperienceIdArgs) -> ToolOutcome:
        try:
            record = store.reject_experience(args.id, scopes=gateway.visible)
        except MemoryForbidden:
            return _forbidden(args.id)
        except MemoryInactive:
            return _inactive(args.id)
        except KeyError:
            return _not_found(args.id)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(
            content=f"rejected {record.id}; it stays on record so it is not proposed again",
            value={"id": record.id, "status": "rejected"},
        )

    async def experience_update(ctx: ToolContext, args: ExperienceUpdateArgs) -> ToolOutcome:
        try:
            current = store.get(args.id, scopes=gateway.visible)
            meta = current.experience
            if meta is None:
                raise ValueError(f"memory {args.id} is not an experience")
            record = store.update_experience(
                args.id,
                text=args.text,
                exp_type=args.type,
                conditions=None if args.conditions is None else norm_list(args.conditions),
                applies_to=_applies(args, meta.applies_to),
                scopes=gateway.visible,
            )
        except MemoryForbidden:
            return _forbidden(args.id)
        except MemoryInactive:
            return _inactive(args.id)
        except KeyError:
            return _not_found(args.id)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        except OSError:
            return _write_failed()
        return ToolOutcome(content=f"updated {record.id}", value={"id": record.id})

    return [
        ToolDefinition(
            name="memory_write",
            description=(
                "写入一条长期记忆（跨会话保留）；只写稳定信息，不写过程细节。"
                "禁令/必须项用 kind=rule，习惯与风格偏好用 kind=preference。"
                "旧记忆不再成立时用 supersedes 指向它的 id，让新的顶掉旧的。"
            ),
            args_model=WriteArgs,
            handler=write,
            danger=DangerLevel.WRITE,
            # 常驻声明：记忆是"听到就该写"的被动能力，模型不主动搜就永远发现不了它。
            # 按需发现模式下不常驻 = 用户说"我喜欢 C++"也只会被当成当轮要求。
            category="memory",
            always_visible=True,
        ),
        ToolDefinition(
            name="memory_search",
            description=(
                "按关键词检索长期记忆（经验用 experience_search）。"
                "每条带 id/kind/scope：rule 是必须遵守的硬约束；"
                "preference 是习惯与风格偏好，违反不算错但会不合他意；"
                "fact 可能过时，与新观察冲突时以新观察为准。\n"
                # 先看再查。system 里「相关记忆」一节已经按本轮输入挑过一遍，重复检索
                # 拿到的是同一批记录——多一次调用、多一轮延迟，信息量却是零。
                "调用前先看 system 里的「相关记忆」一节：那里已有的直接拿来用，"
                "不要为了同一件事再查一遍。\n"
                "只有三种情况需要查：那里没有你需要的信息；不够具体（缺路径/结论/id）；"
                "要核实它是否仍然成立——或要改/删却手上没有 id。\n"
                "结果里的 id 可用于 memory_update / memory_forget。"
            ),
            args_model=SearchArgs,
            handler=search,
            concurrency_safe=True,
            category="memory",
        ),
        ToolDefinition(
            name="memory_update",
            description="修改一条已有记忆的内容、标签或类别（按 memory_search 返回的 id 定位）。",
            args_model=UpdateArgs,
            handler=update,
            danger=DangerLevel.WRITE,
            category="memory",
        ),
        ToolDefinition(
            name="memory_forget",
            description=(
                "遗忘一条不再成立的记忆（按 memory_search 返回的 id 定位）。之后它不再进入上下文；"
                "被它替代过的旧记忆不会因此恢复。"
            ),
            args_model=ForgetArgs,
            handler=forget,
            danger=DangerLevel.WRITE,
            category="memory",
        ),
        # —— 经历 ——
        #
        # 六个工具而不是两个，是因为"写"与"确认"必须由**不同的人**发起：
        # 前者是 Agent 的产出，后者是用户的裁决。合成一个，就没有任何地方能证明
        # "这条经验是用户点头的"。
        ToolDefinition(
            name="experience_write",
            description=(
                "把可复用经验写成候选（未生效；经用户 experience_confirm 确认后才进 experience_search）。"
                "只在真踩过坑或验证过做法时写，猜的不要写。"
                "text 写'该怎么做/别怎么做'，不写'发生过什么'；条件不清就不要写。"
                # 引用是唯一能核的东西：必须逐字摘原文，否则会变成"看起来有出处"的伪证据。
                "**observed 必须逐字摘一段被引用事件原文**：服务端做子串核对，摘不到整条拒绝。"
                "无原文支撑的原因放 inference，别写进 text 当定论。"
            ),
            args_model=ExperienceWriteArgs,
            handler=experience_write,
            danger=DangerLevel.WRITE,
            category="experience",
        ),
        ToolDefinition(
            name="experience_list",
            description=(
                "列出经历；默认列出待审核的 candidate（用户集中确认时用）。"
                "status 可选 candidate/confirmed/rejected/all。"
            ),
            args_model=ExperienceListArgs,
            handler=experience_list,
            concurrency_safe=True,
            category="experience",
        ),
        ToolDefinition(
            name="experience_search",
            description=(
                "检索已确认的可复用经验（以前真做过并由用户确认的做法）；"
                "只返回 confirmed，候选与否决过的搜不到，搜不到不等于没发生过。\n"
                "该查：①又要做类似任务；②要用某工具、环境（computer/home/mobile）或设备；"
                "③遇到以前遇到过的报错或卡点；④复用总结过的操作流程；⑤可能踩到已知的坑。\n"
                "不该查：普通闲聊、知识问答、一次能做完的简单读写。不要每轮都查。\n"
                "query 用自然语言写清现在要做什么；涉及的工具/环境/路径尽量填，"
                "未填维度结果会标「范围未校验」。"
            ),
            args_model=ExperienceSearchArgs,
            handler=experience_search,
            concurrency_safe=True,
            category="experience",
        ),
        ToolDefinition(
            name="experience_confirm",
            description=(
                "把候选经历确认为正式经历，之后可被 experience_search 检索。"
                "**只有用户明确同意保存后才能调用**；没回应、任务完成、执行成功都不是同意。"
            ),
            args_model=ExperienceIdArgs,
            handler=experience_confirm,
            danger=DangerLevel.WRITE,
            category="experience",
            # 每次都必须重新经过用户审批：同一轮里批准过别的操作，不构成
            # "同意把这条经验记进长期记忆"。这就是"确认必须由用户触发"的落地形态。
            always_confirm=True,
        ),
        ToolDefinition(
            name="experience_reject",
            description=(
                "否决候选经历：标记 rejected，不删除记录，以免同一候选反复提出。"
                "同样须用户明确表示不要。"
            ),
            args_model=ExperienceIdArgs,
            handler=experience_reject,
            danger=DangerLevel.WRITE,
            category="experience",
            always_confirm=True,
        ),
        ToolDefinition(
            name="experience_update",
            description=(
                "修改经历的内容、类型、适用条件或范围，不改变状态：候选改完仍是候选，"
                "已确认仍是已确认。已否决的不能改，只能遗忘。"
            ),
            args_model=ExperienceUpdateArgs,
            handler=experience_update,
            danger=DangerLevel.WRITE,
            category="experience",
        ),
        ToolDefinition(
            name="experience_forget",
            description=(
                "退役一条经历（任意状态）。之后不再出现在检索结果里，"
                "原文仍留在记忆文件中可人工恢复。"
            ),
            args_model=ExperienceIdArgs,
            handler=forget,
            danger=DangerLevel.WRITE,
            category="experience",
        ),
    ]
