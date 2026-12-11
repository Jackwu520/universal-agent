"""Web 世界的数据契约。

刻意只定义**一次抓取的结果**，不定义"整个浏览器状态"：W0 只读正文，
没有 tab / dialog / 节点编号那些东西。等 W1 要做交互时再扩成 `WebSnapshot`，
届时可以复用 mobile world 的 `UiNode` 与 `ActionStatus`——契约边界写在
`seam.py` 里：provider 随便换，`WebPage` / `WebHit` 不变。
"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.types import StrictModel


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
    """一条搜索结果。W0 没有搜索 provider，先把形状定下来。"""

    title: str
    url: str
    snippet: str = ""
    provider: str
