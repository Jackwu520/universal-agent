"""World 能力接缝共享的错误基类、provider 注册表与夹取工具。

web / news / music 三个接缝的 `*Error` 形状相同：`Exception(message, *, status: ActionStatus)`，
由 `status` 决定工具回执里的 `ActionStatus`。各接缝保留自己的类名与 docstring。

三个接缝的 provider 注册表（`register` / `extend` / `has` / `names` / `_pick`）也同一形状，
只有报错文案里的域前缀不同；`ProviderRegistry` 用类属性 `_domain` 驱动前缀，子类只声明
provider 协议、上限参数与业务动作。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.types import ActionStatus, ToolError


class SeamError(Exception):
    """能力接缝可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。"""

    def __init__(self, message: str, *, status: ActionStatus) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class ProviderLike(Protocol):
    """注册表对 provider 的最低要求：稳定 `name` 与声明的 `capabilities`。"""

    name: str
    capabilities: frozenset[str]


class ProviderRegistry[ProviderT: ProviderLike]:
    """按**能力**选 provider 的注册表；报错文案用 `_domain` 做前缀。"""

    _domain: str = ""

    def __init__(self) -> None:
        self._providers: dict[str, ProviderT] = {}

    def register(self, provider: ProviderT, *, replace: bool = False) -> ProviderT:
        if provider.name in self._providers and not replace:
            raise ValueError(f"{self._domain} provider already registered: {provider.name}")
        self._providers[provider.name] = provider
        return provider

    def extend(self, providers: Sequence[ProviderT]) -> list[str]:
        return [self.register(p).name for p in providers]

    def has(self, capability: str) -> bool:
        return any(capability in p.capabilities for p in self._providers.values())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def _pick(self, capability: str) -> ProviderT:
        for provider in self._providers.values():
            if capability in provider.capabilities:
                return provider
        raise ToolError(
            f"{self._domain} {capability} 不可用：没有注册支持它的 provider。已注册的："
            f"{', '.join(self.names()) or '(无)'}",
            code=ErrorCode.TOOL_FAILED,
        )


def clamp_int(value: int | None, *, default: int, lo: int, hi: int) -> int:
    """`None` 取默认值；其余先 `int(value)` 再夹到 `[lo, hi]`。"""
    if value is None:
        return default
    return max(lo, min(int(value), hi))


def clamp_float(value: float | None, *, default: float, lo: float, hi: float) -> float:
    """`None` 取默认值；其余先 `float(value)` 再夹到 `[lo, hi]`。"""
    if value is None:
        return default
    return max(lo, min(float(value), hi))


__all__ = ["ProviderLike", "ProviderRegistry", "SeamError", "clamp_float", "clamp_int"]
