"""可插拔的 web 搜索 provider（D6 适配层）。

两种模式，同一个 `WebSearchProvider` 形状：

- `local`：仅在显式开发测试模式（`UA_WEB_SEARCH_PROVIDER=local` 且
  `UA_DEV_TEST_MODE=1`）才返回**本地固定响应**，零网络外发。它只验证
  "配置 → 接缝 → 工具 → 结果规范"这条链路，绝不代表线上搜索可用；
  结果标 `simulated=true`，生产未配置搜索时按 `NOT_CONFIGURED` 失败关闭；
- `http`：按配置把查询 POST 到外部端点，key 只从环境变量名读取，
  不写死凭据、不回显到日志。线上服务未指定时**不得**走这个模式。

失败按 `SearchFailureReason` 归因（零结果 / 认证失败 / 限流 / 超时 / 解析失败 /
可重试读取错误 / 边界拒绝），只有**可重试读取错误**做有界退避；认证失败、
限流、解析失败、超时都不盲目重试。所有目标（含重定向）先过私网/管理面边界。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit

import httpx

from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.web.model import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_HITS,
    SEARCH_SNIPPET_CHARS,
    SearchFailureReason,
    WebHit,
    WebPage,
    clip_snippet,
    normalize_hit_url,
)
from universal_agent.extensions.worlds.web.providers.http import is_private_url
from universal_agent.extensions.worlds.web.seam import SEARCH, WebError

# 本地固定响应：明确标注"非真实搜索结果"，避免模型把样本当成线上证据。
_LOCAL_FIXTURE: tuple[WebHit, ...] = (
    WebHit(
        title="[本地固定响应] 搜索适配层示例 1",
        url="https://example.org/docs/search-adapter/overview",
        snippet="[本地固定响应，非真实搜索结果] 用于验证接口、去重与摘要规范。",
        provider="web-search-local-simulated",
        source="local-fixture",
        simulated=True,
        raw_url="https://example.org/docs/search-adapter/overview",
    ),
    WebHit(
        title="[本地固定响应] 搜索适配层示例 2",
        url="https://example.org/docs/search-adapter/results",
        snippet="[本地固定响应，非真实搜索结果] 结果条数默认 5，最多 10。",
        provider="web-search-local-simulated",
        source="local-fixture",
        simulated=True,
        raw_url="https://example.org/docs/search-adapter/results",
    ),
    WebHit(
        title="[本地固定响应] 搜索适配层示例 3",
        url="https://example.org/docs/search-adapter/errors",
        snippet="[本地固定响应，非真实搜索结果] 认证失败、限流、超时、解析失败分别归因。",
        provider="web-search-local-simulated",
        source="local-fixture",
        simulated=True,
        raw_url="https://example.org/docs/search-adapter/errors",
    ),
    WebHit(
        title="[本地固定响应] 搜索适配层示例 4",
        url="https://example.org/docs/search-adapter/network",
        snippet="[本地固定响应，非真实搜索结果] 目标与重定向都经过私网/管理面边界复核。",
        provider="web-search-local-simulated",
        source="local-fixture",
        simulated=True,
        raw_url="https://example.org/docs/search-adapter/network",
    ),
    WebHit(
        title="[本地固定响应] 搜索适配层示例 5",
        url="https://example.org/docs/search-adapter/status",
        snippet="[本地固定响应，非真实搜索结果] 线上搜索状态：NOT_RUN / 未验证。",
        provider="web-search-local-simulated",
        source="local-fixture",
        simulated=True,
        raw_url="https://example.org/docs/search-adapter/status",
    ),
)

# 有界退避：最多 2 次重试（3 次尝试），40ms / 80ms 封顶，外加服务端 Retry-After。
_MAX_ATTEMPTS = 3
_BASE_BACKOFF_S = 0.04
_MAX_BACKOFF_S = 1.0
_MAX_REDIRECTS = 3
_DEV_TEST_FLAG = "UA_DEV_TEST_MODE"


def _dev_test_enabled(env: Mapping[str, str]) -> bool:
    """本地固定响应必须显式开：`UA_DEV_TEST_MODE=1/true/yes/on` 之一。"""
    return (env.get(_DEV_TEST_FLAG) or "").strip().lower() in {"1", "true", "yes", "on"}


def _fail(
    message: str,
    *,
    status: ActionStatus,
    reason: SearchFailureReason,
    retryable: bool = False,
    final_url: str = "",
) -> WebError:
    """构造带归因的 `WebError`；`WebError` 不是 slots 模型，可挂附加元数据。

    `tools.py` 用 `getattr` 读这些字段，不 import 本模块，避免工具层依赖 httpx。
    """
    error = WebError(message, status=status)
    error.reason = reason.value  # type: ignore[attr-defined]
    error.retryable = retryable  # type: ignore[attr-defined]
    error.final_url = final_url  # type: ignore[attr-defined]
    return error


class WebSearchProvider:
    """实现 `WebProvider` 的 SEARCH 侧；FETCH 侧保持 `NotImplementedError`。"""

    name = "web-search"
    capabilities = frozenset({SEARCH})

    def __init__(
        self,
        *,
        mode: str = "local",
        endpoint: str = "",
        key_env: str = "",
        timeout_s: float = 8.0,
        allow_private: bool = False,
        max_results: int = DEFAULT_SEARCH_LIMIT,
        user_agent: str = "Mozilla/5.0 (compatible; UniversalAgent/0.1)",
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if mode not in {"local", "http"}:
            raise ValueError(f"unknown web search mode {mode!r}; expected local|http")
        self.mode = mode
        self.endpoint = endpoint.strip()
        self.key_env = key_env.strip()
        self.timeout_s = timeout_s
        self.allow_private = allow_private
        self.max_results = max(1, min(int(max_results), MAX_SEARCH_HITS))
        self.user_agent = user_agent
        self._env = env if env is not None else os.environ
        self._transport = transport
        # R12：local 模式不是"默认可用"，而是必须显式打开开发测试开关。
        self._local_enabled = self.mode == "local" and _dev_test_enabled(self._env)
        if self.mode == "http":
            self._validate_endpoint(self.endpoint)

    def _validate_endpoint(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            raise _fail(
                "搜索端点只支持 http/https 且必须有主机名",
                status=ActionStatus.FAILED,
                reason=SearchFailureReason.PARSE_FAILED,
            )
        if not self.allow_private and is_private_url(url):
            raise _fail(
                "搜索端点指向私网/管理面地址，已拒绝；如确属获准内部服务需显式设置 "
                "UA_WEB_ALLOW_PRIVATE=1",
                status=ActionStatus.FAILED,
                reason=SearchFailureReason.BLOCKED,
            )

    async def fetch(
        self, url: str, *, timeout_s: float, cancel: CancelToken | None = None
    ) -> WebPage:  # pragma: no cover - 形状占位，不声明 FETCH 故永不调用
        raise NotImplementedError("WebSearchProvider 只做搜索，不支持抓取")

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[WebHit]:
        count = max(1, min(int(limit), MAX_SEARCH_HITS, self.max_results))
        if cancel is not None:
            cancel.raise_if_cancelled()
        if self.mode == "local":
            if not self._local_enabled:
                raise _fail(
                    "web_search 未配置：本地固定响应仅在显式开发测试模式启用"
                    f"（{_DEV_TEST_FLAG}=1）",
                    status=ActionStatus.FAILED,
                    reason=SearchFailureReason.NOT_CONFIGURED,
                    final_url="",
                )
            return [hit.model_copy() for hit in _LOCAL_FIXTURE[:count]]
        return await self._search_http(query, count=count, cancel=cancel)

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        if self.key_env:
            # 只按环境变量**名**取值；配置里存的不是密钥本身，日志里也不回显值。
            secret = (self._env.get(self.key_env) or "").strip()
            if secret:
                headers["Authorization"] = f"Bearer {secret}"
        return headers

    async def _search_http(
        self, query: str, *, count: int, cancel: CancelToken | None
    ) -> list[WebHit]:
        payload = {"query": query, "limit": count}
        headers = self._auth_headers()
        timeout = httpx.Timeout(self.timeout_s, connect=min(self.timeout_s, 5.0))
        source = (urlsplit(self.endpoint).hostname or "http-search").lower()
        current = self.endpoint
        attempt = 0
        redirects = 0

        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,  # 手动跟跳转，逐跳复核边界
            transport=self._transport,
        ) as client:
            while True:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                try:
                    response = await client.post(current, json=payload, headers=headers)
                except httpx.TimeoutException as exc:
                    raise _fail(
                        f"搜索超时（{self.timeout_s:g}s）：{exc.__class__.__name__}",
                        status=ActionStatus.TIMEOUT,
                        reason=SearchFailureReason.TIMEOUT,
                        final_url=current,
                    ) from exc
                except (httpx.ConnectError, httpx.NetworkError) as exc:
                    attempt += 1
                    if attempt >= _MAX_ATTEMPTS:
                        raise _fail(
                            f"搜索端点不可达：{exc.__class__.__name__}",
                            status=ActionStatus.UNREACHABLE,
                            reason=SearchFailureReason.RETRYABLE,
                            final_url=current,
                        ) from exc
                    await self._backoff(response=None, attempt=attempt, cancel=cancel)
                    continue
                except httpx.HTTPError as exc:
                    raise _fail(
                        f"搜索请求失败：{exc.__class__.__name__}: {str(exc)[:200]}",
                        status=ActionStatus.FAILED,
                        reason=SearchFailureReason.RETRYABLE,
                        retryable=True,
                        final_url=current,
                    ) from exc

                if response.status_code in {301, 302, 303, 307, 308}:
                    redirects += 1
                    if redirects > _MAX_REDIRECTS:
                        raise _fail(
                            "搜索端点跳转次数超过上限",
                            status=ActionStatus.FAILED,
                            reason=SearchFailureReason.PARSE_FAILED,
                            final_url=current,
                        )
                    location = response.headers.get("location")
                    if not location:
                        raise _fail(
                            "搜索端点返回跳转但没有 Location",
                            status=ActionStatus.FAILED,
                            reason=SearchFailureReason.PARSE_FAILED,
                            final_url=current,
                        )
                    next_url = urljoin(current, location)
                    if not self.allow_private and is_private_url(next_url):
                        raise _fail(
                            f"搜索重定向目标被边界拒绝：{next_url.split('?')[0]}",
                            status=ActionStatus.FAILED,
                            reason=SearchFailureReason.BLOCKED,
                            final_url=next_url,
                        )
                    # 跨主机跳转丢弃 Authorization：避免把凭据带给另一台服务。
                    if urlsplit(next_url).netloc != urlsplit(current).netloc:
                        headers = {k: v for k, v in headers.items() if k != "Authorization"}
                    current = next_url
                    continue

                if response.status_code in {401, 403}:
                    raise _fail(
                        f"搜索服务认证失败（HTTP {response.status_code}）",
                        status=ActionStatus.FAILED,
                        reason=SearchFailureReason.AUTH_FAILED,
                        final_url=current,
                    )
                if response.status_code == 429:
                    raise _fail(
                        "搜索服务限流（HTTP 429）",
                        status=ActionStatus.UNREACHABLE,
                        reason=SearchFailureReason.RATE_LIMITED,
                        final_url=current,
                    )
                if response.status_code >= 500:
                    attempt += 1
                    if attempt >= _MAX_ATTEMPTS:
                        raise _fail(
                            f"搜索服务暂时失败（HTTP {response.status_code}）",
                            status=ActionStatus.UNREACHABLE,
                            reason=SearchFailureReason.RETRYABLE,
                            final_url=current,
                        )
                    await self._backoff(response=response, attempt=attempt, cancel=cancel)
                    continue
                if not (200 <= response.status_code < 300):
                    raise _fail(
                        f"搜索服务拒绝请求（HTTP {response.status_code}）",
                        status=ActionStatus.FAILED,
                        reason=SearchFailureReason.PARSE_FAILED,
                        final_url=current,
                    )

                return self._parse(response.json(), source=source, final_url=current, count=count)

    async def _backoff(
        self,
        *,
        response: httpx.Response | None,
        attempt: int,
        cancel: CancelToken | None,
    ) -> None:
        delay = min(_BASE_BACKOFF_S * (2 ** (attempt - 1)), _MAX_BACKOFF_S)
        if response is not None:
            retry_after = response.headers.get("retry-after", "").strip()
            try:
                delay = max(delay, min(float(retry_after), _MAX_BACKOFF_S))
            except ValueError:
                pass
        await asyncio.sleep(delay)
        if cancel is not None:
            cancel.raise_if_cancelled()

    def _parse(
        self, raw: object, *, source: str, final_url: str, count: int
    ) -> list[WebHit]:
        """把多种常见响应形状收敛成 `WebHit`；解析不成就明确归因，不静默空。"""
        items: object = raw
        if isinstance(raw, dict):
            for key in ("results", "hits", "items", "data"):
                if key in raw:
                    items = raw[key]
                    break
            else:
                items = None
        if not isinstance(items, list):
            raise _fail(
                "搜索响应缺少结果数组（results/hits/items/data）",
                status=ActionStatus.FAILED,
                reason=SearchFailureReason.PARSE_FAILED,
                final_url=final_url,
            )

        hits: list[WebHit] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or "").strip()
            raw_url = str(item.get("url") or item.get("link") or item.get("href") or "").strip()
            if not raw_url:
                continue
            # 每条结果也过边界：搜索服务返回的内网链接不该被当成可点证据。
            if not self.allow_private and is_private_url(raw_url):
                continue
            canonical = normalize_hit_url(raw_url)
            if not canonical or canonical in seen:
                continue
            seen.add(canonical)
            snippet_text = str(
                item.get("snippet")
                or item.get("abstract")
                or item.get("description")
                or item.get("content")
                or ""
            )
            hits.append(
                WebHit(
                    title=title or canonical,
                    url=canonical,
                    snippet=clip_snippet(snippet_text, SEARCH_SNIPPET_CHARS),
                    provider=self.name,
                    source=source,
                    raw_url=raw_url,
                    untrusted=True,
                    simulated=False,
                )
            )
            if len(hits) >= count:
                break
        # 零结果合法：交给调用方显示"没有找到结果"，不抛错。
        return hits


__all__ = ["WebSearchProvider"]
