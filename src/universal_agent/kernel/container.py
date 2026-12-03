"""显式服务容器。

对应 DSH 的 Cordis `Context`，但只保留我们真正用到的三件事：注册、解析、子作用域。
Python 没有装饰器注入生态，隐式 DI 会让"这个对象从哪来"变成考古，所以这里全部显式。

刻意不做：
- 按类型自动推断依赖（`get_type_hints` + 反射）——运行时错误变成启动期错误是好事，但反射 DI 会让
  循环依赖与可选依赖极难排查。
- 运行时卸载。`DECISIONS.md` D-010：Python 卸载模块不干净，插件靠重启生效。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, TypeVar

T = TypeVar("T")

ServiceKey = str | type[Any]

_MISSING: Any = object()


@dataclass(slots=True)
class _Entry:
    factory: Any = None
    instance: Any = _MISSING
    creating: bool = False


class ServiceResolutionError(LookupError):
    def __init__(self, key: ServiceKey) -> None:
        name = key if isinstance(key, str) else key.__qualname__
        super().__init__(f"service not registered: {name}")


class ServiceCycleError(RuntimeError):
    def __init__(self, key: ServiceKey) -> None:
        name = key if isinstance(key, str) else key.__qualname__
        super().__init__(f"circular service dependency at: {name}")


class ServiceContainer:
    """注册表 + 生命周期。

    解析顺序：本容器 → 父容器。子容器注册同名 key 即覆盖（这是 subagent 隔离 session 的手段），
    但**不会**影响父容器已解析的实例。
    """

    def __init__(self, parent: ServiceContainer | None = None, *, name: str = "root") -> None:
        self.name = name
        self._parent = parent
        self._entries: dict[ServiceKey, _Entry] = {}
        self._owned: list[Any] = []
        self._closed = False

    # —— 注册 ——

    def register(self, key: ServiceKey, instance: Any, *, replace: bool = False) -> None:
        """注册现成实例，容器**接管其生命周期**（关闭时调用 `aclose()` / `close()`）。

        同一个实例不要在父子两层容器重复注册，否则会被释放两次。
        """
        self._assert_open()
        if key in self._entries and not replace:
            raise ValueError(f"service already registered: {self._label(key)}")
        self._entries[key] = _Entry(instance=instance)
        self._owned.append(instance)

    def register_factory(
        self,
        key: ServiceKey,
        factory: Any,
        *,
        replace: bool = False,
    ) -> None:
        """注册惰性单例。factory 接收**拥有该注册的容器**，因此能解析父容器的服务。"""
        self._assert_open()
        if not callable(factory):
            raise TypeError(f"factory must be callable: {self._label(key)}")
        if key in self._entries and not replace:
            raise ValueError(f"service already registered: {self._label(key)}")
        self._entries[key] = _Entry(factory=factory)

    # —— 解析 ——

    def resolve(self, key: ServiceKey) -> Any:
        entry = self._entries.get(key)
        if entry is None:
            if self._parent is not None:
                return self._parent.resolve(key)
            raise ServiceResolutionError(key)
        if entry.instance is not _MISSING:
            return entry.instance
        if entry.creating:
            raise ServiceCycleError(key)
        entry.creating = True
        try:
            instance = entry.factory(self)
        finally:
            entry.creating = False
        entry.factory = None
        entry.instance = instance
        self._owned.append(instance)
        return instance

    def try_resolve(self, key: ServiceKey) -> Any | None:
        try:
            return self.resolve(key)
        except ServiceResolutionError:
            return None

    def __contains__(self, key: ServiceKey) -> bool:
        if key in self._entries:
            return True
        return self._parent is not None and key in self._parent

    def child(self, name: str = "scope") -> ServiceContainer:
        return ServiceContainer(parent=self, name=name)

    # —— 生命周期 ——

    async def aclose(self) -> None:
        """逆序释放本容器注册或创建的实例。父容器的实例不归子容器管。

        同时支持 `aclose()` 与同步 `close()`：很多库只提供后者，强迫它们适配只会逼出包装类。
        """
        if self._closed:
            return
        self._closed = True
        while self._owned:
            instance = self._owned.pop()
            await _dispose(instance)

    def _assert_open(self) -> None:
        if self._closed:
            raise RuntimeError(f"container already closed: {self.name}")

    @staticmethod
    def _label(key: ServiceKey) -> str:
        return key if isinstance(key, str) else key.__qualname__


async def _dispose(instance: Any) -> None:
    aclose = getattr(instance, "aclose", None)
    if callable(aclose):
        result = aclose()
        if inspect.isawaitable(result):
            await result
        return
    close = getattr(instance, "close", None)
    if callable(close):
        result = close()
        if inspect.isawaitable(result):
            await result
