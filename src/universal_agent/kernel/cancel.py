"""取消令牌。

Python 的 `asyncio.Task.cancel()` 只告诉你"有人取消了"，不告诉你是谁、为什么。
在 Agent Runtime 里这三件事必须区分：

- 用户按了停止      → `USER`      → `turn/end{aborted}`，半截内容仍要落盘
- 父 agent 收敛     → `PARENT`    → 子 agent 静默退出，不上报为错误
- 宿主关闭 / 进程退出 → `DISPOSED` → 尽快 flush 日志，不再发起新 step
- 插件拦截器中止     → `HOOK`      → 带上 reason，写进 turn/end

铁律（照抄 DSH）：**cause 只在触发取消之前写入，且第一个 cause 不可被覆盖**。
所有 `except` 分支判断"是不是取消"只能看 `token.cause`，不能看异常类型——
否则用户取消与真正的失败会被混为一谈。
"""

from __future__ import annotations

import asyncio
import weakref
from enum import StrEnum
from typing import Self


class CancelCause(StrEnum):
    USER = "user"
    PARENT = "parent"
    DISPOSED = "disposed"
    HOOK = "hook"


class Cancelled(BaseException):
    """取消信号。

    刻意继承 `BaseException`：`except Exception` 遍布各种清理代码，取消若被它们吞掉，
    会出现"日志显示已完成、实际什么都没做"的半死状态。想捕获取消必须显式写 `except Cancelled`。
    """

    def __init__(self, token: CancelToken, message: str | None = None) -> None:
        self.token = token
        self.cause = token.cause
        super().__init__(message or f"cancelled by {token.cause}")

    def __str__(self) -> str:
        return f"cancelled:{self.cause}"


class CancelToken:
    """一次性、幂等的取消令牌，支持父子级联。"""

    __slots__ = ("__weakref__", "_cause", "_children", "_event", "_reason")

    def __init__(
        self,
        *,
        parent: CancelToken | None = None,
        cause: CancelCause | None = None,
        reason: str | None = None,
    ) -> None:
        self._event = asyncio.Event()
        self._cause: CancelCause | None = None
        self._reason: str | None = None
        self._children: weakref.WeakSet[CancelToken] = weakref.WeakSet()
        if parent is not None:
            if parent.cancelled:
                self.cancel(CancelCause.PARENT, reason=parent.reason)
            else:
                parent._children.add(self)
        if cause is not None:
            self.cancel(cause, reason=reason)

    # —— 只读视图 ——

    @property
    def cause(self) -> CancelCause | None:
        return self._cause

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    # —— 触发 ——

    def cancel(self, cause: CancelCause = CancelCause.USER, *, reason: str | None = None) -> None:
        """幂等：重复调用保留第一个 cause。

        先写 cause 再 set event —— 顺序反了，等待方醒来时可能读到 `cause=None`。
        """
        if self._event.is_set():
            return
        self._cause = cause
        self._reason = reason
        self._event.set()
        for child in list(self._children):
            child.cancel(CancelCause.PARENT, reason=f"parent cancelled ({cause})")
        self._children.clear()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise Cancelled(self)

    async def wait(self) -> None:
        """挂起到被取消。已取消则立即返回（不抛异常，供清理路径使用）。"""
        await self._event.wait()

    async def sleep(self, seconds: float) -> None:
        """可被取消的 sleep。取消时抛 `Cancelled` 而不是 `TimeoutError`。

        重试退避必须用它：等待期间用户按停止要能立刻生效。
        """
        if self._event.is_set():
            raise Cancelled(self)
        try:
            await asyncio.wait_for(self._event.wait(), timeout=seconds)
        except TimeoutError:
            return
        raise Cancelled(self)

    def child(self) -> Self:
        return type(self)(parent=self)
