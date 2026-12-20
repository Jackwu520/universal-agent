"""匿名 HTTP(S) 抓取 provider。

为什么用 httpx 而不是 shell 拼 curl（用户实测，2026-12-07）：

- `wttr.in` 本机连接超时（000）；
- `weather.com.cn` / `tianqi.com` 的 HTTPS 在 curl 上报 `CRYPT_E_REVOCATION_OFFLINE`
  ——那是 Windows Schannel 做证书吊销检查连不上吊销服务器，要加 `--ssl-no-revoke`；
- 同一台机器上 httpx 直接 GET 两个站点都是 **200**，不需要任何不安全开关：
  Python 的 ssl 默认不查吊销。

所以把网络访问收进 provider 后，上面三个坑一次全绕过去，模型也不用再手搓命令行。
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

import httpx

from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.web.extract import extract
from universal_agent.extensions.worlds.web.model import WebHit, WebPage
from universal_agent.extensions.worlds.web.seam import FETCH, WebError

_LOCALHOSTS = frozenset({"localhost", "localhost.localdomain"})


def is_private_url(url: str) -> bool:
    """只挡**字面量**私网地址和 localhost。

    局限：DNS 解析到内网 IP（rebinding）挡不住——那要做连接层 hook，属于 W1
    的浏览器安全范围。这里挡的是"模型随手写个 127.0.0.1 探测本机服务"这种
    最常见的情况，并在文档里把边界说清楚，不假装做了完整 SSRF 防护。
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().strip("[]")
    if host in _LOCALHOSTS or host.endswith(".localhost"):
        return True
    if host.endswith(".internal") or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


class HttpFetchProvider:
    """按能力声明只支持 `fetch`，不装搜索。"""

    name = "http"
    capabilities = frozenset({FETCH})

    def __init__(
        self,
        *,
        user_agent: str,
        allow_private: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.allow_private = allow_private
        # 注入点：测试用 MockTransport，不需要真联网；生产留空走默认网络栈。
        self._transport = transport

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[WebHit]:
        """不声明 `SEARCH`，所以这里**永远不会被执行**；写上只为满足 `WebProvider` 的形状。

        Protocol 是结构类型：**方法存在**才算符合，`capabilities` 只决定接缝注册哪些工具。
        少这个方法时运行时一切正常，只有类型检查会红——这种"跑得起来但形状不对"的差异
        最容易被 `# type: ignore` 糊过去，而糊掉之后接缝就少了一道编译期保险。
        """
        raise NotImplementedError("HttpFetchProvider 只做抓取，不支持搜索")

    def validate(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"}:
            raise WebError(
                f"只支持 http/https，收到 {parts.scheme or '(无协议)'}",
                status=ActionStatus.FAILED,
            )
        if not parts.netloc:
            raise WebError("URL 没有主机名", status=ActionStatus.FAILED)
        if not self.allow_private and is_private_url(url):
            raise WebError(
                "拒绝访问私网地址；如确实需要读本机服务，设置 UA_WEB_ALLOW_PRIVATE=1",
                status=ActionStatus.FAILED,
            )

    @staticmethod
    def decode(content: bytes, encoding: str | None) -> str:
        """中文站点的 Content-Type 经常漏 charset，httpx 就退回 latin-1。

        直接按 latin-1 解会得到一屏"锘匡豢"之类的乱码，模型会当正文读。
        这里按经验顺序试：声明的编码 → utf-8 → gb18030 → 替换字符。
        """
        candidates = [encoding or "", "utf-8", "gb18030", "latin-1"]
        tried: set[str] = set()
        for enc in candidates:
            key = enc.lower()
            if not key or key in tried:
                continue
            tried.add(key)
            try:
                return content.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return content.decode("utf-8", errors="replace")

    async def fetch(
        self, url: str, *, timeout_s: float, cancel: CancelToken | None = None
    ) -> WebPage:
        self.validate(url)
        if cancel is not None:
            cancel.raise_if_cancelled()

        timeout = httpx.Timeout(timeout_s, connect=min(timeout_s, 5.0))
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                transport=self._transport,
                headers={"User-Agent": self.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"},
            ) as client:
                response = await client.get(url)
        except httpx.TimeoutException as exc:
            raise WebError(
                f"抓取超时（{timeout_s:g}s）：{exc.__class__.__name__}",
                status=ActionStatus.TIMEOUT,
            ) from exc
        except httpx.ConnectError as exc:
            raise WebError(
                f"连不上站点：{str(exc)[:200]}", status=ActionStatus.UNREACHABLE
            ) from exc
        except httpx.HTTPError as exc:
            raise WebError(
                f"HTTP 请求失败：{exc.__class__.__name__}: {str(exc)[:200]}",
                status=ActionStatus.FAILED,
            ) from exc

        if cancel is not None:
            cancel.raise_if_cancelled()

        # follow_redirects=True 会自动跟随跳转，但初始 URL 的私网校验覆盖不到
        # 跳转目标。这里对**最终地址**再复核一次，挡住"公开 URL → 本机管理面"
        # 的重定向；final_url 无论如何都记在错误上，便于排查是哪一跳出的界。
        final_url = str(response.url)
        if not self.allow_private and is_private_url(final_url):
            error = WebError(
                f"重定向目标被边界拒绝：{final_url.split('?')[0]}；原始 URL：{url}",
                status=ActionStatus.FAILED,
            )
            error.final_url = final_url  # type: ignore[attr-defined]
            raise error

        text = self.decode(response.content, response.encoding)
        extracted = extract(text, max_chars=50_000)
        return WebPage(
            url=url,
            final_url=final_url,
            status_code=response.status_code,
            title=extracted.title,
            text=extracted.text,
            chars=len(extracted.text),
            truncated=False,
            provider=self.name,
        )
