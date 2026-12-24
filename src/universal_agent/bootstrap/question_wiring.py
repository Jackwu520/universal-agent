"""结构化提问的进程内等待表（P1-B `ask_user`）。

与审批的 `UnifiedApprovalBroker` 同一种等待模式（`asyncio.Future` + HTTP resolve），
但**不复用审批表**：审批回答的是"是否允许这个工具"，问答回答的是"用户给出的答案内容"；
混在一起会让"允许一次提问"被误当成"已回答问题"。

生命周期刻意只在进程内：没有未答问题的持久化——进程重启后等待它的那次工具调用
已随轮次消失，旧问题不再可答（前端轮询 `GET /sessions/{id}/questions` 看到空即关闭弹窗）。

fail-closed：超时、取消、会话清理都不产生答案；`resolve` 对未知/已答/长度不符一律
返回 `False` 且不唤醒等待者。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

EVENT_QUESTION_ASKED = "question/asked"
EVENT_QUESTION_ANSWERED = "question/answered"

# 已结束（已回答/超时/取消）的 question_id → session_id 记住最近若干条：
# 用来把"重复回答"判成 409 而不是 404（未知 question_id 才是 404）。
_CLOSED_LIMIT = 256


class QuestionBroker:
    """进程内待答问题表 + future 等待；单事件循环，无需锁。"""

    def __init__(self, *, emit: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self._pending: dict[str, asyncio.Future[list[str]]] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self._by_session: dict[str, set[str]] = {}
        self._closed: dict[str, str] = {}
        self._emit = emit

    def bind_emit(self, emit: Callable[[str, dict[str, Any]], None] | None) -> None:
        """装配/测试可注入通知回调（失败不影响问答主流程）。"""
        self._emit = emit

    def _notify(self, event_type: str, data: dict[str, Any]) -> None:
        emit = self._emit
        if emit is None:
            return
        try:
            emit(event_type, data)
        except Exception:  # pragma: no cover - 通知旁路失败不影响问答本身
            pass

    async def ask(
        self,
        *,
        session_id: str,
        tool_call_id: str,
        questions: list[dict[str, Any]],
        timeout_s: float,
    ) -> dict[str, Any]:
        """发起一次提问并等待回答；超时/取消返回 fail-closed 结果或向上传播取消。"""
        loop = asyncio.get_running_loop()
        question_id = f"q_{secrets.token_hex(5)}"
        future: asyncio.Future[list[str]] = loop.create_future()
        now = datetime.now(UTC)
        record: dict[str, Any] = {
            "session_id": session_id,
            "question_id": question_id,
            "tool_call_id": tool_call_id,
            "questions": questions,
            "created_at": now.isoformat(timespec="seconds"),
            "timeout_at": (now + timedelta(seconds=timeout_s)).isoformat(timespec="seconds"),
        }
        self._pending[question_id] = future
        self._meta[question_id] = record
        self._by_session.setdefault(session_id, set()).add(question_id)
        self._notify(EVENT_QUESTION_ASKED, dict(record))
        try:
            answers = await asyncio.wait_for(future, timeout=timeout_s)
        except TimeoutError:
            self._cleanup(question_id, session_id)
            self._notify(
                EVENT_QUESTION_ANSWERED,
                {**record, "answered": False, "timed_out": True, "answers": []},
            )
            return {"answered": False, "timed_out": True, "answers": []}
        except asyncio.CancelledError:
            self._cleanup(question_id, session_id)
            self._notify(
                EVENT_QUESTION_ANSWERED,
                {
                    **record,
                    "answered": False,
                    "timed_out": True,
                    "cancelled": True,
                    "answers": [],
                },
            )
            raise
        except BaseException:
            self._cleanup(question_id, session_id)
            raise
        self._cleanup(question_id, session_id)
        resolved = list(answers)
        self._notify(
            EVENT_QUESTION_ANSWERED,
            {**record, "answered": True, "timed_out": False, "answers": resolved},
        )
        return {"answered": True, "timed_out": False, "answers": resolved}

    def pending(self, session_id: str) -> list[dict[str, Any]]:
        """该会话当前的待答问题（给前端轮询）。"""
        ids = self._by_session.get(session_id, set())
        result: list[dict[str, Any]] = []
        for question_id in sorted(ids):
            record = self._meta.get(question_id)
            if record is not None:
                result.append(dict(record))
        return result

    def pending_meta(self, question_id: str) -> dict[str, Any] | None:
        record = self._meta.get(question_id)
        return dict(record) if record is not None else None

    def closed_session(self, question_id: str) -> str | None:
        """已结束问题所属会话（重复回答 → 409 用；未知 question_id 返回 None）。"""
        return self._closed.get(question_id)

    def resolve(self, question_id: str, answers: list[str]) -> bool:
        """提交答案并唤醒等待者；未知/已答/长度不符一律 False 且不唤醒。"""
        future = self._pending.get(question_id)
        record = self._meta.get(question_id)
        if future is None or record is None or future.done():
            return False
        expected = len(record.get("questions") or [])
        if len(answers) != expected:
            return False
        future.set_result([str(answer) for answer in answers])
        # 立即从待答表移除：第二个并发答复会在 pending_meta 处落空，经 closed_session 判 409；
        # 等待中的 ask 仍持有 future 引用，在下一个事件循环步进里恢复并返回答案。
        self._cleanup(question_id, record.get("session_id", ""))
        return True

    def cancel_session(self, session_id: str) -> None:
        """会话取消/关闭时清理该会话的待答问题（等待者收到取消，不产生答案）。"""
        for question_id in list(self._by_session.get(session_id, set())):
            future = self._pending.get(question_id)
            if future is not None and not future.done():
                future.cancel()
            self._cleanup(question_id, session_id)

    def _cleanup(self, question_id: str, session_id: str) -> None:
        self._pending.pop(question_id, None)
        self._meta.pop(question_id, None)
        bucket = self._by_session.get(session_id)
        if bucket is not None:
            bucket.discard(question_id)
            if not bucket:
                self._by_session.pop(session_id, None)
        self._closed[question_id] = session_id
        while len(self._closed) > _CLOSED_LIMIT:
            self._closed.pop(next(iter(self._closed)))


__all__ = [
    "EVENT_QUESTION_ANSWERED",
    "EVENT_QUESTION_ASKED",
    "QuestionBroker",
]
