"""web_fetch 工具的行为契约：不可信标注、状态映射、失败语义。"""

from __future__ import annotations

import asyncio

import pytest

from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolContext
from universal_agent.extensions.worlds.web.model import WebPage
from universal_agent.extensions.worlds.web.seam import FETCH, WebError, WebSeam
from universal_agent.extensions.worlds.web.tools import UNTRUSTED, FetchArgs, build_web_tools


class FakeFetch:
    name = "fake"
    capabilities = frozenset({FETCH})

    def __init__(self, page: WebPage | None = None, error: WebError | None = None) -> None:
        self.page = page
        self.error = error

    async def fetch(self, url, *, timeout_s, cancel=None) -> WebPage:
        if self.error is not None:
            raise self.error
        assert self.page is not None
        return self.page

    async def search(self, query, *, limit, cancel=None):  # pragma: no cover
        raise NotImplementedError


def _ctx() -> ToolContext:
    return ToolContext(session_id="web-test", turn=1, step=1)


def _page(status: int = 200) -> WebPage:
    return WebPage(
        url="https://example.com/x",
        final_url="https://example.com/x",
        status_code=status,
        title="标题",
        text="正文第一行\n正文第二行",
        chars=14,
        provider="fake",
    )


def test_no_provider_register_no_tools() -> None:
    assert build_web_tools(WebSeam()) == []


def test_tool_registers_only_fetch_capability() -> None:
    seam = WebSeam()
    seam.register(FakeFetch(_page()))
    tools = build_web_tools(seam)
    assert [t.name for t in tools] == ["web_fetch"]


def test_success_is_untrusted_and_structured() -> None:
    async def run() -> None:
        seam = WebSeam()
        seam.register(FakeFetch(_page()))
        tool = build_web_tools(seam)[0]
        result = await tool.handler(_ctx(), FetchArgs(url="https://example.com/x"))

        assert result.content.startswith(UNTRUSTED)
        assert "正文第一行" in result.content
        assert result.action is not None and result.action.status is ActionStatus.SUCCEEDED
        assert result.value["status_code"] == 200  # type: ignore[index]
        assert result.is_error is False

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "expected", "is_error"),
    [
        (200, ActionStatus.SUCCEEDED, False),
        (302, ActionStatus.MISMATCH, False),
        (404, ActionStatus.FAILED, True),
        (500, ActionStatus.FAILED, True),
    ],
)
def test_http_status_maps_to_action_status(status, expected, is_error) -> None:
    async def run() -> None:
        seam = WebSeam()
        seam.register(FakeFetch(_page(status)))
        tool = build_web_tools(seam)[0]
        result = await tool.handler(_ctx(), FetchArgs(url="https://example.com/x"))
        assert result.action is not None and result.action.status is expected
        assert result.is_error is is_error

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (ActionStatus.TIMEOUT, ActionStatus.TIMEOUT),
        (ActionStatus.UNREACHABLE, ActionStatus.UNREACHABLE),
        (ActionStatus.FAILED, ActionStatus.FAILED),
    ],
)
def test_provider_error_maps_to_action_status(status, expected) -> None:
    async def run() -> None:
        seam = WebSeam()
        seam.register(FakeFetch(error=WebError("fail", status=status)))
        tool = build_web_tools(seam)[0]
        result = await tool.handler(_ctx(), FetchArgs(url="https://example.com/x"))
        assert result.is_error is True
        assert result.action is not None and result.action.status is expected
        assert "fail" in result.content

    asyncio.run(run())


def test_empty_body_reports_mismatch_not_silent_success() -> None:
    async def run() -> None:
        page = _page()
        page.text = ""
        page.chars = 0
        seam = WebSeam()
        seam.register(FakeFetch(page))
        tool = build_web_tools(seam)[0]
        result = await tool.handler(_ctx(), FetchArgs(url="https://example.com/x"))
        assert "提不出正文" in result.content

    asyncio.run(run())


def test_tool_description_carries_cheap_first_rule() -> None:
    seam = WebSeam()
    seam.register(FakeFetch(_page()))
    description = build_web_tools(seam)[0].description
    assert "不要用 shell 拼 curl" in description
    assert "untrusted_observation" in description
