"""Memory：跨会话的长期笔记。

三个刻意的取舍：

1. **文件是唯一事实**（JSONL，追加写）。没有向量库：V1 的检索是关键词打分，
   这能在几百条笔记上给出可解释的结果；引入 embedding 会带来"为什么它没检索到"的
   不可解释性，而那时还没有评估手段。
2. **写入是显式的**。模型必须调 `memory_write`，Runtime 不会偷偷把对话存成记忆——
   自动记忆的失败模式是"记住了错误的东西，且永远在上下文里"。
3. **注入有上限**。每次只注入最相关的几条。记忆无限增长会把上下文预算吃光，
   而这个代价是静默的（表现为"模型开始忘事"）。
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path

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
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                self._records.append(MemoryRecord.model_validate_json(line))
            except ValueError:
                # 单行损坏不影响其余记忆：记忆是辅助信息，不该阻断主流程。
                continue

    def remember(self, text: str, tags: tuple[str, ...] = ()) -> MemoryRecord:
        record = MemoryRecord(id=f"m_{secrets.token_hex(4)}", text=text.strip(), tags=tags)
        if not record.text:
            raise ValueError("memory text must not be empty")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(record.model_dump_json() + "\n")
        self._records.append(record)
        return record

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

    async def write(ctx: ToolContext, args: WriteArgs) -> ToolOutcome:
        tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
        record = store.remember(args.text, tags)
        return ToolOutcome(content=f"remembered {record.id}", value={"id": record.id})

    async def search(ctx: ToolContext, args: SearchArgs) -> ToolOutcome:
        records = store.search(args.query, args.limit)
        if not records:
            return ToolOutcome(content="(no matching memory)")
        body = "\n".join(f"- ({r.created:%Y-%m-%d}) {r.text}" for r in records)
        return ToolOutcome(content=body, value={"count": len(records)})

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
            description="按关键词检索长期记忆。",
            args_model=SearchArgs,
            handler=search,
            concurrency_safe=True,
        ),
    ]
