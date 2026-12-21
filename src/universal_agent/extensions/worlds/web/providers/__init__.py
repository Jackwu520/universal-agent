"""可插拔的 web provider。定义包（seam.py）不 import 这里。"""

from universal_agent.extensions.worlds.web.providers.http import HttpFetchProvider
from universal_agent.extensions.worlds.web.providers.search import WebSearchProvider

__all__ = ["HttpFetchProvider", "WebSearchProvider"]
