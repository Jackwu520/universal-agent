"""httpx provider：用 MockTransport，不依赖真网络。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.web.providers.http import HttpFetchProvider, is_private_url
from universal_agent.extensions.worlds.web.seam import WebError


def _provider(handler, *, allow_private: bool = False) -> HttpFetchProvider:
    return HttpFetchProvider(
        user_agent="test-agent",
        allow_private=allow_private,
        transport=httpx.MockTransport(handler),
    )


def test_success_extracts_title_and_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><head><title>测试页</title></head><body>"
            "<script>alert(1)</script><p>第一行</p><p>第二行</p></body></html>",
        )

    async def run() -> None:
        page = await _provider(handler).fetch("https://example.com/a", timeout_s=5)
        assert page.status_code == 200
        assert page.title == "测试页"
        assert "第一行" in page.text and "第二行" in page.text
        assert "alert" not in page.text
        assert page.final_url == "https://example.com/a"
        assert page.provider == "http"

    asyncio.run(run())


def test_redirect_records_final_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "/new"})
        return httpx.Response(200, text="<html><body><p>new page</p></body></html>")

    async def run() -> None:
        page = await _provider(handler).fetch("https://example.com/old", timeout_s=5)
        assert page.status_code == 200
        assert page.final_url.endswith("/new")
        assert "new page" in page.text

    asyncio.run(run())


def test_error_status_is_preserved() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<html><body><p>not found</p></body></html>")

    async def run() -> None:
        page = await _provider(handler).fetch("https://example.com/miss", timeout_s=5)
        assert page.status_code == 404
        assert "not found" in page.text

    asyncio.run(run())


def test_gb18030_content_decodes_correctly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content="<html><head><title>中文</title></head><body><p>北京天气</p></body></html>".encode(
                "gb18030"
            ),
            headers={"Content-Type": "text/html; charset=gb18030"},
        )

    async def run() -> None:
        page = await _provider(handler).fetch("https://example.com/cn", timeout_s=5)
        assert "北京天气" in page.text

    asyncio.run(run())


def test_missing_charset_does_not_produce_mojibake() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content="<html><body><p>北京天气</p></body></html>".encode(),
            headers={"Content-Type": "text/html"},
        )

    async def run() -> None:
        page = await _provider(handler).fetch("https://example.com/cn", timeout_s=5)
        assert "北京天气" in page.text

    asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/admin",
        "http://localhost/x",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "file:///etc/passwd",
    ],
)
def test_private_and_non_http_urls_rejected(url: str) -> None:
    async def run() -> None:
        with pytest.raises(WebError) as exc:
            await _provider(lambda _: httpx.Response(200)).fetch(url, timeout_s=5)
        assert exc.value.status is ActionStatus.FAILED

    asyncio.run(run())


def test_allow_private_is_explicit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><p>ok</p></body></html>")

    async def run() -> None:
        provider = _provider(handler, allow_private=True)
        page = await provider.fetch("http://127.0.0.1:8080/", timeout_s=5)
        assert page.status_code == 200

    asyncio.run(run())


def test_timeout_maps_to_timeout_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    async def run() -> None:
        with pytest.raises(WebError) as exc:
            await _provider(handler).fetch("https://example.com/slow", timeout_s=1)
        assert exc.value.status is ActionStatus.TIMEOUT
        assert "1s" in exc.value.message

    asyncio.run(run())


def test_connect_error_maps_to_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    async def run() -> None:
        with pytest.raises(WebError) as exc:
            await _provider(handler).fetch("https://example.com/down", timeout_s=5)
        assert exc.value.status is ActionStatus.UNREACHABLE

    asyncio.run(run())


def test_is_private_url_covers_common_cases() -> None:
    assert is_private_url("http://127.0.0.1/")
    assert is_private_url("http://10.0.0.1/")
    assert is_private_url("http://172.16.0.1/")
    assert is_private_url("http://foo.internal/")
    assert not is_private_url("https://www.weather.com.cn/")
    assert not is_private_url("https://8.8.8.8/")
