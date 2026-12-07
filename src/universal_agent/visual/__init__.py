"""只给人看的渲染产物：结构化数据 → 合规 SVG 图表。"""

from universal_agent.visual.charts import build_visual_tools
from universal_agent.visual.contract import WidgetError, svg_doc, validate

__all__ = ["WidgetError", "build_visual_tools", "svg_doc", "validate"]
