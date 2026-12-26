"""RSS 新闻聚合 provider：多源抓取 → 时间过滤 → 标题聚类 → 配额轮转排序。

## 为什么是 RSS

没有付费新闻 API 的 key，也不该为了一个「本周要闻」去申请一个。RSS 是唯一同时
满足"零 key、零注册、格式稳定、允许程序读取"的通道。实测（2026-12-10，226 条）：

```text
solidot    https://www.solidot.org/index.rss          20 条  摘要 p50 334 字
oschina    https://www.oschina.net/news/rss           50 条  摘要 p50 182 字
ithome     https://www.ithome.com/rss/                60 条  摘要 p50 554 字  ← 主力
leiphone   https://www.leiphone.com/feed              20 条  摘要 p50 600 字  ← 主力
ifanr      https://www.ifanr.com/feed                 20 条  摘要 p50  67 字
sspai      https://sspai.com/feed                     10 条  摘要 p50 109 字
jiemian    https://a.jiemian.com/index.php?m=article&a=rss  30 条  摘要 p50 16 字（15 条空）
tmtpost    https://www.tmtpost.com/rss.xml            16 条  摘要 p50  22 字
```

**摘要长度是选源的第一标准**，不是条数：`ithome` 与 `leiphone` 给的是 600 字正文，
用户要的"内容详情"直接由它们满足；`jiemian`/`tmtpost` 只给一两句导语，价值在标题
（财经要闻、商业判断），所以留着但排在后面。

**已移除的源**：`infoq`。它 20 条摘要**全是 7 个字 `点击查看原文>`**——对"内容详情"
零贡献，唯一作用是让 `scanned` 数字变大。一个只贡献噪声的源留在表里是有害的。

同一次实测里**失效**的（留着省得下次再试一遍）：36氪/cnBeta/早报类返回 HTML 而非
RSS；虎嗅读超时；澎湃 feedx 502；新浪科技停在 2018-09；人民网科技停在 2024-07；
**境外聚合器（Google News / Bing News / BBC 中文 / 纽约时报中文）在本机全部 502**，
所以「用聚合器自带的头条排名当重要性」这条路走不通。**一个源"能返回 200"不等于它
活着**，所以按 `published` 而不是状态码判断新鲜度。

## 关于"重要性"：一个被实测推翻的设计

初版假设「几家同时报道同一事件 = 大事」，把 `coverage` 当主排序键。真机 150 条跑
出来**零合并**——不是阈值调错了，是这 8 个源本来就不是同一批新闻的不同家报道，而是
8 个垂直（科技奇闻 / 开源 / 快讯 / AI 深度 / 消费电子 / 数字生活 / 财经 / 商业）。

补上 ithome/leiphone 后跨源同题**真的出现了**，但只有 3 对（226 条）：
`小红书 PhaseNow`(0.474)、`阿里 HappyWan`(0.286)、`SpaceX 亚利桑那超算`(0.271)。
**没有任何实体被 3 家以上同时报道**——coverage 的真实上限是 2。所以：

- `coverage` 仍然算，但只当**加分项**（`>=2` 的置顶），不当主排序键；
- 主排序是**新鲜度 + 能否支撑"内容详情"**；
- 阈值取 **0.25**：实测这个值抓到的 3 对全是真同题，0.30 只抓 1 对（漏 2 对），
  0.20 开始混进误报。**精确率优先于召回率**——宁可两条分开，也不要把两件不同的
  事合并成一条假新闻。

## 两步都试过、都失败的"聪明算法"

1. **实体 IDF 加权重叠**（稀有拉丁词/数字当信号，`who_shared / min(w_a, w_b)`）：
   短标题上分母塌缩，`Spaceballs` 与 `2027年金价` 只共享 `2027` 就得 1.0 分，
   阈值 0.30 匹配 102 对，几乎全是误报。**归一化比值在短文本上是陷阱。**
2. **单向包含度 `|交集| / min(|a|,|b|)`**：同理，短标题被长标题包住就打满分。

结论：字符 bigram Jaccard 不聪明，但它是唯一在这份语料上**不误报**的。留下。

## 高频源垄断

真机暴露的第二个问题：纯按时间排序时，`ithome` 60 条会挤掉所有人（与初版"全是
infoq"同构）。所以 `rank_items` 带**每源配额**：`limit=10` 时每源最多 3 条，
保证结果至少跨 3 个源。聚合器的价值在多样性，不在把最话多的那家读一遍。
"""

from __future__ import annotations

import asyncio
import html
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.clock import parse_iso_utc
from universal_agent.tool.types import ActionStatus
from universal_agent.world.news.model import (
    MIN_SUMMARY_CHARS,
    SUMMARY_LIMIT,
    NewsDigest,
    NewsItem,
)
from universal_agent.world.news.seam import (
    WEEKLY,
    NewsError,
)

# 内置源表。键是给 `UA_NEWS_FEEDS` 用的短名。
# 顺序无所谓（聚合是并发的），但 `DEFAULT_FEEDS` 的顺序决定同 coverage 同时间时
# 谁先出现，所以把"摘要最全"的放前面。
FEEDS: dict[str, str] = {
    "ithome": "https://www.ithome.com/rss/",
    "leiphone": "https://www.leiphone.com/feed",
    "solidot": "https://www.solidot.org/index.rss",
    "oschina": "https://www.oschina.net/news/rss",
    "ifanr": "https://www.ifanr.com/feed",
    "sspai": "https://sspai.com/feed",
    "jiemian": "https://a.jiemian.com/index.php?m=article&a=rss",
    "tmtpost": "https://www.tmtpost.com/rss.xml",
}

DEFAULT_FEEDS: tuple[str, ...] = (
    "ithome",
    "leiphone",
    "solidot",
    "oschina",
    "ifanr",
    "sspai",
    "jiemian",
    "tmtpost",
)

# 聚类阈值。0.25 是拿实测 226 条量出来的：该值抓到的 3 对全是真同题
# （0.474 / 0.286 / 0.271），0.30 只抓 1 对（漏 2 对），0.20 开始混进误报。
# 精确率优先——宁可两条分开，也不要把两件不同的事合并成一条假新闻。
CLUSTER_THRESHOLD = 0.25

# 只合并**时间邻近**的条目。同一事件的多家报道必然挤在几天内；而标题撞车
# 往往跨得远——实测 `Anthropic 和 OpenAI 先后发现椭圆曲线密码学弱点`(solidot, 0.267)
# 与 `英伟达、微软、OpenAI 结盟打通 Agent 上下文`(infoq) 只因共享大厂名就过了阈值，
# 它们报道的其实是相隔数天、毫无关系的事。时间窗能挡掉这类误报，而且这个约束
# 不是调出来的参数，是"同一件事"本身的定义。
CLUSTER_TIME_WINDOW = timedelta(days=3)

# XML 1.0 不允许的控制字符。中文站点的 RSS 里确实会出现，直接整包解析会炸。
_BAD_XML = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
# 只保留汉字、字母、数字用于相似度：标点、空格、全角符号都是噪声。
_NORM = re.compile(r"[^0-9a-z\u4e00-\u9fff]")

# 源站塞进摘要里的固定尾巴。不去掉它们，`ifanr` 每条都会因为
# "#欢迎关注爱范儿官方微信公众号…" 而显得"有 60 字摘要"，实际正文只有半句。
_BOILERPLATE = (
    re.compile(r"#?\s*欢迎关注爱范儿.*$", re.I),
    re.compile(r"更多精彩内容第一时间.*$", re.I),
    re.compile(r"(?:点击)?查看全文\s*$", re.I),
    re.compile(r"点击查看原文>?\s*$", re.I),
    re.compile(r"(?:阅读|查看)原文\s*$", re.I),
    re.compile(r"^原标题[:：]\s*", re.I),
)
# 去掉尾巴后只剩占位符的，视同"该源没给摘要"。
_PLACEHOLDER = re.compile(r"^(?:点击)?查看(?:全|原)文>?$")
_TRUNCATED = re.compile(r"(…|\.\.\.|全文|详见)\s*$")


def _clean_text(raw: str, *, limit: int = SUMMARY_LIMIT) -> tuple[str, bool]:
    """去掉 HTML 标签、源站固定尾巴与多余空白。返回 `(正文, 是否完整)`。

    判"完整"要同时满足三条，缺一条就标 `False`：

    1. 源站没截断（不以 `…` / `查看全文` 收尾）——真实源站截断的样子；
    2. **我们自己没截断**（原文不超过 `limit`）——600 字把 600 字的正文砍一半，
       模型会以为那就是全文，这比源站截断更隐蔽；
    3. 长度不低于 `MIN_SUMMARY_CHARS`——`infoq` 的 `点击查看原文>` 和
       `jiemian` 的一句话导语都过不了这条，它们撑不起"内容详情"。

    第 3 条是实测加上的：初版只看结尾，于是 7 个字的凡客体被判成"完整"，
    工具输出里 12 条新闻清一色"摘要 7 字"，用户要的详情一条没有。
    """
    text = html.unescape(raw or "")
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = _WS.sub(" ", text).strip()
    for pattern in _BOILERPLATE:
        text = pattern.sub("", text).strip()
    if _PLACEHOLDER.match(text):
        text = ""

    source_complete = not _TRUNCATED.search(text)
    truncated_by_us = len(text) > limit
    text = text[:limit].strip()
    complete = source_complete and not truncated_by_us and len(text) >= MIN_SUMMARY_CHARS
    return text, complete


_BEIJING_TZ = timezone(timedelta(hours=8))


def _parse_time(raw: str | None) -> datetime | None:
    """RSS 是 RFC 822，Atom 是 ISO 8601，两种都要认。

    naive 时间固定按**东八区**补齐：这些源都是中文站，发的时间就是东八区；
    按 UTC 处理会让"今天下午"变成"昨天深夜"，一周窗口在边界上就错位了。
    不能用本机时区——开发者机器在 UTC+8 时看不出区别，但 CI / 境外服务器是
    UTC，同一份 feed 会被整体读早 8 小时。
    """
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            return parse_iso_utc(text, naive_timezone=_BEIJING_TZ)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_BEIJING_TZ)
    return dt.astimezone(UTC)


def _normalize(title: str) -> str:
    return _NORM.sub("", title.lower())


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def similarity(a: str, b: str) -> float:
    """两个标题的 bigram Jaccard 相似度，0~1。"""
    left, right = _bigrams(_normalize(a)), _bigrams(_normalize(b))
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _near_enough(a: NewsItem, b: NewsItem, window: timedelta) -> bool:
    """两条报道是否落在同一时间窗内。

    任一方没有时间戳时**放行**：`now` 缺失是源的缺陷，不该因此把两条同题标题
    判成两件事。宁可多合并一条，也不要因为源没给时间就丢掉一次合并机会。
    """
    if a.published is None or b.published is None:
        return True
    return abs(a.published - b.published) <= window


def cluster_items(
    items: list[NewsItem],
    *,
    threshold: float = CLUSTER_THRESHOLD,
    window: timedelta = CLUSTER_TIME_WINDOW,
) -> list[NewsItem]:
    """把同事件的条目合并成一条，`coverage` 记有几家独立来源在报。

    贪心：按时间降序，每条与已有簇的**代表标题**比相似度，超过阈值就并入。
    代表标题固定是簇里最新的那条，不随合并漂移——否则会逐渐"吸收"相邻事件。
    复杂度 O(n²)，226 条量级在 1 秒内——不为这个量级引入向量库。

    合并后保留簇里**摘要最完整**那条的全部内容（不是最长）：一条被源站截断的
    300 字摘要不如一条完整的 100 字。
    """
    ordered = sorted(
        items,
        key=lambda i: i.published or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    clusters: list[list[NewsItem]] = []
    for item in ordered:
        for group in clusters:
            if not _near_enough(group[0], item, window):
                continue
            if similarity(group[0].title, item.title) >= threshold:
                group.append(item)
                break
        else:
            clusters.append([item])

    merged: list[NewsItem] = []
    for group in clusters:
        sources: list[str] = []
        for member in group:
            if member.source not in sources:
                sources.append(member.source)
        # 摘要优先级：完整 > 长。单看长度会选到"长但被截断"的那条。
        best = max(group, key=lambda m: (m.summary_complete, len(m.summary)))
        # 时间取簇内最新的，但**标题/链接/摘要必须全部来自同一个成员**。
        #
        # 这里踩过一次：初版用 head 的 title/url + best 的 summary，于是出现
        # 「来源 jiemian、链接指向 jiemian、摘要开头却是"IT之家 12 月 10 日消息"」
        # ——点进去看到的文章和摘要不是同一篇。用户会以为摘要在说谎。
        # 内容自洽比"时间最新"重要，所以整条用 best，只把时间提到簇内最新。
        latest = max(
            (m.published for m in group if m.published is not None),
            default=best.published,
        )
        merged.append(
            best.model_copy(
                update={
                    "published": latest,
                    "coverage": len(sources),
                    "also_in": [s for s in sources if s != best.source],
                }
            )
        )
    return merged


def _rank_key(item: NewsItem) -> tuple[bool, datetime]:
    """排序键：多源共同报道的置顶，其余按新鲜度。

    **刻意不把摘要长度放进排序键。** 试过"有详情优先"，结果 `ithome` 的 60 条
    554 字摘要会挤掉所有财经与商业要闻——那是用"话多的媒体"决定内容，正是本章
    开头说的垄断问题的另一种形态。摘要多长是**渲染信息**，不是**入选依据**。
    """
    return (
        item.coverage >= 2,
        item.published or datetime.min.replace(tzinfo=UTC),
    )


def rank_items(
    items: list[NewsItem], *, limit: int, min_coverage: int = 1, per_source: int | None = None
) -> list[NewsItem]:
    """选出最终返回的 `limit` 条：多源同题先出，其余**按源轮转**补满。

    为什么不是"全局排序 + 每源配额"：那个版本真机跑出来只有 4 个源入选
    （`ithome` 60 条每小时一条，永远是最新的，把 `solidot`/`leiphone`/`ifanr`
    全挤掉）。配额只是防止一家吃满，并不能保证跨源覆盖。

    **轮转**才是对的：先让每个源出它自己最新最好的一条，再出第二条。
    `limit=10` + 8 个源，结果天然覆盖 8 个源。聚合器的价值在多样性——
    用户问"这周有什么大事"，不是"最新 10 条"。

    两段式：
    1. `coverage >= 2` 的**全部先出**（它们是真·多源同题，实测仅 3 条）；
    2. 剩下的按源轮转，每源最多 `quota` 条。

    配额不是固定的 3。源少时必须放宽，否则 2 个源 × 3 条 = 6 条，
    用户要 10 条只给 6 条——那不是"保持多样性"，是注水失败。
    公式 `max(3, ceil(limit / 源数))`：8 源要 10 条时仍是 3（够用），
    2 源要 10 条时变成 5（刚好填满），1 源就全给它（本来也只有一家有新闻）。
    """
    candidates = [i for i in items if i.coverage >= min_coverage]
    if not candidates:
        return []

    by_source: dict[str, list[NewsItem]] = {}
    for item in candidates:
        by_source.setdefault(item.source, []).append(item)
    for group in by_source.values():
        group.sort(key=_rank_key, reverse=True)

    quota = (
        per_source if per_source is not None else max(3, math.ceil(limit / max(1, len(by_source))))
    )

    # 源之间的出场顺序：谁的头条更新，谁先。避免字典插入顺序决定结果。
    order = sorted(by_source, key=lambda s: _rank_key(by_source[s][0]), reverse=True)

    chosen: list[NewsItem] = []
    taken: set[int] = set()

    # —— 第一段：多源同题 ——
    premium = sorted(
        (i for i in candidates if i.coverage >= 2),
        key=lambda i: (i.coverage, i.published or datetime.min.replace(tzinfo=UTC)),
        reverse=True,
    )
    for item in premium:
        if len(chosen) >= limit:
            return chosen
        if sum(1 for c in chosen if c.source == item.source) >= quota:
            continue
        chosen.append(item)
        taken.add(id(item))

    # —— 第二段：按源轮转 ——
    used: Counter[str] = Counter(i.source for i in chosen)
    cursor: Counter[str] = Counter()
    while len(chosen) < limit:
        progressed = False
        for src in order:
            if len(chosen) >= limit:
                break
            if used[src] >= quota:
                continue
            group = by_source[src]
            while cursor[src] < len(group) and id(group[cursor[src]]) in taken:
                cursor[src] += 1
            if cursor[src] >= len(group):
                continue
            chosen.append(group[cursor[src]])
            taken.add(id(group[cursor[src]]))
            cursor[src] += 1
            used[src] += 1
            progressed = True
        if not progressed:
            break
    return chosen[:limit]


class RssNewsProvider:
    name = "rss"
    capabilities = frozenset({WEEKLY})

    def __init__(
        self,
        *,
        feeds: list[tuple[str, str]] | None = None,
        user_agent: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        threshold: float = CLUSTER_THRESHOLD,
        max_per_feed: int = 80,
    ) -> None:
        self.feeds = feeds or [(name, FEEDS[name]) for name in DEFAULT_FEEDS]
        self.user_agent = user_agent
        self._transport = transport
        self.timeout_s = timeout_s
        self.threshold = threshold
        self.max_per_feed = max_per_feed

    # —————————————————————— 单源抓取 ——————————————————————

    def parse_feed(self, body: bytes, *, source: str) -> list[NewsItem]:
        """解析一个 RSS/Atom 文档。用 stdlib，不引入 feedparser——
        多一个依赖换来的只是边角兼容，而我们要的字段只有五个。"""
        root = ET.fromstring(_BAD_XML.sub(b"", body))
        nodes = root.findall(".//item")
        if not nodes:
            atom = "{http://www.w3.org/2005/Atom}"
            nodes = root.findall(f".//{atom}entry")
        else:
            atom = ""

        items: list[NewsItem] = []
        for node in nodes[: self.max_per_feed]:
            title = (node.findtext("title") or node.findtext(f"{atom}title") or "").strip()
            if not title:
                continue
            if atom:
                link = ""
                for candidate in node.findall(f"{atom}link"):
                    if candidate.get("rel") in (None, "alternate"):
                        link = (candidate.get("href") or "").strip()
                        break
                summary = node.findtext(f"{atom}summary") or node.findtext(f"{atom}content") or ""
                published = _parse_time(
                    node.findtext(f"{atom}updated") or node.findtext(f"{atom}published")
                )
            else:
                link = (node.findtext("link") or "").strip()
                summary = node.findtext("description") or ""
                published = _parse_time(
                    node.findtext("pubDate")
                    or node.findtext("{http://purl.org/dc/elements/1.1/}date")
                )
            text, complete = _clean_text(summary)
            items.append(
                NewsItem(
                    title=_WS.sub(" ", html.unescape(title)).strip(),
                    url=link,
                    source=source,
                    published=published,
                    summary=text,
                    summary_complete=complete,
                )
            )
        return items

    async def _fetch_one(
        self, client: httpx.AsyncClient, name: str, url: str
    ) -> tuple[str, list[NewsItem] | None, str]:
        """返回 `(源名, 条目, 失败原因)`。单源失败不抛异常——6 个源挂 1 个是常态。"""
        try:
            response = await client.get(url)
            if response.status_code != 200:
                return name, None, f"HTTP {response.status_code}"
            return name, self.parse_feed(response.content, source=name), ""
        except httpx.HTTPError as exc:
            return name, None, f"{exc.__class__.__name__}: {str(exc)[:80]}"
        except ET.ParseError as exc:  # 只在这个分支 import 会显得杂，这里直接引用
            return name, None, f"XML 解析失败: {str(exc)[:80]}"

    # —————————————————————— 聚合 ——————————————————————

    async def weekly(
        self,
        *,
        days: int,
        limit: int,
        min_coverage: int,
        cancel: CancelToken | None = None,
    ) -> NewsDigest:
        if cancel is not None:
            cancel.raise_if_cancelled()

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_s, connect=min(self.timeout_s, 5.0)),
            follow_redirects=True,
            transport=self._transport,
            headers={"User-Agent": self.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"},
        ) as client:
            results = await asyncio.gather(
                *(self._fetch_one(client, name, url) for name, url in self.feeds)
            )

        if cancel is not None:
            cancel.raise_if_cancelled()

        cutoff = datetime.now(UTC) - timedelta(days=days)
        collected: list[NewsItem] = []
        failed: list[str] = []
        ok = 0
        scanned = 0
        for name, items, reason in results:
            if items is None:
                failed.append(f"{name}({reason})")
                continue
            ok += 1
            scanned += len(items)
            collected.extend(i for i in items if i.published is None or i.published >= cutoff)

        if ok == 0:
            raise NewsError(
                "所有新闻源都取不到："
                + ", ".join(failed)
                + "。别假装有结果，如实告诉用户拿不到新闻。",
                status=ActionStatus.UNREACHABLE,
            )
        if not collected:
            # 源通了但没有一周内的条目：要么源停了更新，要么 days 太小。
            # 如实返回空，不拿陈年旧闻凑数。
            return NewsDigest(
                items=[],
                window_days=days,
                scanned=scanned,
                feeds_ok=ok,
                feeds_failed=failed,
                provider=self.name,
            )

        merged = cluster_items(collected, threshold=self.threshold)
        selected = rank_items(merged, limit=limit, min_coverage=min_coverage)

        stamps = [i.published for i in collected if i.published is not None]
        return NewsDigest(
            items=selected,
            window_days=days,
            covered_from=min(stamps) if stamps else None,
            covered_to=max(stamps) if stamps else None,
            scanned=scanned,
            feeds_ok=ok,
            feeds_failed=failed,
            provider=self.name,
        )
