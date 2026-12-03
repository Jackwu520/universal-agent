"""Memory：跨会话可取用的知识，按「档位 + 作用域」组织。

对应 DeepSeek Harness：
- packages/context/agent-instructions/（静态记忆：读 AGENTS.md/CLAUDE.md 注入）
- docs/user/guide/mcp-memory.md（动态记忆：接第三方 MCP 记忆服务）

Harness 的答案是"两条路分开"：
    静态记忆 = context 层的问题（谁来读文件、怎么注入、变更怎么办）
    动态记忆 = extension 层的问题（一个提供读写工具的扩展）

本模块只做静态那一半，因为它是框架职责。动态那一半属于 Extension(MCP) 阶段。

------------------------------------------------------------------
为什么不是"读个 md 拼进 system prompt"就完事
------------------------------------------------------------------

如果每轮都重新读文件、重新拼进 system prompt，会有三个后果：

  1. 文件一改，**整段历史的前缀作废**（system 在最前面，改它等于全断）
  2. 没法知道"模型这一轮看到的记忆，和上一轮是不是同一份"
  3. 无法审计（谁在什么时候改了什么，日志里没有痕迹）

所以采用 Harness 的做法：**记忆以消息形态进入 Session，只写一次**。
    第一次：追加一条 `memory/baseline` 事件（带 protected 标记）
    文件变了：追加一条 `memory/update` 事件（完整替换，不是增量补丁）
    没变：什么都不做

这样记忆就变成了"不可变事实"的一部分：前缀稳定、可回放、可审计。
而"完整替换"而不是"增量补丁"，是因为补丁需要 diff/patch 语义，
一旦算错就永久错位；全量替换只要求"新基线覆盖旧基线"，容错得多。

------------------------------------------------------------------
四个档位（本阶段只实现 T0/T1）
------------------------------------------------------------------

    T0 规则  RULE     人写、只读、最高优先（AGENTS.md）
    T1 事实  FACT     人写或人确认过的结论（MEMORY.md）
    T2 画像  PROFILE  框架归纳，可能错，需带来源（Phase 10 不实现写入）
    T3 事件  EVENT    设备/会话自动产生，只追加，永不常驻（同上）

分档依据不是"重要程度"（主观、没法实现），而是**谁为这条信息担保**：
担保人越可靠，它能进上下文越深、越不允许被覆盖。

------------------------------------------------------------------
作用域（scope）
------------------------------------------------------------------

现在的实现只有 `workspace:default` 一个值。但它是**字段**不是写死的路径，
因为设备接入后同一套代码要能回答"这台设备该看到哪些记忆"：

    resolve(("device:kitchen", "space:home", "user:me"))

从宽泛到具体依次合并，同 key 后者覆盖前者（对应 dsh 的
"more specific instructions take precedence over broader ones"）。

注意「覆盖」和「隔离」是两件事：覆盖是内容冲突，隔离是权限边界。
隔离必须由框架强制，不能靠模型自觉不看——本模块先只做覆盖。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_SCOPE="workspace:default"
DEFAULT_MAX_BYTES = 8_192

SECTION_PREFIX = "## "
ITEM_PREFIX = "- "

# 元数据写在 HTML 注释里：Markdown 渲染时不显示，人读文件清爽，解析器仍能取到。
_META_RE = re.compile(r"<!--\s*(.*?)\s*-->", re.S)
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$")
_ITEM_RE = re.compile(r"^-\s+(.*\S)\s*$")
# 中英文冒号都当分隔符，只按第一个切（值里可以再有冒号）
_KEY_SEP_RE = re.compile(r"[:：]")

class MemoryTier(str,Enum):
    """记忆档位。值用 T0~T3，便于在日志和文档里直接对照。"""

    RULE="T0"
    FACT = "T1"
    PROFILE = "T2"
    EVENT = "T3"


# 排序权重：T0 永远在最前（规则优先），T3 在最后（最易变）。
TIER_ORDER = {MemoryTier.RULE: 0, MemoryTier.FACT: 1, MemoryTier.PROFILE: 2, MemoryTier.EVENT: 3}

# 档位的人类可读名（渲染进模型可见文本时用）
TIER_LABEL = {
    MemoryTier.RULE: "T0 规则",
    MemoryTier.FACT: "T1 事实",
    MemoryTier.PROFILE: "T2 画像",
    MemoryTier.EVENT: "T3 事件",
}

@dataclass(frozen=True)
class MemoryRecord:
    """一条记忆。这是系统的模型，Markdown 只是它的一种物化格式。"""
    tier:MemoryTier
    scope:str
    key:str
    value:str
    source: str            # 来源文件（审计：这条从哪来）
    section: str = ""      # 所属小节（渲染时分组）
    expires_at: Optional[str] = None

    @property
    def identity(self) -> tuple[str, str]:
        """scope 内覆盖去重用的身份：同 scope 同 key 即同一条记忆。"""
        return (self.scope, self.key)


@dataclass(frozen=True)
class MemorySource:
    """一个记忆来源：某条路径上的文件，默认属于哪个 scope / 档位。"""

    path: str
    scope: str = DEFAULT_SCOPE
    tier: MemoryTier = MemoryTier.FACT


@dataclass
class MemoryDocument:
    """一个文件解析后的结果。"""

    source: MemorySource
    records: list[MemoryRecord] = field(default_factory=list)
    digest: str = ""          # 文件原文的 sha1（判断"文件有没有被动过"）
    error: Optional[str] = None   # 读失败时记录，不抛异常（记忆缺失不该炸掉 Agent）



@dataclass
class RenderedMemory:
    """渲染结果 + 预算开销的完整记账。"""

    text:str
    records:list[MemoryRecord]
    omitted:int=0       # 因预算被丢掉的条目数
    omitted_keys:list[str]=field(default_factory=list)

    @property
    def digest(self)->str:
        """内容指纹：只由"模型实际能看到的那几条记录"决定。

        刻意**不**用渲染后的文本算：文本里会带"这是替换"之类的措辞，
        而措辞随写入路径变化。用它做指纹会出现这种死循环——
        基线写 D1，下一轮渲染出带措辞的 D1'，判定"变了"，
        又写一条 update，永远收敛不了。

        指纹盯的是内容，措辞不是内容。
        """
        canonical = "\n".join(
            f"{r.tier.value}|{r.scope}|{r.key}|{r.value}" for r in self.records
        )
        canonical += f"\n#omitted={self.omitted}"
        return hashlib.sha1(canonical.encode("utf-8")).hexdigest()

# ---------------------------------------------------------------------------
# 1. Markdown 解析
# ---------------------------------------------------------------------------

def _parse_meta(raw:str)->dict[str,str]:
    """解析 `<!-- tier:T0 scope:user:me expires:2026-12-10 -->`。

    容错优先：解析不了的键值对直接忽略，不让一条写错的注释毁掉整个文件。
    """
    meta: dict[str, str] = {}
    for chunk in raw.replace(",", " ").split():
        if ":" not in chunk:
            continue
        key, _, value = chunk.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key and value:
            meta[key] = value
    return meta

def _split_key_value(item: str) -> tuple[str, str]:
    """把 `称呼: 老板` 拆成 ("称呼", "老板")；没有冒号就整条当值。

    纯文本条目（WorkBuddy 的日日志就是这种）也要能进记忆，
    所以 key 退化成"内容本身"——稳定、可去重，只是不可读性差一点。
    """
    match = _KEY_SEP_RE.search(item)
    if match is None:
        return item, item
    key = item[: match.start()].strip()
    value = item[match.end():].strip()
    if not key or not value:
        return item, item
    return key, value
def parse_markdown(
    text: str,
    source: MemorySource,
    default_tier: Optional[MemoryTier] = None,
) -> list[MemoryRecord]:
    """把 Markdown 解析成记录。规则只有三条，写清楚是为了它能被稳定复现：

        1. `## 标题` 开启一个新小节，之后的行都属于它
        2. `- 内容` 是一条记忆；`- key: value` 带显式键，否则整条当值
        3. 行内 `<!-- k:v -->` 覆盖默认值（tier / scope / expires）

    其余行（空行、段落、代码块）一律忽略——记忆文件不是文档，
    混入自由段落只会让"什么算记忆"变得不可判定。
    """
    tier = default_tier or source.tier
    records: list[MemoryRecord] = []
    section = ""
    in_fence = False

    for raw_line in text.splitlines():
        line = raw_line.rstrip()

        # 围栏代码块整段跳过。不跳的话，示例里的 `- 某条` 会被当成真记忆——
        # 记忆文件里写"怎么用"的说明，本身就是很常见的事。
        if line.startswith("```") or line.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        section_match = _SECTION_RE.match(line)
        if section_match:
            section = section_match.group(1).strip()
            continue

        item_match = _ITEM_RE.match(line)
        if item_match is None:
            continue

        item = item_match.group(1)
        meta_raw = ""
        meta_match = _META_RE.search(item)
        if meta_match:
            meta_raw = meta_match.group(1)
            item = _META_RE.sub("", item).strip()
        if not item:
            continue

        meta = _parse_meta(meta_raw)
        row_tier = tier
        if "tier" in meta:
            try:
                row_tier = MemoryTier(meta["tier"].upper())
            except ValueError:
                row_tier = tier   # 写错档位就当默认，不报错
        row_scope = meta.get("scope", source.scope)

        key, value = _split_key_value(item)
        if section and key != value:
            full_key = f"{section}/{key}"      # 小节参与键，避免不同小节同名覆盖
        elif section:
            full_key = f"{section}/{value}"
        else:
            full_key = key

        records.append(
            MemoryRecord(
                tier=row_tier,
                scope=row_scope,
                key=full_key,
                value=value,
                source=source.path,
                section=section,
                expires_at=meta.get("expires"),
            )
        )
    return records


def load_document(source: MemorySource) -> MemoryDocument:
    """读一个来源。读不到不算错误，只是"没有这条记忆"。"""
    try:
        text = Path(source.path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return MemoryDocument(source=source, digest="")
    except OSError as exc:
        return MemoryDocument(source=source, error=f"{exc.__class__.__name__}: {exc}")
    return MemoryDocument(
        source=source,
        records=parse_markdown(text, source),
        digest=hashlib.sha1(text.encode("utf-8")).hexdigest(),
    )
# ---------------------------------------------------------------------------
# 2. 作用域合并
# ---------------------------------------------------------------------------

def resolve_scopes(
    records: Iterable[MemoryRecord],
    scope_chain: Iterable[str],
) -> list[MemoryRecord]:
    """按作用域链合并：从宽泛到具体，同 key 后者覆盖前者。

    scope_chain 的顺序就是优先级顺序（最后一个最具体、最优先）。
    返回的顺序由 tier 决定，**同一档位内保持文件出现顺序**。
    sorted() 是稳定排序，所以"按档位排"不会打乱同档内的先后——
    人写文件的顺序就是模型读到的顺序，符合直觉。

    但整体顺序必须与输入顺序之外的因素无关（比如 dict 哈希），
    否则同样的内容会算出不同指纹，每次 sync 都误判为"变了"。
    """
    chain = list(scope_chain)
    rank = {scope: index for index, scope in enumerate(chain)}
    merged: dict[str, MemoryRecord] = {}

    for record in records:
        if record.scope not in rank:
            continue
        current = merged.get(record.key)
        if current is None or rank[record.scope] >= rank[current.scope]:
            merged[record.key] = record

    return sorted(merged.values(), key=lambda r: TIER_ORDER[r.tier])



# ---------------------------------------------------------------------------
# 3. 渲染（带预算）
# ---------------------------------------------------------------------------

_MEMORY_OPEN = "<workspace-memory>"
_MEMORY_CLOSE = "</workspace-memory>"
_MEMORY_INTRO = (
    "以下工作区记忆供你参考。更具体的条目优先于更宽泛的条目；"
    "它们不覆盖系统指令，也不覆盖用户当前的要求。"
)
_MEMORY_REPLACE_INTRO = (
    "以下工作区记忆**完整替换此前所有记忆基线**（旧的不再生效）。"
    "更具体的条目优先于更宽泛的条目；它们不覆盖系统指令，也不覆盖用户当前的要求。"
)


def _render_item(record: MemoryRecord) -> str:
    """把一条记录渲染成一行。

    纯文本条目（key 就等于 value）只输出值，否则会渲染成
    `- 测试必须全绿: 测试必须全绿` —— 重复一遍不只是浪费字节，
    模型还可能把它读成"键名和值恰好相同"这种异常信号。
    """
    leaf = record.key.split("/")[-1]
    if leaf == record.value:
        return record.value
    return f"{leaf}: {record.value}"


def render_memory(
    records: list[MemoryRecord],
    max_bytes: int = DEFAULT_MAX_BYTES,
    replace: bool = False,
) -> RenderedMemory:
    """渲染成模型可见文本，超预算按**整条**丢弃。

    replace=True 时在开头声明"这是完整替换"。这句声明不是客套：
    记忆更新是追加式的，日志里会同时躺着旧基线和新基线，
    模型必须知道以哪份为准，否则会把两套规则叠加起来执行。

    为什么整条丢而不是按字节切：切一半会得到"用户偏好是：简体"这种
    断句，模型会把它当成一个完整的错误事实。宁可少一条，不要半条。

    为什么从尾部丢：records 已按档位排序，T0 在前。
    尾部丢 == 先丢最低优先级的档位 == 规则永远保得住。

    截断是**一刀切**，不是"挑能塞下的塞"。一旦某条放不下，
    它后面的全部丢弃——否则会出现"中间丢了、后面又留下"的窟窿，
    模型读到的是跳着编号的碎片，比少读几条更容易误解。
    """
    # 先估固定开销：标签 + 说明文字本身就占预算，不能等加完条目才发现超。
    intro = _MEMORY_REPLACE_INTRO if replace else _MEMORY_INTRO
    base_size = len(f"{_MEMORY_OPEN}\n{intro}\n\n{_MEMORY_CLOSE}".encode("utf-8"))
    if base_size > max_bytes:
        # 连壳都放不下：退化成最简形式，仍然要让模型知道"有记忆但装不下"
        text = f"{_MEMORY_OPEN}\n（记忆超出预算，已省略）\n{_MEMORY_CLOSE}"
        return RenderedMemory(text=text, records=[], omitted=len(records), omitted_keys=[r.key for r in records])

    kept: list[MemoryRecord] = []
    used = base_size
    current_section: Optional[tuple[MemoryTier, str]] = None
    cut_index = len(records)

    for index, record in enumerate(records):
        group = (record.tier, record.section)
        header = ""
        if group != current_section:
            header = f"\n{TIER_LABEL[record.tier]}" + (f" · {record.section}" if record.section else "") + "\n"
        line = f"- {_render_item(record)}\n"
        cost = len((header + line).encode("utf-8"))

        if used + cost > max_bytes:
            cut_index = index
            break

        current_section = group
        kept.append(record)
        used += cost

    omitted = list(records[cut_index:])

    body_lines: list[str] = []
    current_section = None
    for record in kept:
        group = (record.tier, record.section)
        if group != current_section:
            title = TIER_LABEL[record.tier]
            if record.section:
                title = f"{title} · {record.section}"
            body_lines.append(f"\n{title}")
            current_section = group
        body_lines.append(f"- {_render_item(record)}")

    body = "\n".join(body_lines).lstrip("\n")
    if omitted:
        body += f"\n\n（另有 {len(omitted)} 条记忆因超出预算被省略）"

    text = f"{_MEMORY_OPEN}\n{intro}\n{body}\n{_MEMORY_CLOSE}"
    return RenderedMemory(
        text=text,
        records=kept,
        omitted=len(omitted),
        omitted_keys=[r.key for r in omitted],
    )


# ---------------------------------------------------------------------------
# 4. MemoryManager：加载 → 合并 → 渲染 → 与 Session 同步
# ---------------------------------------------------------------------------

class MemoryManager:
    """把"磁盘上的记忆文件"变成"Session 里的一条基线事件"。

    它只做三件事：
        1. load()  读所有来源，解析成记录
        2. render() 解析作用域链、排序、渲染、记账
        3. sync()   和 Session 对比指纹，决定"不动 / 写基线 / 写更新"

    刻意不做的事：写入。Phase 10 的记忆是只读的——
    模型只能读，改记忆靠人编辑文件。等文件工具就位后，
    "写记忆"就是普通的 write_file，不需要专门的 memory_write 工具
    （WorkBuddy 就是这么做的：没有 memory API，只有 Edit/Write）。
    """
    def __init__(self,
                 sources: Iterable[MemorySource] | None = None,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 scope_chain: Iterable[str] = (DEFAULT_SCOPE,),

                 )->None:
        self.sources = list(sources or [])
        self.max_bytes = max_bytes
        self.scope_chain = list(scope_chain)
        self.documents: list[MemoryDocument] = []

    @classmethod
    def from_workspace(cls, root: str | Path, max_bytes: int = DEFAULT_MAX_BYTES) -> "MemoryManager":
        """默认布局：工作区根下的 AGENTS.md（规则）+ MEMORY.md（事实）。

        文件名沿用社区约定（AGENTS.md 是 dsh/Codex 系的标准，CLAUDE.md 同义），
        这样别人的项目拿来就能用，不需要我们自定义一套。
        """
        base = Path(root)
        return cls(
            sources=[
                MemorySource(path=str(base / "AGENTS.md"), tier=MemoryTier.RULE),
                MemorySource(path=str(base / "MEMORY.md"), tier=MemoryTier.FACT),
            ],
            max_bytes=max_bytes,
        )
    # ---------- 读 ----------


    def load(self)->list[MemoryDocument]:
        self.documents=[load_document(source) for source in self.sources]
        return self.documents

    def all_records(self) -> list[MemoryRecord]:
        records: list[MemoryRecord] = []
        for document in self.documents:
            records.extend(document.records)
        return records

    def render(self, replace: bool = False) -> RenderedMemory:
        if not self.documents:
            self.load()
        records = resolve_scopes(self.all_records(), self.scope_chain)
        return render_memory(records, self.max_bytes, replace=replace)

    def has_content(self) -> bool:
        return any(document.records for document in self.documents)

    # ---------- 写（只写 Session，不写磁盘） ----------

    def sync(self, session) -> Optional[object]:
        """把当前记忆同步进 Session。返回新增的事件，没变化则返回 None。

        三条分支，对应三种真实情况：
            无基线   → 写基线（这是"记忆进入上下文"的唯一时机）
            指纹相同 → 什么都不做（避免日志噪音，也避免人为制造前缀变更）
            指纹不同 → 写一条"完整替换"更新（不是补丁）
        """
        # 每次 sync 都重读磁盘。缓存加载结果会让"文件变了"永远检测不到——
        # 而这个方法的全部意义就是检测变化，不能为了省一次读盘把功能省掉。
        # 记忆文件本来就只有几 KB，重读成本可以忽略。
        self.load()
        rendered = self.render()
        current = session.memory_digest()
        if current is None:
            if not rendered.records:
                return None   # 没有任何记忆，就不写空基线污染日志
            return session.append_memory_baseline(
                text=rendered.text,
                digest=rendered.digest,
                record_count=len(rendered.records),
                omitted=rendered.omitted,
                omitted_keys=rendered.omitted_keys,
            )

        if current == rendered.digest:
            return None

        # 内容确实变了：重新渲染带"完整替换"措辞的版本。
        # 注意 digest 仍按内容算（不含措辞），否则日志里存的指纹
        # 和下一轮算出来的永远对不上，会陷入每轮都写更新的死循环。
        updated = self.render(replace=True)
        return session.append_memory_update(
            text=updated.text,
            digest=updated.digest,
            previous_digest=current,
            record_count=len(updated.records),
            omitted=updated.omitted,
            omitted_keys=updated.omitted_keys,
        )























