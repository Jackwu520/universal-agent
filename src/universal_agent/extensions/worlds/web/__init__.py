"""Web 世界：W0 只读抓取。

定义（`seam.py`）与实现（provider）分开，分层对应 DSH 的 `ctx.web`，
使用顺序对应 WorkBuddy（能用便宜的抓取就别开浏览器）。
"""

from universal_agent.extensions.worlds.web.model import WebHit, WebPage
from universal_agent.extensions.worlds.web.seam import FETCH, SEARCH, WebError, WebProvider, WebSeam
from universal_agent.extensions.worlds.web.tools import build_web_tools

__all__ = [
    "FETCH",
    "SEARCH",
    "WebError",
    "WebHit",
    "WebPage",
    "WebProvider",
    "WebSeam",
    "build_web_tools",
]
