"""偏好工具（P2-2）：preference_list / preference_write / preference_remove。

薄封装，复用 `MemoryStore` 的 preference 记录（kind="preference"）与既有的
作用域可见性、预算与落盘语义。与 `memory_*` 共用同一份数据，互不分裂。
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field

from universal_agent.memory.scope import MemoryScope
from universal_agent.memory.store import (
    PREFERENCE_BUDGET_CHARS,
    MemoryForbidden,
    MemoryInactive,
    MemoryNotFound,
    MemoryRecord,
    MemoryStore,
    preference_line,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


class PreferenceListArgs(BaseModel):
    pass


class PreferenceWriteArgs(BaseModel):
    text: str = Field(
        min_length=1, max_length=500, description="偏好内容（一句可执行的话，≤500 字）"
    )
    id: str = Field(
        default="", description="要修改的偏好 id（来自 preference_list）；省略则新增一条"
    )


class PreferenceRemoveArgs(BaseModel):
    id: str = Field(default="", description="要删除的偏好 id（来自 preference_list）")
    text: str = Field(
        default="",
        description="按内容精确删除（id 与 text 至少给一个；同内容多条时必须给 id）",
    )


def build_preference_tools(
    store: MemoryStore, *, scope: MemoryScope | None = None
) -> list[ToolDefinition]:
    """装配偏好工具；可见作用域与记忆工具共享同一个 `MemoryScope`。"""
    gateway = scope if scope is not None else MemoryScope()

    def _not_found(pid: str) -> ToolOutcome:
        return ToolOutcome(content=f"preference not found: {pid}", is_error=True)

    async def preference_list(ctx: ToolContext, args: PreferenceListArgs) -> ToolOutcome:
        items = store.preferences(scopes=gateway.visible)
        if not items:
            return ToolOutcome(content="（没有偏好记录）", value={"count": 0, "ids": []})
        body = "\n".join(f"- [{item.id}] {item.text}" for item in items)
        return ToolOutcome(
            content=body,
            value={"count": len(items), "ids": [item.id for item in items]},
        )

    async def preference_write(ctx: ToolContext, args: PreferenceWriteArgs) -> ToolOutcome:
        text = args.text.strip()
        if not text:
            return ToolOutcome(content="偏好内容不能为空", is_error=True)
        probe = MemoryRecord(id="m_00000000", text=text, created=datetime.now(UTC))
        if len(preference_line(probe)) + 1 > PREFERENCE_BUDGET_CHARS:
            return ToolOutcome(
                content=(
                    f"这条偏好太长（单条上限 {PREFERENCE_BUDGET_CHARS} 字，含 id 前缀）。"
                    "偏好要短，每轮都会占 system 预算。"
                ),
                is_error=True,
            )
        visible = gateway.visible
        target = args.id.strip()
        try:
            if target:
                existing = next(
                    (item for item in store.preferences(scopes=visible) if item.id == target),
                    None,
                )
                if existing is None:
                    return _not_found(target)
                record = store.update(target, text, None, scopes=visible)
                return ToolOutcome(
                    content=f"updated preference {record.id}",
                    value={"id": record.id, "updated": True},
                )
            record = store.remember(text, (), kind="preference", scopes=visible)
        except MemoryForbidden:
            return ToolOutcome(
                content=f"preference not accessible from the current scope: {target}",
                is_error=True,
            )
        except MemoryInactive:
            return ToolOutcome(
                content=f"preference not active: {target} (forgotten)", is_error=True
            )
        except MemoryNotFound:
            return _not_found(target)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)
        except OSError:
            return ToolOutcome(
                content="preference write failed; nothing was changed", is_error=True
            )
        return ToolOutcome(
            content=f"remembered preference {record.id}", value={"id": record.id, "updated": False}
        )

    async def preference_remove(ctx: ToolContext, args: PreferenceRemoveArgs) -> ToolOutcome:
        pid = args.id.strip()
        target_text = args.text.strip()
        if not pid and not target_text:
            return ToolOutcome(content="需要提供 id 或 text 之一", is_error=True)
        visible = gateway.visible
        items = store.preferences(scopes=visible)
        record: MemoryRecord | None = None
        if pid:
            record = next((item for item in items if item.id == pid), None)
            if record is None:
                return _not_found(pid)
        else:
            matches = [item for item in items if item.text.strip() == target_text]
            if not matches:
                return ToolOutcome(content=f"没有找到内容为 {target_text!r} 的偏好", is_error=True)
            if len(matches) > 1:
                ids = ", ".join(item.id for item in matches)
                return ToolOutcome(
                    content=f"有多条内容相同的偏好（{ids}），请提供 id 精确删除", is_error=True
                )
            record = matches[0]
        try:
            store.forget(record.id, scopes=visible)
        except MemoryForbidden:
            return ToolOutcome(
                content=f"preference not accessible from the current scope: {record.id}",
                is_error=True,
            )
        except MemoryNotFound:
            return _not_found(record.id)
        except OSError:
            return ToolOutcome(
                content="preference remove failed; nothing was changed", is_error=True
            )
        return ToolOutcome(
            content=f"forgot preference {record.id}",
            value={"id": record.id, "removed": True},
        )

    return [
        ToolDefinition(
            name="preference_list",
            description="列出用户偏好（长期生效的回答与工作方式约定，带 id 供修改/删除）。",
            args_model=PreferenceListArgs,
            handler=preference_list,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="memory",
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="preference_write",
            description=(
                "新增或修改一条用户偏好（一句可执行的话，≤500 字）。修改已有偏好时先从 "
                "preference_list 取 id 传入；不传 id 则新增。"
            ),
            args_model=PreferenceWriteArgs,
            handler=preference_write,
            danger=DangerLevel.WRITE,
            category="memory",
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="preference_remove",
            description="删除一条用户偏好：给 id，或按内容精确匹配（多条同内容时必须给 id）。",
            args_model=PreferenceRemoveArgs,
            handler=preference_remove,
            danger=DangerLevel.WRITE,
            category="memory",
            timeout_s=10.0,
        ),
    ]


__all__ = [
    "PreferenceListArgs",
    "PreferenceRemoveArgs",
    "PreferenceWriteArgs",
    "build_preference_tools",
]
