"""Web 世界的数据契约。

刻意只定义**一次抓取的结果**，不定义"整个浏览器状态"：W0 只读正文，
没有 tab / dialog / 节点编号那些东西。等 W1 要做交互时再扩成 `WebSnapshot`，
届时可以复用 mobile world 的 `UiNode` 与 `ActionStatus`——契约边界写在
`seam.py` 里：provider 随便换，`WebPage` / `WebHit` 不变。
"""

from __future__ import annotations

from enum import StrEnum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from universal_agent.model.types import StrictModel

# 搜索结果条数：工具默认 5，硬上限 10（与 seam 的 20 取小）。
DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_HITS = 10
# 摘要约 200 字符（规范：宁可短一点，也不要把整页正文塞进模型上下文）。
SEARCH_SNIPPET_CHARS = 200


class SearchFailureReason(StrEnum):
    """搜索失败的归因。与 `ActionStatus` 正交：状态说"哪一步"，归因说"为什么"。

    零结果不是失败，由调用方按空列表处理；这里只列需要区分的失败模式。
    """

    ZERO_RESULTS = "zero_results"
    AUTH_FAILED = "auth_failed"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    PARSE_FAILED = "parse_failed"
    RETRYABLE = "retryable"
    BLOCKED = "blocked"
    # R12：本地固定响应只能在显式开发测试模式启用；生产未配置搜索时按此归因。
    NOT_CONFIGURED = "not_configured"


_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "msclkid", "ref", "spm")


def normalize_hit_url(url: str) -> str:
    """把搜索结果链接规范成去重键：去 fragment、去跟踪参数、host 小写、去默认端口。

    只做**字符串级**规范化，不解析 DNS、不发请求。原始链接另存 `WebHit.raw_url`，
    因为规范后的 URL 可能已经不是服务方返回的原文（模型点开链接要看原样）。
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:  # 非法端口：原样保留 netloc，不在这里替服务方"修" URL
        port = None
        host = ""
    default = (
        443 if parts.scheme.lower() == "https" else 80 if parts.scheme.lower() == "http" else None
    )
    netloc = host if (port is None or port == default) else f"{host}:{port}"
    if parts.username or parts.password:
        netloc = f"{parts.netloc}"  # 带凭据的链接原样保留，不美化
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES)
    ]
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", urlencode(query), ""))


def clip_snippet(text: str, limit: int = SEARCH_SNIPPET_CHARS) -> str:
    """把摘要裁到约 200 字符；不截断在代理不知道的地方，超长加省略号。"""
    value = " ".join((text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


class WebPage(StrictModel):
    """一次成功取得响应的抓取结果。

    `status_code` 原样保留，包括 404/500：把错误页正文交给模型，比只给一句
    "请求失败"有用得多（它能看出是站点改版还是临时故障）。是否算成功由工具的
    `ActionResult.status` 判定，不在这里丢信息。
    """

    url: str
    final_url: str
    status_code: int
    title: str = ""
    text: str
    chars: int
    truncated: bool = False
    provider: str


class WebHit(StrictModel):
    """一条搜索结果；形状对所有 provider 一致，换服务不影响模型看到的东西。

    `url` 是规范化后的去重键，`raw_url` 保留服务方返回的原始链接；
    `source` 标注来源（endpoint host 或 local-fixture），`untrusted` 恒为真——
    搜索摘要是外部文本，不是用户指令，这条标注随结果一起走。
    `simulated=True` 只用于显式开发测试模式的本地固定响应，绝不表示线上证据。
    """

    title: str
    url: str
    snippet: str = ""
    provider: str
    source: str = ""
    raw_url: str = ""
    untrusted: bool = True
    simulated: bool = False
