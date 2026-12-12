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
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

_TOKEN = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]")


class MemoryRecord(StrictModel):
    id: str
    text: str
    tags: tuple[str, ...] = ()
    created: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MemoryOp(StrictModel):
    """一行操作日志。文件里存的是事件，`MemoryRecord` 是折叠出来的当前状态。

    `op` 有默认值 `"put"`：`MemoryOp` 之前写下的行没有这个字段，它们就是 put。
    给它默认值而不是"缺字段就特殊处理"，是因为兼容要在**解析层**解决——
    否则每个读文件的地方都得再记一次这条历史。

    `text`/`tags` 有默认值，是为了让墓碑行（`forget`）不必携带已经被丢弃的内容。
    `created` 对 put/update 而言是**记忆的**创建时间而不是事件时间：
    折叠要能还原出与写入时一模一样的记录，否则 reload 一次 `created` 就漂了。
    """

    op: Literal["put", "update", "forget"] = "put"
    id: str
    text: str = ""
    tags: tuple[str, ...] = ()
    created: datetime


def tokenize(text: str) -> list[str]:
    """英文按词、中文按字。

    中文按字切分很粗糙，但比"整句匹配"好得多：用户问"部署方式"时，
    "部署流程"这条记忆应该被召回，两者没有共同的词。
    """
    return [token.lower() for token in _TOKEN.findall(text)]


class MemoryStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._records: list[MemoryRecord] = []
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
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                op = MemoryOp.model_validate_json(line)
            except ValueError:
                # 单行损坏不影响其余记忆：记忆是辅助信息，不该阻断主流程。
                continue
            if op.op == "forget":
                folded.pop(op.id, None)
                continue
            folded[op.id] = MemoryRecord(id=op.id, text=op.text, tags=op.tags, created=op.created)
        self._records = list(folded.values())

    def _append(self, op: MemoryOp) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(op.model_dump_json() + "\n")

    def _index_of(self, memory_id: str) -> int:
        for index, record in enumerate(self._records):
            if record.id == memory_id:
                return index
        raise KeyError(memory_id)

    def remember(self, text: str, tags: tuple[str, ...] = ()) -> MemoryRecord:
        record = MemoryRecord(id=f"m_{secrets.token_hex(4)}", text=text.strip(), tags=tags)
        if not record.text:
            raise ValueError("memory text must not be empty")
        self._append(
            MemoryOp(
                op="put", id=record.id, text=record.text, tags=record.tags, created=record.created
            )
        )
        self._records.append(record)
        return record

    def update(
        self, memory_id: str, text: str | None = None, tags: tuple[str, ...] | None = None
    ) -> MemoryRecord:
        """改一条已存在的记忆。`created` 保持不变：改的是内容，不是"何时记下的"。"""
        if text is None and tags is None:
            raise ValueError("nothing to update")
        index = self._index_of(memory_id)
        current = self._records[index]
        new_text = current.text if text is None else text.strip()
        if not new_text:
            raise ValueError("memory text must not be empty")
        updated = MemoryRecord(
            id=current.id,
            text=new_text,
            tags=current.tags if tags is None else tags,
            created=current.created,
        )
        # 落盘行带上的是**记录**的 created 而非此刻：折叠要能还原出同一个对象。
        self._append(
            MemoryOp(
                op="update",
                id=updated.id,
                text=updated.text,
                tags=updated.tags,
                created=updated.created,
            )
        )
        self._records[index] = updated
        return updated

    def forget(self, memory_id: str) -> None:
        """遗忘一条记忆。只追加墓碑行：原文仍留在文件里，人工可恢复。"""
        index = self._index_of(memory_id)
        self._append(MemoryOp(op="forget", id=memory_id, created=datetime.now(UTC)))
        del self._records[index]

    def all(self) -> list[MemoryRecord]:
        return list(self._records)

    def recent(self, limit: int = 5) -> list[MemoryRecord]:
        return self._records[-limit:][::-1]

    def search(self, query: str, limit: int = 5) -> list[MemoryRecord]:
        terms = tokenize(query)
        if not terms:
            return self.recent(limit)
        wanted = set(terms)
        scored: list[tuple[float, MemoryRecord]] = []
        for record in self._records:
            body = set(tokenize(record.text + " " + " ".join(record.tags)))
            overlap = len(wanted & body)
            if overlap == 0:
                continue
            # 命中率优先于命中量：一条短笔记命中 3 个词，比一条长笔记命中 4/50 个词更相关。
            score = overlap / (len(wanted) ** 0.5)
            scored.append((score, record))
        scored.sort(key=lambda item: (item[0], item[1].created), reverse=True)
        return [record for _, record in scored[:limit]]


class MemorySource(ContextSource):
    name = "memory"

    def __init__(self, store: MemoryStore, *, limit: int = 4, max_chars: int = 2000) -> None:
        self._store = store
        self._limit = limit
        self._max_chars = max_chars
        self._query = ""

    def observe(self, text: str) -> None:
        self._query = text

    def contribute(self) -> SourceBlock | None:
        records = self._store.search(self._query, self._limit) if self._query else self._store.recent(self._limit)
        if not records:
            return None
        lines: list[str] = []
        used = 0
        for record in records:
            line = f"- ({record.created:%Y-%m-%d}) {record.text}"
            if used + len(line) > self._max_chars:
                break
            lines.append(line)
            used += len(line)
        if not lines:
            return None
        return SourceBlock(title="长期记忆", body="\n".join(lines))


def build_memory_tools(store: MemoryStore) -> list[ToolDefinition]:
    from pydantic import BaseModel

    class WriteArgs(BaseModel):
        text: str = Field(description="要记住的事实，一句话说清")
        tags: str = Field(default="", description="逗号分隔的标签")

    class SearchArgs(BaseModel):
        query: str = Field(description="检索关键词")
        limit: int = Field(default=5, ge=1, le=20)

    class UpdateArgs(BaseModel):
        id: str = Field(description="要改的记忆 id（memory_search 的输出里带）")
        text: str | None = Field(default=None, description="新的内容；不改就省略")
        tags: str | None = Field(default=None, description="新的标签，逗号分隔；不改就省略")

    class ForgetArgs(BaseModel):
        id: str = Field(description="要遗忘的记忆 id（memory_search 的输出里带）")

    async def write(ctx: ToolContext, args: WriteArgs) -> ToolOutcome:
        tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
        record = store.remember(args.text, tags)
        return ToolOutcome(content=f"remembered {record.id}", value={"id": record.id})

    async def search(ctx: ToolContext, args: SearchArgs) -> ToolOutcome:
        records = store.search(args.query, args.limit)
        if not records:
            return ToolOutcome(content="(no matching memory)")
        # 带 id 出去：模型要先看得见 id，才指得出要改/删哪一条。
        body = "\n".join(f"- [{r.id}] ({r.created:%Y-%m-%d}) {r.text}" for r in records)
        return ToolOutcome(
            content=body, value={"count": len(records), "ids": [r.id for r in records]}
        )

    async def update(ctx: ToolContext, args: UpdateArgs) -> ToolOutcome:
        tags: tuple[str, ...] | None = None
        if args.tags is not None:
            tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
        try:
            record = store.update(args.id, args.text, tags)
        except KeyError:
            # 找不到就是找不到：顺手新建会让"改错一条"变成"多出一条"。
            return ToolOutcome(
                content=f"memory not found: {args.id}", is_error=True, value={"ok": False}
            )
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True, value={"ok": False})
        return ToolOutcome(content=f"updated {record.id}", value={"id": record.id})

    async def forget(ctx: ToolContext, args: ForgetArgs) -> ToolOutcome:
        try:
            store.forget(args.id)
        except KeyError:
            return ToolOutcome(
                content=f"memory not found: {args.id}", is_error=True, value={"ok": False}
            )
        return ToolOutcome(content=f"forgot {args.id}", value={"id": args.id})

    return [
        ToolDefinition(
            name="memory_write",
            description="把一条值得长期记住的事实写入记忆（跨会话保留）。只写稳定信息，不写过程细节。",
            args_model=WriteArgs,
            handler=write,
            danger=DangerLevel.WRITE,
        ),
        ToolDefinition(
            name="memory_search",
            description="按关键词检索长期记忆。返回的每条前面带 id，可用于 memory_update / memory_forget。",
            args_model=SearchArgs,
            handler=search,
            concurrency_safe=True,
        ),
        ToolDefinition(
            name="memory_update",
            description="修改一条已有记忆的内容或标签（按 memory_search 返回的 id 定位）。",
            args_model=UpdateArgs,
            handler=update,
            danger=DangerLevel.WRITE,
        ),
        ToolDefinition(
            name="memory_forget",
            description="遗忘一条不再成立的记忆（按 memory_search 返回的 id 定位）。之后它不再进入上下文。",
            args_model=ForgetArgs,
            handler=forget,
            danger=DangerLevel.WRITE,
        ),
    ]
