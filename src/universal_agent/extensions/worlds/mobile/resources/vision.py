"""视觉定位器：控件树里找不到时，让多模态模型看截图指出坐标。

## 这是什么、不是什么

它是**兜底**，不是默认路径（P3：控件树优先、视觉兜底）。控件树里有能对上名字的节点时，
一次视觉调用都不该发生——它慢（2~6 秒）、贵、而且会编坐标。

它**只读**：抓一张截图、问一次模型、返回坐标与证据，**不点击**。点击仍由 `mobile_tap`
发，敏感判定也仍在 `mobile_tap` 里做。定位器不碰设备状态，所以它不可能"顺手点错"。

## 坐标按千分比换算，不是按像素

两个模型实测都是这样（`MOBILE_PRINCIPLES_AND_M2_TASKS.md` §5.1）：

| 模型 | 提示词要像素 | 提示词要千分比 |
|---|---|---|
| `qwen3.5-omni-plus`（云端） | 0/100 | 96/100 |
| `qwen3.5:9b`（本地 Ollama） | 0/75 | 74/75 |

所以提示词直接要千分比——两种措辞准确率一样，要一个格式干净的那个。

## 落点必须校验标签，不能只靠 `hit_test`

两条独立证据：云端模型按错误的像素假设算，仍有 69/100 能通过 `hit_test`；本地模型的
阴性对照里，问「飞行模式」编出来的坐标落点正是「设置」，**也通过了 `hit_test`**（21 次
阴性里 19 次弃答、2 次编坐标，其中 1 次会被放行）。只认 `hit_test` 会让 Agent 自信地点错
按钮，所以这里要比对落点控件的**可见文字**与请求目标是否对得上，对不上就明说"对不上"。

比对的必须是**落点那个点上**的文字（`label_at_point`），不是"盖住这个点的某个节点写着什么"：
真机实测模型指对了状态栏的电池图标，两次都被判成"对不上"——一次是整屏容器左上角的「天气」，
一次是整屏容器自己的「第 1 屏，共 3 屏」。

## 输出解析必须容错

云端模型 98/100 是 JSON 对象，但多数写成 `{"x": [503, 186]}`，还有 `{"x": 497, 302]}`
这种坏 JSON。严格 `json.loads` 会把"找对了但格式烂"误判成"没找到"。本地模型输出干净
（96/96 可解析），但解析器对两者一视同仁——云端模型随时可能被换回来。

## 本地模型必须关掉思考

`qwen3.5:9b` 默认开思考：512 token 全花在思维链上、正文为空，解析出来的"坐标"其实是
自言自语里的数字。Ollama 的 `/v1` 只认 `reasoning_effort: "none"`（`think: false` 与
`/no_think` 都被忽略），实测 17 token、约 0.6 秒出结果。所以装配层把它做成配置项
`UA_MOBILE_VISION_REASONING_EFFORT`，默认不发这个字段——云端网关会 400 拒绝不认识的字段。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Literal, Protocol

from universal_agent.agent.intelligence.contracts.adapter import LlmAdapter
from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.types import (
    FinishReason,
    ImageBlock,
    LlmRequest,
    ReasoningBlock,
    SystemMessage,
    TextBlock,
    UserMessage,
)
from universal_agent.agent.kernel.exceptions.errors import LlmError
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.model import MobileError, UiNode

# 提示词只要求一件事：给中心点、给千分比、找不到就弃答。
# "不要猜"这句不是客套——阴性对照里 27 次有 1 次编了坐标，那一次正好是屏幕正中。
LOCATE_SYSTEM = """你是一个手机界面坐标定位器。

给你一张手机截图和一个目标控件的文字描述，你只做一件事：输出该控件中心点的坐标。

规则：
- 只输出一行 JSON，不要解释、不要代码块、不要任何标签：{"x": <整数>, "y": <整数>}
- 坐标按**千分比**给出：x 取 0-1000 表示从左到右，y 取 0-1000 表示从上到下。
  例：图片正中央是 {"x": 500, "y": 500}。
- 取控件的**中心**，不要取边缘。
- 图上确实找不到这个控件时，输出 {"x": -1, "y": -1}。不要猜。"""

_NUMBER = r"-?\d+(?:\.\d+)?"
# 反向包含（标签是目标的一部分）要求标签至少两个字：否则「1」会命中「第1屏，共2屏」。
_MIN_LABEL_FOR_REVERSE = 2
# 正向包含（目标只是标签里的一段）时，标签最多可以是目标的几倍。
# 2 倍放行「搜索」→「搜索笔记」这类正常情况，拦住「浏览器」→「浏览器双指上滑即可展示服务卡片」
# 这类提示语：真机上它让 locate 把桌面提示当成浏览器图标，还报 confirmed。
_MAX_LABEL_INFLATION = 2


# —————————————————————————— 输出解析 ——————————————————————————


def parse_coordinates(text: str) -> tuple[float, float] | None:
    """从模型的自由文本里捞出两个数；捞不到返回 None。

    按可靠性从高到低试四种读法，每一种都对应一类真实出现过的输出形态。
    """
    if not text:
        return None
    cleaned = re.sub(r"</?answer>", " ", text)

    for match in re.finditer(r"\{[^{}]*\}", cleaned):
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("x", "y"):
            value = obj.get(key)
            if isinstance(value, list | tuple) and len(value) == 2:
                if all(isinstance(item, int | float) for item in value):
                    return float(value[0]), float(value[1])
        x, y = obj.get("x"), obj.get("y")
        if isinstance(x, int | float) and isinstance(y, int | float):
            return float(x), float(y)

    mx = re.search(rf"x\s*[=:：]?\s*({_NUMBER})", cleaned, re.IGNORECASE)
    my = re.search(rf"y\s*[=:：]?\s*({_NUMBER})", cleaned, re.IGNORECASE)
    if mx and my:
        return float(mx.group(1)), float(my.group(1))

    pair = re.search(rf"\[\s*({_NUMBER})\s*,\s*({_NUMBER})\s*\]", cleaned)
    if pair:
        return float(pair.group(1)), float(pair.group(2))

    numbers = re.findall(_NUMBER, cleaned)
    if len(numbers) == 2:
        return float(numbers[0]), float(numbers[1])
    return None


def _enumeration_items(raw: object) -> list[tuple[str, float, float]]:
    """把 `items` 数组过滤成 (label, x‰, y‰)。坐标可以是 int 或 float。"""
    if not isinstance(raw, list):
        return []
    out: list[tuple[str, float, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        x, y = item.get("x"), item.get("y")
        if not isinstance(label, str) or not label.strip():
            continue
        if not isinstance(x, int | float) or not isinstance(y, int | float):
            continue
        out.append((label.strip(), float(x), float(y)))
    return out


def parse_enumeration(
    text: str, *, limit: int = 12
) -> tuple[str, list[tuple[str, float, float]]] | None:
    """解析枚举输出：返回 (summary, [(label, x‰, y‰), ...])。

    三层宽容，对应真机上真实发生过的三种坏输出：
    1. 完整 JSON（模型最爱包在代码块里，或前后加一句解释）；
    2. **被 max_tokens 掐断的 JSON**——真机上 20 个元素的回复断在
       `{"label": "便签", ` 中间，整体 `json.loads` 必失败。截断的只是尾部，
       前面十几个 item 是完好的，逐个捞出来比整体放弃划算得多；
    3. 一个都捞不到 → None，由调用方如实报"视觉没给出可用结果"，绝不编元素。
    """
    if not text:
        return None
    cleaned = re.sub(r"```(?:json)?", " ", text, flags=re.IGNORECASE)

    # —— 1. 完整 JSON ——
    for match in re.finditer(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", cleaned):
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
            continue
        summary = obj.get("summary")
        summary = summary.strip() if isinstance(summary, str) else ""
        return summary, _enumeration_items(obj["items"])[:limit]

    # —— 2. 截断兜底：外层对象没闭合，就逐个捞已经完整的 item 对象 ——
    salvaged: list[tuple[str, float, float]] = []
    for match in re.finditer(r"\{[^{}]*\}", cleaned):
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            salvaged.extend(_enumeration_items([obj]))
    if not salvaged:
        return None
    found = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', cleaned)
    summary = found.group(1).strip() if found else ""
    return summary, salvaged[:limit]


def is_abstention(raw: tuple[float, float]) -> bool:
    """模型自己说"图上没有"（约定是 -1）。"""
    return raw[0] < 0 or raw[1] < 0


def to_screen_px(raw: tuple[float, float], screen_size: tuple[int, int]) -> tuple[int, int]:
    """千分比 → 屏幕像素。

    图片尺寸在这里**约掉了**：x_图 = raw/1000 × 图宽，x_屏 = x_图 × 屏宽/图宽 = raw/1000 × 屏宽。
    所以只要屏幕尺寸是"当前朝向下的屏幕"（`observe()` 已按 rotation 修正），换算就成立。
    """
    width, height = screen_size
    x = round(raw[0] / 1000 * width)
    y = round(raw[1] / 1000 * height)
    return (
        max(0, min(x, max(width - 1, 0))),
        max(0, min(y, max(height - 1, 0))),
    )


# —————————————————————————— 控件树 ——————————————————————————


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def label_match(
    want: str, label: str
) -> Literal["exact", "target_in_label", "label_in_target"] | None:
    """目标与标签是怎么对上的；对不上返回 None。

    三个方向的证据强度不同：相等最强；标签是目标的一部分（模型写的描述比屏幕上的字长，
    「蓝牙开关」vs「蓝牙」）次之；目标只是标签里的一段最弱——那可能是一条恰好提到目标的
    提示语，调用方要靠 `weak_label_match` 把它挑出来。
    """
    want_n, label_n = _norm(want), _norm(label)
    if not want_n or not label_n:
        return None
    if want_n == label_n:
        return "exact"
    if want_n in label_n:
        return "target_in_label"
    if len(label_n) >= _MIN_LABEL_FOR_REVERSE and label_n in want_n:
        return "label_in_target"
    return None


def labels_agree(want: str, label: str) -> bool:
    """请求的目标与控件上人眼看到的文字是不是一回事。

    三个方向都放行（相等 / 目标在标签里 / 标签在目标里），因为模型写的描述常比
    屏幕上的字长（"蓝牙开关" vs "蓝牙"）。但反向包含要求标签至少两个字。
    """
    return label_match(want, label) is not None


def weak_label_match(want: str, label: str) -> bool:
    """命中的是"一段更长的文字里出现了目标"，而且那段文字长得多。

    这种命中多半是提示语、说明文字或聚合页，而不是目标控件本身：真机上查「浏览器」，
    控件树里唯一含这三个字的是桌面提示「浏览器双指上滑即可展示服务卡片」，报 confirmed
    会让模型以为找到了图标。坐标仍然给（它可能就是目标），但结论必须降级。
    """
    if label_match(want, label) != "target_in_label":
        return False
    return len(_norm(label)) > _MAX_LABEL_INFLATION * len(_norm(want))


def visible_label(node: UiNode, nodes: list[UiNode]) -> str:
    """这个节点**人眼看到**的文字。

    华为设置页的可点节点是匿名 `LinearLayout`（无 text、无 resource_id），文字在它内部
    不可点的 `android:id/title` 子节点里。只看 `node.label()`，整屏可点项都会变成
    "（无文字 LinearLayout）"，标签校验就永远无从谈起。
    """
    own = node.label()
    if not own.startswith("（无文字"):
        return own
    if node.bounds is None:
        return own
    x1, y1, x2, y2 = node.bounds
    found: list[tuple[int, int, str]] = []
    for other in nodes:
        if other is node or other.bounds is None:
            continue
        ox1, oy1, ox2, oy2 = other.bounds
        if ox1 < x1 or oy1 < y1 or ox2 > x2 or oy2 > y2:
            continue
        text = (other.text or other.desc).strip()
        if text:
            found.append((oy1, ox1, text))
    if not found:
        return own
    found.sort()
    return found[0][2]


def find_in_tree(nodes: list[UiNode], description: str) -> UiNode | None:
    """控件树里有没有能对上名字的节点（P3 的"优先"那一半）。

    排序键：完全相等 > 可点且可用 > 面积小。面积小排最后是为了在"整行可点 + 行内按钮
    也可点"时选中真正该点的那个，理由与 `hit_test` 取面积最小一致。
    """
    best: UiNode | None = None
    best_key: tuple[bool, bool, int] | None = None
    for node in nodes:
        if node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        if x2 <= x1 or y2 <= y1:
            continue
        label = visible_label(node, nodes)
        if not labels_agree(description, label):
            continue
        key = (
            _norm(label) != _norm(description),
            not (node.clickable and node.enabled),
            (x2 - x1) * (y2 - y1),
        )
        if best_key is None or key < best_key:
            best, best_key = node, key
    return best


def find_by_resource_id(nodes: list[UiNode], wanted: str) -> UiNode | None:
    """按资源 id 找节点；可以只给后半段（`send_btn` 而不是 `com.x:id/send_btn`）。

    为什么单独一路而不并进 `find_in_tree`：图标按钮常常 text 与 content-desc 都是空的，
    文字那条路必然落空；而 resource-id 是开发时写进布局的，改版也很少动——它是三条
    语义定位里最稳的一条。子串匹配是刻意的：完整 id 带包名前缀，让模型抄全等于逼它
    复制一长串无关字符，抄错一个字符就找不到。

    排序与 `find_in_tree` 一致（精确 > 可点可用 > 面积小），理由也一样：一个列表项和
    它内部的按钮常常共用前缀，取最外层会得到"点在整个列表上"这种没用的结论。
    """
    want = wanted.strip()
    if not want:
        return None
    best: UiNode | None = None
    best_key: tuple[bool, bool, int] | None = None
    for node in nodes:
        if node.bounds is None or not node.resource_id:
            continue
        x1, y1, x2, y2 = node.bounds
        if x2 <= x1 or y2 <= y1:
            continue
        if want not in node.resource_id:
            continue
        key = (
            node.resource_id != want,
            not (node.clickable and node.enabled),
            (x2 - x1) * (y2 - y1),
        )
        if best_key is None or key < best_key:
            best, best_key = node, key
    return best


def label_at_point(nodes: list[UiNode], x: int, y: int) -> str | None:
    """(x, y) 这个点上人眼看到的文字；这个点上读不出文字时返回 None。
    落点校验必须问"这个点上有什么"，不能问"盖住这个点的某个节点写着什么"：桌面这类
    界面里，盖住一点的往往是一层套一层的整屏容器，它们自己还带着文字（「第 1 屏，共 3 屏」）
    或左上角第一个子节点的文字（「天气」），与落点毫无关系。真机两次实测：模型指对了状态栏
    的电池图标，两次都被判成"落点对不上"。

    所以只认**盖住这个点的最小节点**自己的文字。它没有文字就是读不出来——那是"核对不了"，
    不是"对不上"，该由调用方报 unverified 而不是 mismatch。
    """
    covering = [
        node
        for node in nodes
        if node.bounds is not None
        and node.bounds[0] <= x <= node.bounds[2]
        and node.bounds[1] <= y <= node.bounds[3]
    ]
    if not covering:
        return None
    # 面积小的优先：点在「蓝牙」这行文字上时，要读文字本身，而不是读包着它的整行。
    smallest = min(covering, key=lambda node: _area(node.bounds))
    return (smallest.text or smallest.desc).strip() or None


def _area(bounds: tuple[int, int, int, int] | None) -> int:
    """节点面积；`bounds` 缺失按 0 算（`covering` 里的节点都有 bounds，只为类型收敛）。"""
    if bounds is None:
        return 0
    return (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])


# —————————————————————————— 模型调用 ——————————————————————————


class VisionLocator(Protocol):
    """capability 层对视觉定位器的最低要求。

    用 Protocol 而不是直接依赖 `OpenAiCompatAdapter`：`mobile_locate` 的判定逻辑
    （控件树优先、落点校验、弃答）必须能脱离网络被穷举测试，注入一个假实现即可。
    与 `MobileStore` 同一个手法。
    """

    model: str

    async def locate(
        self, *, image_png: bytes, image_size: tuple[int, int], description: str
    ) -> str:
        """返回模型的**原始文本**，解析由调用方做（解析规则要能单独测）。"""
        ...


class VisionEnumerator(Protocol):
    """可选能力：看一屏，列出上面有什么。

    独立于 `VisionLocator`：`mobile_locate` 只需要 `locate`，不该被迫实现枚举。
    capability 层用 `isinstance`/`getattr` 探测，没实现就退回"不自动看图"。
    """

    model: str

    async def enumerate(self, *, image_png: bytes, image_size: tuple[int, int]) -> str:
        """返回模型的**原始文本**，格式解析交给调用方。"""
        ...


ENUMERATE_SYSTEM = """你是一个手机界面元素枚举器。

给你一张手机截图，列出屏幕上**可见且可点**的元素。只做描述，不要判断该点哪个。

规则：
- 只输出一行 JSON：{"summary": "<这一屏是什么，一句话>", "items": [{"label": "<元素上看到的文字>", "x": <整数>, "y": <整数>}, ...]}
- x/y 按**千分比**：0-1000 表示从左到右、从上到下。正中央是 {"x": 500, "y": 500}。
- 取每个元素的**中心点**，不要取边缘。
- **最多 12 个**，这是硬上限，超出部分会被丢弃。按重要程度从上到下挑，宁可少列也不要超。
- 不要列状态栏信息（时间、日期、电量、信号）和标题文字这类**点了没反应**的东西，它们占满了额度就没有位置给真正的按钮。
- 看不清就少列，不要猜。
- 图上没有可点元素时输出 {"summary": "<描述>", "items": []}。
- 不要解释、不要代码块、不要任何标签。"""


class OpenAiVisionLocator:
    """用 `llm/openai_compat.py` 发"图 + 指令"，自己写提示词与解析。

    刻意不引入 Open-AutoGLM 的任何代码（任务书 §6.3），也不给主运行时加 `openai` /
    `Pillow` 依赖（§6.2）：图直接发原图，实测 1080×2340（2.8MB）与 2560×1600（4.7MB）
    模型都收。
    """

    def __init__(
        self,
        adapter: LlmAdapter,
        model: str,
        *,
        attempts: int = 4,
        backoff_s: tuple[float, ...] = (2.0, 6.0, 15.0),
        max_tokens: int = 512,
        enumerate_max_tokens: int = 1536,
        session_id: str = "ua-mobile-vision",
    ) -> None:
        self._adapter = adapter
        self.model = model
        self._attempts = max(1, attempts)
        self._backoff = backoff_s
        self._max_tokens = max_tokens
        # 枚举的输出量是定位的十几倍：定位只回一个坐标，枚举要回一屏元素。
        # 真机上两者共用 512 时，20 个元素的回复会断在 JSON 中间，
        # 于是 `json.loads` 整体失败、兜底静默失效（见 parse_enumeration 第 2 层）。
        self._enumerate_max_tokens = max(max_tokens, enumerate_max_tokens)
        # 网关的会话黏性头（opencode 缺了直接 400 MissingSessionID）取自 `LlmRequest`。
        # 这里给固定值而不是每个请求新生成：视觉请求无状态，黏在同一个后端上反而少一次
        # 冷启动；适配器只在配了 `session_header` 时才真正把它发出去，本地 Ollama 无感。
        self._session_id = session_id

    async def locate(
        self, *, image_png: bytes, image_size: tuple[int, int], description: str
    ) -> str:
        return await self._ask(
            system=LOCATE_SYSTEM,
            image_png=image_png,
            image_size=image_size,
            extra_text=f"目标控件：{description}",
            action="视觉定位",
        )

    async def enumerate(self, *, image_png: bytes, image_size: tuple[int, int]) -> str:
        return await self._ask(
            system=ENUMERATE_SYSTEM,
            image_png=image_png,
            image_size=image_size,
            extra_text="列出这一屏上可见且可点的元素。",
            action="视觉枚举",
            max_tokens=self._enumerate_max_tokens,
        )

    async def _ask(
        self,
        *,
        system: str,
        image_png: bytes,
        image_size: tuple[int, int],
        extra_text: str,
        action: str,
        max_tokens: int | None = None,
    ) -> str:
        budget = self._max_tokens if max_tokens is None else max_tokens
        request = LlmRequest(
            model=self.model,
            messages=[
                SystemMessage(content=[TextBlock(text=system)]),
                UserMessage(
                    content=[
                        ImageBlock(
                            media_type="image/png",
                            data_base64=base64.b64encode(image_png).decode("ascii"),
                        ),
                        TextBlock(text=f"图片尺寸：{image_size[0]}x{image_size[1]}\n{extra_text}"),
                    ]
                ),
            ],
            temperature=0.0,
            max_tokens=budget,
            session_id=self._session_id,
        )

        last: LlmError | None = None
        for attempt in range(self._attempts):
            try:
                # R13：这里的 `_adapter` 由 `_build_vision_locator` 用 UA_MOBILE_VISION_*
                # 单独构造，不来自主 LlmRegistry；它是只读定位器，按设计不占主模型额度。
                folded = fold_chunks([chunk async for chunk in self._adapter.stream(request)])
            except LlmError as exc:
                # 429 与 5xx 已经被标成 retryable；别的错误重试只是白等。
                last = exc
                if not exc.retryable or attempt == self._attempts - 1:
                    break
                await asyncio.sleep(self._backoff[min(attempt, len(self._backoff) - 1)])
                continue
            if folded.error is not None:
                raise MobileError(
                    ActionStatus.FAILED,
                    f"视觉模型返回了错误流（{folded.error.code}）：{folded.error.message}",
                )
            text = "".join(
                block.text for block in folded.message.content if isinstance(block, TextBlock)
            )
            reasoning = "".join(
                block.text for block in folded.message.content if isinstance(block, ReasoningBlock)
            )
            out = (text or reasoning).strip()
            if not out:
                raise MobileError(
                    ActionStatus.FAILED,
                    f"视觉模型没有返回任何内容（正文与思维链都是空的），无法{action}",
                )
            if not text.strip() and folded.finish is FinishReason.MAX_TOKENS:
                # 思维链被 max_tokens 截断、正文还没开始写。这时去解析思维链里的数字
                # 等于把"模型在自言自语"当成坐标，会得到一个看起来合理其实瞎编的落点。
                raise MobileError(
                    ActionStatus.FAILED,
                    f"视觉模型把 {budget} token 全用在思考上、正文为空（思维链 "
                    f"{len(reasoning)} 字）。本地 Ollama 模型请把 "
                    "UA_MOBILE_VISION_REASONING_EFFORT 设为 none，或调大 "
                    "UA_MOBILE_VISION_MAX_TOKENS",
                )
            return out

        raise MobileError(
            ActionStatus.FAILED,
            f"{action}调用失败（试了 {self._attempts} 次）：{last}",
        )

    async def aclose(self) -> None:
        aclose = getattr(self._adapter, "aclose", None)
        if aclose is not None:
            await aclose()


__all__ = [
    "ENUMERATE_SYSTEM",
    "LOCATE_SYSTEM",
    "OpenAiVisionLocator",
    "VisionEnumerator",
    "VisionLocator",
    "find_by_resource_id",
    "find_in_tree",
    "is_abstention",
    "label_at_point",
    "label_match",
    "labels_agree",
    "parse_coordinates",
    "parse_enumeration",
    "to_screen_px",
    "visible_label",
    "weak_label_match",
]
