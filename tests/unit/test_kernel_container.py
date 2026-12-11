"""服务容器测试：注册、父子覆盖、惰性工厂、逆序释放、循环依赖。"""

from __future__ import annotations

import pytest

from universal_agent.platform.services.registry.container import (
    ServiceContainer,
    ServiceCycleError,
    ServiceResolutionError,
)


async def test_register_and_resolve_instance() -> None:
    container = ServiceContainer()
    container.register("clock", "frozen")

    assert container.resolve("clock") == "frozen"
    assert "clock" in container


async def test_factory_is_called_once() -> None:
    container = ServiceContainer()
    calls: list[int] = []

    def build(c: ServiceContainer) -> dict[str, int]:
        calls.append(1)
        return {"n": len(calls)}

    container.register_factory("state", build)

    assert container.resolve("state") is container.resolve("state")
    assert len(calls) == 1


async def test_child_overrides_parent_without_mutating_it() -> None:
    root = ServiceContainer()
    root.register("session", "root-session")

    child = root.child("subagent")
    child.register("session", "child-session")

    assert child.resolve("session") == "child-session"
    assert root.resolve("session") == "root-session"


async def test_unresolved_service_raises() -> None:
    container = ServiceContainer()

    with pytest.raises(ServiceResolutionError):
        container.resolve("nothing")

    assert container.try_resolve("nothing") is None


async def test_duplicate_registration_requires_replace() -> None:
    container = ServiceContainer()
    container.register("x", 1)

    with pytest.raises(ValueError, match="already registered"):
        container.register("x", 2)

    container.register("x", 2, replace=True)
    assert container.resolve("x") == 2


async def test_cycle_detection() -> None:
    container = ServiceContainer()
    container.register_factory("a", lambda c: c.resolve("b"))
    container.register_factory("b", lambda c: c.resolve("a"))

    with pytest.raises(ServiceCycleError):
        container.resolve("a")


async def test_aclose_disposes_owned_instances_in_reverse_order() -> None:
    closed: list[str] = []

    class Resource:
        def __init__(self, name: str) -> None:
            self.name = name

        async def aclose(self) -> None:
            closed.append(self.name)

    container = ServiceContainer()
    container.register("first", Resource("first"))
    container.register("second", Resource("second"))

    await container.aclose()

    # 注册的实例不由容器创建，但关闭时仍要释放——顺序按注册逆序。
    assert closed == ["second", "first"]


async def test_child_close_leaves_parent_alive() -> None:
    container = ServiceContainer()
    container.register("shared", object())

    child = container.child()
    await child.aclose()

    assert container.resolve("shared") is not None
