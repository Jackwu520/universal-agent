"""Web 接缝：定义与实现分开，无 provider 直接报错。"""

from __future__ import annotations

import asyncio

import pytest

from universal_agent.kernel.cancel import (
    Cancelled,
    CancelToken,
)
from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolError
from universal_agent.extensions.worlds.web.model import WebHit, WebPage
from universal_agent.extensions.worlds.web.seam import FETCH, SEARCH, WebError, WebSeam


class FakeFetch:
    name = "fake-fetch"
    capabilities = frozenset({FETCH})

    def __init__(self, page: WebPage | None = None) -> None:
        self.page = page or WebPage(
            url="https://example.com/a",
            final_url="https://example.com/a",
            status_code=200,
            title="A",
            text="x" * 100,
            chars=100,
            provider=self.name,
        )
        self.calls: list[dict[str, object]] = []

    async def fetch(self, url, *, timeout_s, cancel=None) -> WebPage:
        self.calls.append({"url": url, "timeout_s": timeout_s})
        return self.page

    async def search(self, query, *, limit, cancel=None) -> list[WebHit]:
        raise NotImplementedError


class FakeSearch:
    name = "fake-search"
    capabilities = frozenset({SEARCH})

    async def fetch(self, url, *, timeout_s, cancel=None) -> WebPage:
        raise NotImplementedError

    async def search(self, query, *, limit, cancel=None) -> list[WebHit]:
        return [
            WebHit(title=f"hit{i}", url=f"https://e.com/{i}", provider=self.name)
            for i in range(limit + 3)
        ]


def test_no_provider_fails_closed() -> None:
    seam = WebSeam()
    assert seam.has(FETCH) is False
    with pytest.raises(ToolError, match="不可用"):

        async def run() -> None:
            await seam.fetch("https://example.com")

        asyncio.run(run())


def test_provider_selection_is_by_capability_not_order() -> None:
    async def run() -> None:
        seam = WebSeam()
        seam.extend([FakeFetch(), FakeSearch()])
        assert seam.has(FETCH) and seam.has(SEARCH)
        assert (await seam.search("q", limit=2))[0].title == "hit0"
        assert len(await seam.search("q", limit=2)) == 2  # 上限在接缝处裁
        await seam.fetch("https://example.com")
        assert seam.names() == ("fake-fetch", "fake-search")

    asyncio.run(run())


def test_result_is_clamped_at_seam() -> None:
    async def run() -> None:
        seam = WebSeam(max_chars=20)
        seam.register(FakeFetch())
        page = await seam.fetch("https://example.com/a", max_chars=10)
        assert page.text == "x" * 10
        assert page.chars == 10
        assert page.truncated is True

        page2 = await seam.fetch("https://example.com/a")  # 用默认上限
        assert page2.chars == 20
        assert page2.truncated is True

    asyncio.run(run())


def test_timeout_is_clamped() -> None:
    async def run() -> None:
        provider = FakeFetch()
        seam = WebSeam(default_timeout_s=8.0)
        seam.register(provider)
        await seam.fetch("https://example.com/a", timeout_s=100)
        assert provider.calls[0]["timeout_s"] == 30.0
        await seam.fetch("https://example.com/a", timeout_s=0)
        assert provider.calls[1]["timeout_s"] == 1.0

    asyncio.run(run())


def test_cancel_propagates_to_provider() -> None:
    class CancelAware(FakeFetch):
        async def fetch(self, url, *, timeout_s, cancel=None) -> WebPage:
            assert cancel is not None
            cancel.raise_if_cancelled()
            return self.page

    async def run() -> None:
        seam = WebSeam()
        seam.register(CancelAware())
        token = CancelToken()
        token.cancel()
        with pytest.raises(Cancelled):
            await seam.fetch("https://example.com", cancel=token)

    asyncio.run(run())


def test_duplicate_provider_rejected_unless_replace() -> None:
    seam = WebSeam()
    seam.register(FakeFetch())
    with pytest.raises(ValueError, match="already registered"):
        seam.register(FakeFetch())
    seam.register(FakeFetch(), replace=True)
    assert seam.names() == ("fake-fetch",)


def test_web_error_carries_action_status() -> None:
    exc = WebError("站点不可达", status=ActionStatus.UNREACHABLE)
    assert exc.status is ActionStatus.UNREACHABLE
    assert exc.message == "站点不可达"
