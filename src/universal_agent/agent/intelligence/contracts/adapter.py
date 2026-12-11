"""Provider 适配器契约。

**唯一方法 `stream()`**，且必须是异步生成器：同步返回 list 就等于放弃首字延迟。
`cancel` 是可选的——传进来就必须在每个可阻塞点上检查，否则用户按停止要等到下一个 token 才生效。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from universal_agent.agent.intelligence.contracts.types import LlmRequest, StreamChunk
from universal_agent.agent.kernel.types.cancel import CancelToken


@runtime_checkable
class LlmAdapter(Protocol):
    name: str

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        """流式请求。实现方负责：HTTP 生命周期、SSE 解析、错误分类、取消检查。"""
        ...
