"""Mobile World 的 capability 定义：M0 只读三件套。

这一层与 `home/caps.py` 同样的边界：**只说"能看什么"，不说"怎么看"**。
它不知道 adb、不知道 `uiautomator`、不知道 serial——换成一个 Companion App 的 WebSocket 实现时，
这里一个字都不用改。

`MobileStore` Protocol 与 `HomeStore` **故意长得不一样**：

| | HomeStore | MobileStore |
|---|---|---|
| 观察 | `observe()` **同步**——状态由设备推送维护在缓存里 | `observe()` **async**——屏幕没有推送，必须现场抓 |
| 动作 | 五个语义动作（turn_on / lock / …） | M0 没有动作；M1 起是 tap / swipe / key / text |
| 目标 | 多个实体，按 `entity_id` 寻址 | 一台设备，按 serial 固定 |

强行把两者统一成"一个 observe + 一组动作"的接口，会让 Home 的同步观察变成多余的 async，
或者让 Mobile 的现场抓取伪装成"读缓存"——后者更糟，模型会以为看到的是实时状态。
**共享 ActionResult 五态就够了，不必共享形状。**
"""

from __future__ import annotations

import dataclasses
import functools
from math import hypot
from time import monotonic
from typing import Any, Protocol

from pydantic import BaseModel, Field, model_validator

from universal_agent.kernel.errors import ErrorCode
from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.worlds.mobile.attachments import AttachmentStore, png_size, trim_to_png
from universal_agent.worlds.mobile.attribution import instrument
from universal_agent.worlds.mobile.model import (
    ACTIVITY_PATTERN,
    PACKAGE_PATTERN,
    TEXT_INPUT_MAX_CHARS,
    ActionSnapshot,
    ContentMovement,
    DeviceInfo,
    KeyName,
    LocateConfidence,
    LocateResult,
    MobileError,
    MobileSnapshot,
    ScreenshotRef,
    SwipeDelivery,
    SwipeSnapshot,
    UiNode,
    Verification,
    VisualObservation,
    input_text_problem,
    launch_problem,
)
from universal_agent.worlds.mobile.sensitive import (
    SensitiveHit,
    assess_action,
    assess_typing,
)
from universal_agent.worlds.mobile.verify import (
    SwipeVerdict,
    Verdict,
    hit_test,
    shift_phrase,
    verify_back,
    verify_cleared,
    verify_home,
    verify_launch,
    verify_swipe,
    verify_tap,
    verify_text,
)
from universal_agent.worlds.mobile.vision import (
    VisionLocator,
    find_in_tree,
    is_abstention,
    label_at_point,
    labels_agree,
    parse_coordinates,
    parse_enumeration,
    to_screen_px,
    visible_label,
    weak_label_match,
)

# 一次观察喂给模型的字符上限。节点数上限在适配器里（默认 60），
# 但"60 个节点每个 120 字"仍可能上万字，所以这里再加一道按字符的闸。
_MAX_CONTENT_CHARS = 3_600
_MAX_NODES_IN_TEXT = 40
# 一台手机装 300 个包很常见，全量塞进上下文只是烧 token；超出的部分让模型用 query 缩小。
_MAX_LISTED_PACKAGES = 120


class MobileStore(Protocol):
    """capability 层对手机世界的最低要求：三个观察 + 五个动作。

    所有方法都是 async，因为它们**都真的在做 I/O**（adb 往返 100ms~3s）。
    这是与 HomeStore 最本质的区别：那里只有"动作"是 async，因为观察读的是缓存。

    `tap` / `press_key` / `input_text` / `launch_app` 只负责**送达**，不返回状态、
    不做判断——"成功"是屏幕说了算，而屏幕由 capability 层在动作前后各抓一次来比对。
    store 不参与判定，也就没法把"命令发出去了"伪装成"操作成功了"。

    `swipe` 是唯一的例外，它多返回一个 `SwipeDelivery`：手势有惯性，调用方必须知道
    内容停没停，否则拿半路快照算位移会算错。它仍然不判断成败。

    `capture_png()` 与 `screenshot()` 拍的是同一张图，区别只在**给什么**：前者给字节
    （视觉定位器要把图发给模型），后者落盘并给引用。合成一个方法就得让定位器先落盘
    再读回来，只为拿一份内存里已有的数据。
    """

    serial: str

    async def device_info(self) -> DeviceInfo: ...

    async def observe(self) -> MobileSnapshot: ...

    async def screenshot(self) -> ScreenshotRef: ...

    async def capture_png(self) -> bytes: ...

    async def tap(self, x: int, y: int) -> None: ...

    async def press_key(self, key: KeyName) -> None: ...

    async def input_text(self, text: str) -> None: ...

    async def clear_text(self) -> None: ...

    async def unicode_text_supported(self) -> bool: ...

    async def list_packages(self, query: str = "") -> list[str]: ...

    async def launch_app(self, package: str, activity: str | None = None) -> None: ...

    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int
    ) -> SwipeDelivery: ...

    async def home_component(self) -> str | None: ...


class NoArgs(BaseModel):
    """只读工具不需要参数。空模型而不是 `BaseModel` 本身：后者生成的 schema 不能用。"""


class TapArgs(BaseModel):
    """点击目标：优先用 `node` 编号，也可以直接给坐标。

    `node` 来自 `mobile_observe` 文本里的 `[n]`。用它而不是让模型自己算坐标，
    是为了消掉两处漂移：控件树坐标与输入坐标空间不同源，以及模型读 bounds
    时把中心点算错。给 node 时坐标由 World 从快照里取，模型不参与换算。

    上界 20000 只是挡住离谱输入（负值、天文学数字），**真正的边界校验在设备层**：
    必须与 `mobile_observe` 拿到的分辨率比对，否则 4K 屏和 720p 屏要用两套常量。
    """

    node: int | None = Field(
        default=None,
        ge=0,
        description="mobile_observe 里的 [n] 编号；给了就按节点 bounds 中心点点击",
    )
    x: int | None = Field(default=None, ge=0, le=20_000, description="屏幕像素 x")
    y: int | None = Field(default=None, ge=0, le=20_000, description="屏幕像素 y")

    @model_validator(mode="after")
    def _require_target(self) -> TapArgs:
        if self.node is not None:
            return self
        if self.x is None or self.y is None:
            raise ValueError("必须给 node，或者同时给 x 和 y")
        return self


class KeyArgs(BaseModel):
    """系统按键。是枚举而不是 keycode：模型没有「输入任意键值」的通道。"""

    key: KeyName = Field(description="back=返回上一屏；home=回到桌面")


class TextArgs(BaseModel):
    """往当前焦点控件输入文本。

    ASCII 一定能打；中文等非 ASCII 取决于设备端输入法——装了 ADB Keyboard 并设为默认
    时可用，否则会被**明确拒绝**。所以这里的 `description` 必须把边界说清楚：
    模型看到边界才不会去试中文，比它试完再收到一条拒绝更省事。

    字符域的真正判定在 `model.input_text_problem`（handler 里先调它，store 里再调
    一次）。这里只挡形状：空串与超长，这两个不必等一次 observe 才发现。
    """

    text: str = Field(
        min_length=1,
        max_length=TEXT_INPUT_MAX_CHARS,
        description=(
            "要输入的文字。ASCII 字母、数字、空格与 `.,:@_-+=/` 一定能打；"
            "中文等非 ASCII 字符在设备装了 ADB Keyboard 并设为默认输入法时也能打，"
            "否则会被**明确拒绝**（不会静默丢弃或改写）。"
            "输入前先用 mobile_tap 点一下目标输入框，让它获得焦点"
        ),
    )


class ListAppsArgs(BaseModel):
    """列出设备上已安装的包名。

    包名里**没有中文名**：adb 给不出应用标签。所以过滤只能按包名里的词
    （`browser` / `settings` / `wechat`），不能按「浏览器」这种应用名。
    """

    query: str = Field(
        default="",
        max_length=60,
        description="按包名里的子串过滤（不区分大小写），如 browser、settings；留空返回全部",
    )


class LaunchArgs(BaseModel):
    """启动一个 App。

    `package` 是**包名**不是应用名：应用名是多语言的人类标签，同一台机器上
    可能有两个 App 都叫「设置」。包名在 `mobile_observe` 的前台字段里能直接读到。
    """

    package: str = Field(
        min_length=2,
        max_length=200,
        pattern=PACKAGE_PATTERN,
        description="Android 包名，如 com.android.settings（**不是**应用名「设置」）",
    )
    activity: str | None = Field(
        default=None,
        max_length=200,
        pattern=ACTIVITY_PATTERN,
        description=(
            "可选的 Activity 名（如 .Settings）。一般留空：留空时由系统解析该包的 "
            "launcher activity，解析不到再退 monkey"
        ),
    )


class LocateArgs(BaseModel):
    """按文字描述找一个控件的坐标（**只定位，不点击**）。

    描述要写**屏幕上能看到的文字**（"蓝牙"、"齿轮"、"45秒"），不是控件类型：
    定位器最后要拿落点控件上的文字与它比对，写"那个开关"这种描述就没法核对。
    """

    description: str = Field(
        min_length=1,
        max_length=120,
        description="目标控件上人眼看到的文字，如「蓝牙」「设置」「齿轮」；越具体越好",
    )


class SwipeArgs(BaseModel):
    """滑动手势。

    四个绝对坐标而不是 `(x, y, dx, dy)` 或方向枚举：**落点决定这一划落在哪个容器里**，
    验证必须知道它；方向枚举会逼代码自己猜起点（从容器中心？屏幕中心？），
    模型反而失去"从这一行的位置往上划"的能力。

    `duration_ms` 不让它省：Android 的 `input swipe` 省略时长等于 0ms，就是一次高速 fling，
    位移由惯性决定、模型无法预测。所以这里给死默认值并卡上下限。
    """

    start_x: int = Field(ge=0, le=20_000, description="滑动起点 x（像素）；先 mobile_observe 拿分辨率与 bounds")
    start_y: int = Field(ge=0, le=20_000, description="滑动起点 y（像素）；不要落在状态栏/底部导航/左右边缘")
    end_x: int = Field(ge=0, le=20_000, description="滑动终点 x（像素）")
    end_y: int = Field(ge=0, le=20_000, description="滑动终点 y（像素）")
    duration_ms: int = Field(
        default=300,
        ge=100,
        le=1500,
        description="手势时长（毫秒），100–1500，默认 300。太短会变成一次高速 fling",
    )


# —— 滑动的几何约束 ——

# **手指**移动距离下限：低于它就更接近一次点击（touch slop ≈ 8dp），可能误触界面元素。
# 它和内容位移阈值（verify._MIN_CONTENT_SHIFT_PX = 24）是**两个不同指标**：
# 手势 60px 管"算不算一次滑动"，内容 24px 管"内容动没动"。混用会让
# "手指划了 200px、内容只动 10px"（阻尼/到边界）被误判成手势无效。
_MIN_GESTURE_DISTANCE_PX = 60

# 系统手势带（dp）。起点落在带内会被系统当成长按/下拉/返回，而不是滚动。
# 底部取 48 而不是 24：三键导航栏本身就有 48dp 高，手势导航的"上滑回家"热区也在最底部。
# 误拦的代价是一次 FAILED（模型改参数重试），漏拦的代价是页面被系统带走且不可逆。
_EDGE_TOP_DP = 24
_EDGE_BOTTOM_DP = 48
_EDGE_SIDE_DP = 20
# density 拿不到时**不能按 1x 折算**——那会把带算小，等于漏拦。
# 按 4x（640dpi）折算，带最宽、拒绝最多，属于保守方向的错。
_UNKNOWN_DENSITY_ASSUMPTION = 4.0


def _px_per_dp(density: int | None) -> float:
    if density is None or density <= 0:
        return _UNKNOWN_DENSITY_ASSUMPTION
    return density / 160.0


def _check_point(info: DeviceInfo, x: int, y: int, role: str) -> None:
    """坐标必须落在**这台设备**的屏幕内（起点与终点各查一次）。"""
    if info.width is None or info.height is None:
        raise MobileError(
            ActionStatus.FAILED,
            "无法确定屏幕分辨率（wm size 没有返回），不敢滑动：坐标可能落在屏幕外",
        )
    if not (0 <= x < info.width and 0 <= y < info.height):
        raise MobileError(
            ActionStatus.FAILED,
            f"{role} ({x}, {y}) 超出屏幕范围 {info.width}x{info.height}。"
            "请先用 mobile_observe 确认分辨率与控件 bounds",
        )


def _check_swipe(info: DeviceInfo, args: SwipeArgs) -> None:
    """滑动的三道门：屏幕内 → 手势够长 → 起点不在系统手势带里。"""
    _check_point(info, args.start_x, args.start_y, "起点")
    _check_point(info, args.end_x, args.end_y, "终点")

    distance = hypot(args.end_x - args.start_x, args.end_y - args.start_y)
    if distance < _MIN_GESTURE_DISTANCE_PX:
        raise MobileError(
            ActionStatus.FAILED,
            f"滑动距离只有 {distance:.0f}px（下限 {_MIN_GESTURE_DISTANCE_PX}px）："
            "这么短的手势更接近一次点击或长按，可能误触界面元素。"
            "请把终点挪远一些；如果本来就只是想点一下，用 mobile_tap",
        )

    assert info.width is not None and info.height is not None  # _check_point 已保证
    width, height = info.width, info.height
    assumed = info.density is None or info.density <= 0
    per_dp = _px_per_dp(info.density)
    top = int(round(_EDGE_TOP_DP * per_dp))
    bottom = int(round(_EDGE_BOTTOM_DP * per_dp))
    side = int(round(_EDGE_SIDE_DP * per_dp))

    safe_top, safe_bottom = top, height - 1 - bottom
    safe_left, safe_right = side, width - 1 - side
    if safe_bottom <= safe_top or safe_right <= safe_left:
        raise MobileError(
            ActionStatus.FAILED,
            f"这块屏幕去掉系统手势带后没有可滑动的区域（{width}x{height}，"
            f"上下各留 {top}/{bottom}px、左右各留 {side}px）。不做这次滑动",
        )

    band: tuple[str, int, int, str] | None = None
    if args.start_y < top:
        band = ("顶部状态栏/通知区", 0, top - 1, "拉下通知栏")
    elif args.start_y > safe_bottom:
        band = ("底部导航/手势区", height - bottom, height - 1, "回到桌面或打开最近任务")
    elif args.start_x < side:
        band = ("左侧边缘返回区", 0, side - 1, "触发返回手势")
    elif args.start_x > safe_right:
        band = ("右侧边缘返回区", width - side, width - 1, "触发返回手势")

    if band is not None:
        name, lo, hi, what = band
        note = "（density 未知，按 4x 保守折算）" if assumed else ""
        raise MobileError(
            ActionStatus.FAILED,
            f"滑动起点 ({args.start_x}, {args.start_y}) 落在{name}（{lo}–{hi}px）："
            f"从这里起手会被系统当成{what}，而不是滚动内容。"
            f"请从内容区开始，例如 x 在 {safe_left}–{safe_right}、y 在 {safe_top}–{safe_bottom} 之间{note}",
        )


def _failure(target: str, exc: MobileError) -> ToolOutcome:
    return ToolOutcome(
        content=f"{target}：{exc.message}",
        is_error=True,
        # 与世界层其它失败一致：对 Agent Loop 而言都是"这个动作没成"，
        # 细分在 action.status 里——那是给模型判断下一步用的。
        code=str(ErrorCode.TOOL_FAILED),
        action=ActionResult(status=exc.status, target=target, detail=exc.message),
    )


_SENSITIVE_WHY = {
    "sensitive_target": "动作落点命中敏感特征",
    "sensitive_page": "当前屏幕存在敏感操作入口",
    "sensitive_password_field": "当前屏幕有密码输入框",
}


def _sensitive_refusal(
    target: str, header: str, hit: SensitiveHit, before: MobileSnapshot
) -> ToolOutcome:
    """命中敏感特征的拒绝：**动作没有发出**，手机保持原样。

    `snapshot` 放的是动作**前**那一屏——拒绝之后它就是当前屏幕，模型要靠它向人
    解释"我停在了哪"。`status` 用 FAILED：命令没被接受，重发同样的调用没有用。
    """
    why = _SENSITIVE_WHY.get(hit.evidence, hit.evidence)
    detail = (
        f"已拒绝执行（{why}：命中「{hit.feature}」，相关控件「{hit.label}」）。"
        "手机没有被触碰，屏幕保持原样。这一步必须由人在手机上完成；"
        "请把当前界面告诉用户并停下，**不要重发同样的动作**——同一屏上它还会被拒绝。"
    )
    return ToolOutcome(
        content=f"{target}：{detail}\n\n{_describe_frame(before)}",
        is_error=True,
        code=str(ErrorCode.TOOL_FAILED),
        value=ActionSnapshot(
            snapshot=before, verification="permission_denied", evidence=hit.evidence
        ).model_dump(mode="json"),
        action=ActionResult(status=ActionStatus.FAILED, target=target, detail=detail),
    )


def _describe_device(info: DeviceInfo) -> str:
    lines = [f"serial={info.serial}"]
    lines.append(f"model={info.model or '未知'}")
    if info.android_version:
        lines.append(f"android={info.android_version}（SDK {info.sdk}）" if info.sdk else f"android={info.android_version}")
    else:
        lines.append("android=未知")
    # 与 mobile_observe 报同一个口径（当前朝向）。朝向和面板自然尺寸写出来，是为了让模型
    # 知道这个宽高**转屏后会互换**，而不是把 1600x2560 当成这台设备永远不变的边界。
    notes = []
    if info.density:
        notes.append(f"{info.density}dpi")
    if info.orientation:
        notes.append(info.orientation)
    panel = (info.panel_width, info.panel_height)
    if None not in panel and panel != (info.width, info.height):
        notes.append(f"面板自然尺寸 {info.panel_width}x{info.panel_height}")
    resolution = info.resolution
    lines.append(
        f"resolution={resolution or '未知'}" + (f"（{'，'.join(notes)}）" if notes else "")
    )
    lines.append(
        "坐标系：resolution 是**当前朝向**下的屏幕尺寸，mobile_observe / mobile_tap / "
        "mobile_swipe 都用它；转屏后宽高互换"
    )
    lines.append(f"connection={info.connection.value}")
    lines.append(f"state={info.state.value}")
    return "\n".join(lines)


def _describe_node(node: UiNode) -> str:
    bits = [f"[{node.index}]", node.class_name.rsplit(".", 1)[-1] or "Node", f"「{node.label()}」"]
    if node.resource_id:
        bits.append(f"id={node.resource_id}")
    if node.bounds is not None:
        x1, y1, x2, y2 = node.bounds
        bits.append(f"({x1},{y1})-({x2},{y2})")
    marks: list[str] = []
    if node.clickable:
        marks.append("可点")
    if node.scrollable:
        marks.append("可滚动")
    if not node.enabled:
        marks.append("已禁用")
    if marks:
        bits.append(" ".join(marks))
    return " ".join(bits)


def _describe_snapshot(snapshot: MobileSnapshot) -> str:
    info = snapshot.device
    resolution = info.resolution or "未知"
    orientation = f"，{info.orientation}" if info.orientation else ""
    header = [
        f"设备：{info.model or '未知型号'}（Android {info.android_version or '未知'}，"
        f"{resolution}{orientation}，{info.connection.value}，{info.state.value}）",
    ]
    # 屏幕熄灭 / 变暗 / 停在锁屏时单独说一行：它决定了下面这份节点列表能不能当界面看。
    if snapshot.unseen is not None:
        header.append(f"{snapshot.unseen}。")
    if snapshot.foreground is not None:
        header.append(f"前台：{snapshot.foreground.component}")
    else:
        # 如实说不知道。锁屏、系统对话框、部分 ROM 的 dumpsys 输出都会拿不到焦点窗口，
        # 编一个"桌面"会让模型对着错误的界面推理。
        header.append("前台：未知（dumpsys 未给出当前焦点窗口）")

    kept = len(snapshot.nodes)
    header.append(
        f"可见节点 {kept} 个（原始 {snapshot.total_nodes} 个节点，纯布局容器已省略）"
    )

    lines = list(header)
    if snapshot.visual is not None:
        lines.append(
            f"控件树不可用（{snapshot.visual.reason}），已自动看图补充 "
            f"{len(snapshot.visual.candidates)} 个节点（来源 vision，"
            f"耗时 {snapshot.visual.elapsed_ms}ms）：{snapshot.visual.summary}"
        )
    used = sum(len(line) + 1 for line in lines)
    shown = 0
    tree_count = len(snapshot.nodes) - (
        len(snapshot.visual.candidates) if snapshot.visual is not None else 0
    )
    for node in snapshot.nodes:
        if shown >= _MAX_NODES_IN_TEXT:
            break
        line = _describe_node(node)
        if node.index >= tree_count:
            line += " ·来源 vision，落点未经控件树核对"
        if used + len(line) + 1 > _MAX_CONTENT_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1

    hidden = kept - shown
    if snapshot.truncated or hidden > 0:
        reason = []
        if snapshot.truncated:
            reason.append("节点数超过上限")
        if hidden > 0:
            reason.append(f"另有 {hidden} 个节点因长度限制未列出")
        lines.append(f"（已截断：{'；'.join(reason)}）")
    if kept == 0:
        lines.append(_empty_tree_note(snapshot))
    return "\n".join(lines)


def _empty_tree_note(snapshot: MobileSnapshot) -> str:
    """空树的解释：只说量到的事实。

    空树本身没有含义——小米平板 5 实测，熄屏前后的那几秒里 uiautomator 稳定只给出
    SystemUI 的两个遮罩节点，退出码还是 0；而同一块桌面在亮屏解锁时连续 8 次 dump
    逐字节相同。所以先看屏幕状态：看不见界面时，空树说明的是屏幕，不是界面内容。
    """
    if snapshot.unseen is not None:
        return (
            "（控件树此时读不到应用界面，**这不代表屏幕上没有内容**。"
            "需要用户点亮屏幕并解锁后再重新 mobile_observe；不要据此判断界面上有什么）"
        )
    return (
        "（屏幕亮着，但这一屏没有可读文本或可交互节点：可能是自绘界面（游戏、视频、相机取景），"
        "也可能是界面正在切换、这次没读到。隔一两秒再 mobile_observe 一次，"
        "仍然为空就用 mobile_locate 看图定位）"
    )



def visual_trigger(snapshot: MobileSnapshot) -> str | None:
    """客观判断这次 observe 是否该自动看图。**纯函数**，便于穷举测试。

    绝不引入"模型觉得该看屏"这类主观条件：模型看不见的东西不能靠它自己判断。
    熄屏 / 锁屏时返回 None——那时树为空说明的是屏幕，看图也看不到应用界面（C1）。
    """
    if snapshot.unseen is not None:
        return None
    if not snapshot.nodes:
        return "tree_empty"
    # 全是没文字的图标：树里有节点但模型无从知道它们是什么。
    if all(not node.text and not node.desc for node in snapshot.nodes):
        return "no_labels"
    return None


async def augment_with_vision(
    snapshot: MobileSnapshot,
    *,
    locator: Any,
    store: MobileStore,
    reason: str,
    attachments: AttachmentStore | None,
    cache: dict[str, tuple[float, VisualObservation]],
    cache_key: str,
    cache_ttl_s: float = 120.0,
) -> MobileSnapshot | None:
    """调一次视觉枚举，把结果并进快照。失败返回 None——树仍可用，不能拖垮 observe。

    缓存键里带一个**代次**（每次写动作后 +1，见 `build_mobile_tools`），而不是只靠计时。

    这不是为了省时间，是为了编号稳定：`tap(node=0)` 出发前会重新观察，若这一跳
    重新枚举一遍，模型看到的 [0] 和真正点下去的 [0] 就可能不是同一个元素——真机
    实测两次枚举同一屏，落点已经从 280 漂到 272，速度慢时（枚举 13~26s）还会漂得更多。

    用代次而不是截图哈希，是因为状态栏时钟每分钟改变像素：实测枚举一次要 26s，
    跨整分钟的概率接近一半，哈希会假性失效。代次只看"用户/动作有没有改变屏幕"，
    不受渲染噪声影响。
    """
    hit = cache.get(cache_key)
    now = monotonic()
    if hit is not None and now - hit[0] < cache_ttl_s:
        # 缓存的是整份 VisualObservation，命中时同样要把候选节点并进当前快照。
        # 漏掉这步会让 observe 看得到 [n]、紧接着的 tap 却说节点不存在。
        return snapshot.model_copy(
            update={
                "nodes": [*snapshot.nodes, *hit[1].candidates],
                "visual": hit[1],
            }
        )

    started = monotonic()
    try:
        image = trim_to_png(await store.capture_png())
        width, height = png_size(image)
        raw = await locator.enumerate(image_png=image, image_size=(width, height))
    except MobileError:
        # 视觉是兜底，不是主链路：它失败要如实记录，但 observe 本身仍成功。
        return None
    except Exception:
        return None

    parsed = parse_enumeration(raw)
    if parsed is None:
        return None
    summary, items = parsed
    if not items:
        return None

    offset = len(snapshot.nodes)
    screen_w = snapshot.device.width or width
    screen_h = snapshot.device.height or height
    candidates: list[UiNode] = []
    for i, (label, rx, ry) in enumerate(items):
        x = max(0, min(round(rx / 1000 * screen_w), screen_w - 1))
        y = max(0, min(round(ry / 1000 * screen_h), screen_h - 1))
        candidates.append(
            UiNode(
                index=offset + i,
                text=label,
                clickable=True,
                bounds=(x, y, x, y),
            )
        )

    saved = attachments.save_png(image) if attachments is not None else None
    visual = VisualObservation(
        reason=reason,
        model=getattr(locator, "model", ""),
        summary=summary,
        candidates=candidates,
        elapsed_ms=int((monotonic() - started) * 1000),
        screenshot_path=str(saved.path) if saved is not None else None,
    )
    cache[cache_key] = (now, visual)
    # 编号接在树节点之后，tap(node=n) 不需要知道它来自哪条通道。
    return snapshot.model_copy(update={"nodes": [*snapshot.nodes, *candidates], "visual": visual})


def _check_bounds(info: DeviceInfo, x: int, y: int) -> None:
    """坐标必须落在**这台设备**的屏幕内。

    参数层的 `le=20000` 只挡住离谱输入；真正的边界要拿 `wm size` 比。
    越界报 FAILED 而不是 UNREACHABLE：重试同样的坐标没有意义，模型该改参数。
    """
    if info.width is None or info.height is None:
        raise MobileError(
            ActionStatus.FAILED,
            "无法确定屏幕分辨率（wm size 没有返回），不敢点击：坐标可能落在屏幕外",
        )
    if not (0 <= x < info.width and 0 <= y < info.height):
        raise MobileError(
            ActionStatus.FAILED,
            f"坐标 ({x}, {y}) 超出屏幕范围 {info.width}x{info.height}。"
            "请先用 mobile_observe 确认分辨率与控件 bounds",
        )


def _describe_frame(snapshot: MobileSnapshot) -> str:
    where = snapshot.foreground.component if snapshot.foreground is not None else "未知"
    frame = f"当前界面：前台 {where}，可见节点 {len(snapshot.nodes)} 个"
    if snapshot.unseen is not None:
        frame += f"；{snapshot.unseen}"
    return frame


def _unseen_refusal(target: str, action: str, before: MobileSnapshot) -> ToolOutcome:
    """屏幕看不见界面时拒绝动作：**设备没有被触碰**。

    与敏感页面的拒绝是同一个道理——看不见就既不知道会碰到哪里，事后也验证不了。
    实测里最要紧的一种：锁屏的密码框也是输入框，而熄屏时控件树是空的，
    敏感特征无从匹配；不在这一步拦住，下一段文字就会被打进一个看不见的框里。
    """
    detail = (
        f"没有执行{action}：{before.unseen}，控件树里读到的不是应用界面——"
        "既看不见该操作哪里，操作之后也无法验证结果。"
        "需要用户点亮屏幕并解锁，再重新 mobile_observe；"
        "**不要重发这个动作**，也不要尝试滑动或输入密码去解锁"
    )
    return ToolOutcome(
        content=f"{target}：{detail}\n\n{_describe_frame(before)}",
        is_error=True,
        code=str(ErrorCode.TOOL_FAILED),
        action=ActionResult(status=ActionStatus.FAILED, target=target, detail=detail),
    )


def _after_unseen(
    after: MobileSnapshot, action: str, *, verification: Verification = "insufficient"
) -> SwipeVerdict | None:
    """动作之后屏幕看不见了：放弃结论，返回一条"无法确认"；看得见返回 None。

    为什么必须在判定之前拦：熄屏时输入框读出来是空的，`verify_cleared` 会把它判成
    "已清空"；前后节点从满树变成空壳，`verify_tap` 会把它判成"界面发生了变化"。
    两者都是屏幕状态造成的，不是动作的效果。前台那一类判定不受影响（它来自 dumpsys）。
    """
    if after.unseen is None:
        return None
    return SwipeVerdict(
        status=ActionStatus.MISMATCH,
        verification=verification,
        evidence="screen_not_visible",
        detail=(
            f"命令已送达，但动作之后{after.unseen}：看不到界面，无法确认{action}的效果。"
            "需要用户点亮屏幕并解锁后用 mobile_observe 再看一次，不要直接重发"
        ),
        movement=ContentMovement(measurable=False),
    )


def _action_outcome(
    target: str, header: str, verdict: Verdict, after: MobileSnapshot
) -> ToolOutcome:
    """把判定结论变成 ToolOutcome。

    content 的结构是固定的三段：**做了什么 → 凭什么这么判 → 现在是什么样**。
    缺第二段，模型就只会看到"成功/失败"，然后开始猜；缺第三段，它还得再观察一次。
    """
    lines = [header.rstrip("。") + "。", verdict.detail, "", _describe_frame(after)]
    if not verdict.ok:
        lines.append("（这次调用没有得到可验证的结果，先看当前屏幕再决定下一步，不要直接重发同样的动作）")
    return ToolOutcome(
        content="\n".join(lines),
        is_error=not verdict.ok,
        code=None if verdict.ok else str(ErrorCode.TOOL_FAILED),
        value=ActionSnapshot(
            snapshot=after, verification=verdict.verification, evidence=verdict.evidence
        ).model_dump(mode="json"),
        action=ActionResult(
            status=verdict.status,
            target=target,
            observed={
                "foreground": after.foreground.component if after.foreground else None,
                "nodes": len(after.nodes),
                "verification": verdict.verification,
            },
            detail=verdict.detail,
        ),
    )


def _swipe_outcome(
    target: str,
    args: SwipeArgs,
    verdict: SwipeVerdict,
    delivery: SwipeDelivery,
    after: MobileSnapshot,
) -> ToolOutcome:
    """滑动的输出：**三轴分行写**，而不是揉成一句"成功/失败"。

    | 行 | 轴 | 回答 |
    |---|---|---|
    | ① | Action Delivery | 命令送达到了吗 |
    | ② | Content Movement | 测到内容位移了吗、多少、方向 |
    | ③ | Task Achievement | 这次滑动达到目的了吗 |

    三行缺一不可：只有 ③ 时，模型分不清"没动"与"测不出"；只有 ② 时，
    它会把"内容动了"当成"滚到位了"。
    """
    movement = verdict.movement
    if not movement.measurable:
        move_line = (
            f"② 位移：**无法测量**（可匹配节点 {movement.matched} 个，至少要 2 个）——"
            "这不是「没动」，是「测不出」"
        )
    elif movement.moved:
        move_line = (
            f"② 位移：测得{shift_phrase(movement.axis or 'y', movement.px)}；"
            f"{movement.matched} 个可匹配节点参与测量"
        )
    else:
        move_line = (
            f"② 位移：测过了，位移 {movement.px}px，低于阈值 {movement.threshold_px}px（等于没动）；"
            f"{movement.matched} 个可匹配节点参与测量"
        )

    lines = [
        f"已从 ({args.start_x}, {args.start_y}) 滑到 ({args.end_x}, {args.end_y})，"
        f"手势 {args.duration_ms}ms（距离 {hypot(args.end_x - args.start_x, args.end_y - args.start_y):.0f}px）。",
        "① 送达：已送达（adb 接受了命令，未报错）",
        move_line,
        f"③ 结论：{verdict.detail}",
        "",
        _describe_frame(after)
        + ("；界面已静止" if delivery.stable else "；**界面未静止，快照可能仍在滚动**"),
    ]
    if not verdict.ok:
        lines.append("（这次调用没有得到可验证的结果，先看当前屏幕再决定下一步，不要直接重发同样的动作）")

    return ToolOutcome(
        content="\n".join(lines),
        is_error=not verdict.ok,
        code=None if verdict.ok else str(ErrorCode.TOOL_FAILED),
        value=SwipeSnapshot(
            snapshot=after,
            verification=verdict.verification,
            evidence=verdict.evidence,
            stable=delivery.stable,
            movement=movement,
        ).model_dump(mode="json"),
        action=ActionResult(
            status=verdict.status,
            target=target,
            observed={
                "foreground": after.foreground.component if after.foreground else None,
                "nodes": len(after.nodes),
                "verification": verdict.verification,
                "stable": delivery.stable,
                "measurable": movement.measurable,
                "moved": movement.moved,
                "shift_px": movement.px,
                "threshold_px": movement.threshold_px,
                "matched": movement.matched,
            },
            detail=verdict.detail,
        ),
    )


# 模型原文保留多少字符。定位器的输出只有一行 JSON，160 字足够看清它到底写了什么；
# 不设上限的话，一段跑偏的思维链会把工具结果撑到几千字。
_RAW_CLIP = 160


def _locate_outcome(result: LocateResult, lines: list[str]) -> ToolOutcome:
    """定位结果的统一出口。

    `is_error` 只在**没有可用坐标**时为真：没找到、解析不出、落点与目标对不上。
    "找到了但控件树无法确认"（自绘界面）不算错——那是这一层的能力边界，
    把它标成错误会让模型以为工具坏了，从而放弃一条本来能走通的路。
    """
    usable = result.found and result.confidence != "mismatch"
    return ToolOutcome(
        content="\n".join([f"定位「{result.description}」：", *lines]),
        is_error=not usable,
        code=None if usable else str(ErrorCode.TOOL_FAILED),
        value=result.model_dump(mode="json"),
    )


def _tree_locate(
    description: str, node: UiNode, nodes: list[UiNode]
) -> ToolOutcome:
    """控件树命中：不需要截图，也不需要模型。"""
    x1, y1, x2, y2 = node.bounds or (0, 0, 0, 0)
    x, y = (x1 + x2) // 2, (y1 + y2) // 2
    label = visible_label(node, nodes)
    clickable = node.clickable and node.enabled
    weak = weak_label_match(description, label)
    result = LocateResult(
        description=description,
        found=True,
        source="tree",
        x=x,
        y=y,
        bounds=node.bounds,
        clickable=clickable,
        confidence="unverified" if weak else "confirmed",
        landed_label=label,
    )
    if weak:
        lines = [
            f"控件树里只有一个**更长的文字**包含「{description}」：「{label}」，"
            f"中心 ({x}, {y})，bounds ({x1},{y1})-({x2},{y2})。",
            "依据：控件树文本匹配，**没有调用视觉模型**。",
            "这多半是提示语、说明文字或聚合页，而不是目标控件本身"
            "（真机上查「浏览器」命中过桌面提示「浏览器双指上滑即可展示服务卡片」）。"
            "先用 mobile_observe 看清楚这一屏，确认它就是目标再 mobile_tap；"
            "否则换一个更具体的描述重试。",
        ]
    else:
        lines = [
            f"在控件树里找到了「{label}」：中心 ({x}, {y})，bounds ({x1},{y1})-({x2},{y2})。",
            "依据：控件树文本匹配，**没有调用视觉模型**（控件树优先，视觉只是兜底）。",
        ]
    if not clickable:
        lines.append(
            "注意：这个节点本身不可点，点它的中心通常会落在包住它的那一行上。"
        )
    lines.append(f"要点击就调用 mobile_tap(x={x}, y={y})。")
    return _locate_outcome(result, lines)


def _vision_miss(
    description: str,
    *,
    why: str,
    raw: str,
    parse_error: bool,
    screenshot: ScreenshotRef | None,
) -> ToolOutcome:
    result = LocateResult(
        description=description,
        found=False,
        source="vision",
        parse_error=parse_error,
        screenshot=screenshot,
        raw=raw,
    )
    lines = [
        f"**没有找到**。{why}。",
        "依据：控件树里没有能对上名字的节点；"
        + ("模型原文：" + raw if raw else "模型没有返回内容"),
    ]
    if screenshot is not None:
        lines.append(f"截图：{screenshot.path}（供人复核这一屏到底有没有它）。")
    lines.append("不要凭印象编一个坐标去点；换个更具体的描述，或先让用户看这一屏。")
    return _locate_outcome(result, lines)


_WRITE_TOOLS = frozenset(
    {
        "mobile_tap",
        "mobile_swipe",
        "mobile_press_key",
        "mobile_input_text",
        "mobile_clear_text",
        "mobile_launch_app",
    }
)


def _bump_vision_generation(tool: ToolDefinition, generation: list[int]) -> ToolDefinition:
    """写动作执行后递增视觉代次：屏幕可能已经变了，上一代的枚举不能再复用。

    失败也要递增（`finally`）：点歪了、滑到一半被挡住，屏幕同样变了。
    """
    raw = tool.handler

    @functools.wraps(raw)
    async def wrapped(ctx: ToolContext, args: Any) -> ToolOutcome:
        try:
            return await raw(ctx, args)
        finally:
            generation[0] += 1

    return dataclasses.replace(tool, handler=wrapped)


def build_mobile_tools(
    store: MobileStore,
    *,
    simulated: bool = False,
    vision: VisionLocator | None = None,
    attachments: AttachmentStore | None = None,
    auto_vision: bool = False,
) -> list[ToolDefinition]:
    """造出 Mobile World 的 M0 capability。

    `simulated` 只影响描述文案：模型必须知道"这是假设备"，
    否则它会跟用户说"你的手机现在在设置页"，而真机可能根本没连。
    """
    note = "（当前连接的是模拟设备，数据是预设样本，不是真机）" if simulated else ""

    # 只有装了视觉、且显式打开自动模式时才参与汇流。
    # 用 getattr 探测 enumerate：老的 VisionLocator 实现只有 locate，不该被强制扩展。
    enumerator = (
        vision
        if auto_vision and vision is not None and hasattr(vision, "enumerate")
        else None
    )
    vision_cache: dict[str, tuple[float, VisualObservation]] = {}
    # 视觉枚举的"代次"：每执行一次写动作就 +1，等于宣告"屏幕内容可能变了"。
    # 同一代内复用同一份枚举，编号因此稳定；跨代必须重新看图。
    # 用可变容器而不是 nonlocal 整数，是为了让下面的闭包包装能直接改到它。
    generation = [0]

    async def _observed() -> MobileSnapshot:
        """动作前观察：树客观不可用时自动看图，编号与树节点连续。

        observe 工具和每个写动作的 before 都走这里——否则模型在 observe 里看到
        [n] 视觉节点，转头 tap 时重新观察却拿不到那个编号。
        """
        snapshot = await store.observe()
        if enumerator is None:
            return snapshot
        reason = visual_trigger(snapshot)
        if reason is None:
            return snapshot
        cache_key = (
            f"{store.serial}:"
            f"{snapshot.foreground.component if snapshot.foreground else '-'}:"
            f"{generation[0]}"
        )
        augmented = await augment_with_vision(
            snapshot,
            locator=enumerator,
            store=store,
            reason=reason,
            attachments=attachments,
            cache=vision_cache,
            cache_key=cache_key,
        )
        return augmented if augmented is not None else snapshot

    async def device_info(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            info = await store.device_info()
        except MobileError as exc:
            return _failure("mobile", exc)
        return ToolOutcome(
            content=_describe_device(info) + note,
            value=info.model_dump(mode="json"),
        )

    async def observe(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            snapshot = await _observed()
        except MobileError as exc:
            return _failure("mobile", exc)
        return ToolOutcome(
            content=_describe_snapshot(snapshot) + note,
            value=snapshot.model_dump(mode="json"),
        )

    async def screenshot(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            ref = await store.screenshot()
        except MobileError as exc:
            return _failure("mobile", exc)
        return ToolOutcome(
            # 明确告诉模型"图没给你"：不写这句，模型会以为自己已经看过画面，
            # 进而描述一个它根本没看到的界面。
            content=(
                f"截图已保存：{ref.path}（{ref.width}x{ref.height}，{ref.human_size}，"
                f"sha256={ref.sha256[:16]}…）。\n"
                "图片内容**没有**发送给模型。要了解界面内容请用 mobile_observe 读界面文本；"
                "该文件供人在本地查看。"
            ),
            value=ref.model_dump(mode="json"),
        )

    async def locate(ctx: ToolContext, args: LocateArgs) -> ToolOutcome:
        """先查控件树，查不到才看图；看图之后还要用控件树核对落点。"""
        target = f"mobile:{store.serial}"
        try:
            # 这里必须用原始树：locate 自己就是视觉兜底，若先被 observe 自动汇流
            # 塞进视觉节点，find_in_tree 会把刚编出来的标签当成"树里有"。
            before = await store.observe()
            if before.unseen is not None:
                return _unseen_refusal(target, f"定位「{args.description}」", before)
            node = find_in_tree(before.nodes, args.description)
            if node is not None:
                return _tree_locate(args.description, node, before.nodes)
            image = trim_to_png(await store.capture_png())
            image_size = png_size(image)
            saved = attachments.save_png(image) if attachments is not None else None
        except MobileError as exc:
            return _failure(target, exc)

        if vision is None:
            # 没装配视觉定位器时这个工具根本不会注册；这里是给"外部自行拼了工具表"的兜底。
            return _failure(
                target,
                MobileError(ActionStatus.FAILED, "没有装配视觉定位器，无法看图定位"),
            )
        locator = vision
        try:
            raw_text = await locator.locate(
                image_png=image, image_size=image_size, description=args.description
            )
        except MobileError as exc:
            return _failure(target, exc)

        raw_clip = raw_text.strip()[:_RAW_CLIP]
        raw = parse_coordinates(raw_text)
        if raw is None:
            return _vision_miss(
                args.description,
                why="视觉模型有输出，但里面解析不出坐标",
                raw=raw_clip,
                parse_error=True,
                screenshot=saved,
            )
        if is_abstention(raw):
            return _vision_miss(
                args.description,
                why="视觉模型弃答：这一屏上没有这个控件",
                raw=raw_clip,
                parse_error=False,
                screenshot=saved,
            )
        if before.device.width is None or before.device.height is None:
            return _failure(
                target,
                MobileError(
                    ActionStatus.FAILED,
                    "无法确定屏幕分辨率（wm size 没有返回），视觉给的千分比换算不出像素",
                ),
            )

        x, y = to_screen_px(raw, (before.device.width, before.device.height))
        hit = hit_test(before.nodes, x, y)
        # 标签要读**落点这个点**上的文字，不是 hit 那个节点整体的文字（见 vision.py）。
        landed = label_at_point(before.nodes, x, y) if hit is not None else None
        confidence: LocateConfidence
        if landed is None:
            confidence = "unverified"
        elif labels_agree(args.description, landed):
            confidence = "confirmed"
        else:
            confidence = "mismatch"

        result = LocateResult(
            description=args.description,
            found=True,
            source="vision",
            x=x,
            y=y,
            bounds=hit.bounds if hit is not None else None,
            clickable=hit is not None,
            confidence=confidence,
            landed_label=landed,
            screenshot=saved,
            raw=raw_clip,
        )
        given = f"模型给出千分比 ({raw[0]:.0f}, {raw[1]:.0f})，按屏幕 {before.device.width}x{before.device.height} 换算"
        if confidence == "confirmed":
            lines = [
                f"视觉定位到 ({x}, {y})。",
                f"依据：{given}；落点控件是「{landed}」，与目标一致（已用控件树核对）。",
            ]
        elif confidence == "unverified":
            clickable_count = sum(1 for item in before.nodes if item.clickable and item.enabled)
            why = (
                "这个位置上控件树没有可点节点"
                f"（这一屏可见节点 {len(before.nodes)} 个、可点 {clickable_count} 个），"
                "所以核对不了落点是不是目标。"
                if hit is None
                else f"落点落在 {hit.class_name} {hit.bounds} 里，这个位置上没有带文字的节点，"
                "所以核对不了它是不是目标。"
            )
            lines = [
                f"视觉定位到 ({x}, {y})，但**控件树无法确认**。",
                f"依据：{given}；{why}",
                "状态栏、自绘界面、游戏画面这类控件树看不到的东西属于这种情况。若你确认这就是目标，"
                f"可以调用 mobile_tap(x={x}, y={y})；否则先让用户看截图。",
            ]
        else:
            lines = [
                f"视觉定位到 ({x}, {y})，但**落点与目标对不上**。",
                f"依据：{given}；落点控件是「{landed}」，不是「{args.description}」。",
                "不要用这个坐标点击。先用 mobile_observe 看这一屏，或换一个更具体的描述重试。",
            ]
        if saved is not None:
            lines.append(f"截图：{saved.path}（{saved.width}x{saved.height}，供人复核）。")
        lines.append("控件树与截图是先后抓的（不是同一瞬间），界面若正在动，两者可能对不上。")
        # 敏感位置在这里只**提示**，不拒绝：定位器不碰设备，真正的门在 mobile_tap。
        # 提前说出来是为了让模型别把"能定位"当成"能点"。
        sensitive = assess_action(before, hit)
        if sensitive is not None:
            lines.append(
                f"注意：这个位置命中敏感特征「{sensitive.feature}」（相关控件「{sensitive.label}」）——"
                "mobile_tap 会拒绝执行，那一步要由人在手机上完成。"
            )
        return _locate_outcome(result, lines)

    async def tap(ctx: ToolContext, args: TapArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            # node 优先：坐标由 World 从快照取，不让模型自己读 bounds 换算。
            if args.node is not None:
                if args.node >= len(before.nodes):
                    raise MobileError(
                        ActionStatus.FAILED,
                        f"节点 [{args.node}] 不存在：本次快照只有 {len(before.nodes)} 个可交互节点。"
                        "编号来自最近一次 mobile_observe，界面变了要重新观察",
                    )
                node = before.nodes[args.node]
                if node.bounds is None:
                    raise MobileError(
                        ActionStatus.FAILED,
                        f"节点 [{args.node}]「{node.label()}」没有 bounds，无法算出点击位置",
                    )
                x1, y1, x2, y2 = node.bounds
                x, y = (x1 + x2) // 2, (y1 + y2) // 2
                what = f"节点 [{args.node}]「{node.label()}」({x}, {y})"
            else:
                # args.x / args.y 的非空性由 TapArgs 的 validator 保证。
                x, y = int(args.x), int(args.y)  # type: ignore[arg-type]
                what = f"({x}, {y})"

            # 看不见就不点：熄屏、变暗、锁屏时控件树里不是应用界面，落点和验证都无从谈起。
            if before.unseen is not None:
                return _unseen_refusal(target, f"点击 {what}", before)
            _check_bounds(before.device, x, y)
            # 敏感判定在**碰设备之前**：先看这一下落在哪，再决定发不发。
            hit = assess_action(before, hit_test(before.nodes, x, y))
            if hit is not None:
                return _sensitive_refusal(target, f"点击 {what}", hit, before)
            await store.tap(x, y)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = _after_unseen(after, "点击") or verify_tap(before, after, x, y)
        return _action_outcome(target, f"已点击 {what}", verdict, after)

    async def press_key(ctx: ToolContext, args: KeyArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            # 桌面组件在动作前取：它不随本次按键改变，而且失败也不该拦住按键本身。
            # 只取包名比对：同一台机器上桌面的 Activity 可能因主题/模式不同而变
            # （华为就有 .unihome.UniHomeLauncher 与别的入口），比组件名会误判。
            component = await store.home_component()
            home_package = component.split("/", 1)[0] if component else None
            await store.press_key(args.key)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = (
            verify_home(before, after, home_package)
            if args.key == "home"
            else verify_back(before, after, home_package)
        )
        return _action_outcome(target, f"已按下系统键「{args.key}」", verdict, after)

    async def input_text(ctx: ToolContext, args: TextArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        # 字符域要在**碰设备之前**判：一次 observe 要 1~2 秒，为了报一句"不支持中文"
        # 先去观察两次屏幕没有意义。但"设备能不能打中文"必须问设备（用户随时可能换输入法），
        # 所以先花一次 adb 往返拿这个能力，再判字符域。store 里还会再判一次，
        # 那是给"不经过工具层"的调用方留的门。
        try:
            unicode_ok = await store.unicode_text_supported()
        except MobileError as exc:
            return _failure(target, exc)
        problem = input_text_problem(args.text, unicode_ok=unicode_ok)
        if problem is not None:
            return _failure(target, MobileError(ActionStatus.FAILED, problem))
        try:
            before = await _observed()
            if before.unseen is not None:
                return _unseen_refusal(target, f"输入「{args.text}」", before)
            hit = assess_typing(before)
            if hit is not None:
                return _sensitive_refusal(target, f"输入「{args.text}」", hit, before)
            await store.input_text(args.text)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = _after_unseen(after, "输入") or verify_text(before, after, args.text)
        return _action_outcome(target, f"已输入「{args.text}」", verdict, after)

    async def clear_text(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            if before.unseen is not None:
                return _unseen_refusal(target, "清空输入框", before)
            # 与 input_text 同一道门：清空也是往别人的输入框里写，支付页与密码框上不做。
            hit = assess_typing(before)
            if hit is not None:
                return _sensitive_refusal(target, "清空输入框", hit, before)
            await store.clear_text()
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = _after_unseen(after, "清空") or verify_cleared(before, after)
        return _action_outcome(target, "已请求清空输入框", verdict, after)

    async def list_apps(ctx: ToolContext, args: ListAppsArgs) -> ToolOutcome:
        try:
            packages = await store.list_packages(args.query)
        except MobileError as exc:
            return _failure("mobile", exc)
        shown = packages[:_MAX_LISTED_PACKAGES]
        lines = [
            f"设备上已安装 {len(packages)} 个包"
            + (f"（按「{args.query}」过滤）" if args.query else "")
            + "。包名里没有中文应用名，按包名里的词判断该用哪个：",
            *shown,
        ]
        if len(packages) > len(shown):
            lines.append(
                f"（共 {len(packages)} 个，只列出前 {_MAX_LISTED_PACKAGES} 个；"
                "用 query 缩小范围，例如 browser / settings / wechat）"
            )
        if not packages:
            lines.append("（没有匹配的包名。换个词再试，或留空 query 看全部）")
        # 列表里的包名是纯字符串，但 `JsonValue` 是递归联合，`list[str]` 在严格模式下
        # 不能直接赋给它（列表不协变）；这里收窄成"任意 JSON 值"的字典。
        value: dict[str, Any] = {
            "query": args.query,
            "total": len(packages),
            "truncated": len(packages) > len(shown),
            "packages": shown,
        }
        return ToolOutcome(content="\n".join(lines) + note, value=value)

    async def launch_app(ctx: ToolContext, args: LaunchArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        problem = launch_problem(args.package, args.activity)
        if problem is not None:
            return _failure(target, MobileError(ActionStatus.FAILED, problem))
        try:
            before = await _observed()
            await store.launch_app(args.package, args.activity)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = verify_launch(before, after, args.package)
        # header 只说"发出请求"，不说"已打开"：打开与否由 verdict 回答。
        return _action_outcome(target, f"已请求启动 {args.package}", verdict, after)

    async def swipe(ctx: ToolContext, args: SwipeArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            if before.unseen is not None:
                return _unseen_refusal(target, "滑动", before)
            # 几何校验放在动作**之前**：坐标不对就不该碰设备（越界/太短/落在手势带里，
            # 这三件事都在服务端就能判定，让设备去执行一次错的滑动没有任何收益）。
            _check_swipe(before.device, args)
            delivery = await store.swipe(
                args.start_x, args.start_y, args.end_x, args.end_y, args.duration_ms
            )
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = (
            _after_unseen(after, "滑动", verification="insufficient_evidence")
            or verify_swipe(
                before,
                after,
                (args.start_x, args.start_y),
                (args.end_x, args.end_y),
                stable=delivery.stable,
            )
        )
        return _swipe_outcome(target, args, verdict, delivery, after)

    tools = [
        ToolDefinition(
            name="mobile_device_info",
            description=(
                "读取手机的基本信息：型号、Android 版本、分辨率、连接方式与在线状态。"
                "**在操作手机前先调它**，确认设备在线且就是目标那台。" + note
            ),
            args_model=NoArgs,
            handler=device_info,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=60.0,
            output_model=DeviceInfo,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_observe",
            description=(
                "读取手机当前的屏幕：前台是哪个 App、屏幕上有哪些可见文本与可点控件"
                "（含坐标）。这是「手机现在是什么样」的唯一入口。"
                "屏幕熄灭、变暗或停在锁屏时会直接说明——这时节点为空**不代表界面上没有东西**，"
                "需要用户点亮并解锁。" + note
            ),
            args_model=NoArgs,
            handler=observe,
            danger=DangerLevel.READ,
            timeout_s=90.0,
            output_model=MobileSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_screenshot",
            description=(
                "抓一张当前屏幕的截图并保存到本地，返回文件路径与尺寸。"
                "**截图内容不会返回给你**，只给引用；想理解界面请用 mobile_observe。" + note
            ),
            args_model=NoArgs,
            handler=screenshot,
            danger=DangerLevel.READ,
            timeout_s=90.0,
            output_model=ScreenshotRef,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_tap",
            description=(
                "点击屏幕上的目标。**优先用 mobile_observe 文本里的 [n] 编号传 node**，"
                "由 World 按节点 bounds 算中心点，不要自己读坐标换算——那样容易点偏。"
                "只有点空白处（没有编号）时才传 x/y 坐标。"
                "点击后会重新抓屏验证：命中可点控件且界面变化 → 成功；"
                "命中可点控件但没有变化 → 视为异常（不要重发，先观察）；"
                "点在空白处没有变化 → 正常（那里本来就没有可点的东西）。"
                "落点或当前屏幕命中敏感特征（支付/删除/发送/授权/密码等）时会被**拒绝**，"
                "手机不会被触碰——那一步要由人在手机上完成，不要重发。"
                "屏幕熄灭或停在锁屏时同样会被拒绝（看不见就不点），需要用户点亮并解锁。" + note
            ),
            args_model=TapArgs,
            handler=tap,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_press_key",
            description=(
                "按系统键：back（返回）/ home（回桌面），只支持这两个。"
                "home 会与系统解析出的桌面组件比对，能区分「到达桌面 / 本来就在桌面 / 无法确认」；"
                "back 靠界面变化判断，若本来就在桌面则无变化属于正常。" + note
            ),
            args_model=KeyArgs,
            handler=press_key,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_input_text",
            description=(
                "往**当前获得焦点**的输入框输入文本（先 mobile_tap 点一下输入框）。"
                "ASCII 字母、数字、空格与 `.,:@_-+=/` 一定能打；中文等非 ASCII 取决于设备端"
                "输入法——装了 ADB Keyboard 并设为默认时可用，不确定就直接试，"
                "失败会**明确报错**，不会静默丢弃或改写。"
                "被打回时**不要自己把中文换成英文或拼音**：那是改了用户要做的事，"
                "先停下来问用户。"
                "判定看屏幕上这段文字的出现次数是否**增加**：增加 → 成功；"
                "界面变了但找不到这段文字 → 多半是焦点不在输入框；"
                "节点被截断导致测不出 → 用 mobile_observe 人工确认。"
                "当前屏幕有交易入口（确认支付/立即购买等）或密码框时会被**拒绝**，"
                "手机不会被触碰——那一步要由人在手机上完成，不要重发。"
                "屏幕熄灭或停在锁屏时同样会被拒绝，需要用户点亮并解锁。" + note
            ),
            args_model=TextArgs,
            handler=input_text,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_clear_text",
            description=(
                "清空**当前获得焦点**的输入框里的全部文字（先 mobile_tap 点一下输入框）。"
                "需要设备端输入法支持（ADB Keyboard），不支持会明确报错。"
                "判定看输入框里的字数是否真的变少：清空 → 成功；只清掉一部分 → 光标不在末尾，"
                "先点输入框末尾再清；完全没变 → 没有焦点或命令没被接收，不要重发同样的动作。"
                "**空着的输入框可能把提示语（如「搜索…」）当文字读出来**——"
                "那说明已经清空，不是没清干净。"
                "当前屏幕有交易入口或密码框时会被**拒绝**，手机不会被触碰；"
                "屏幕熄灭或停在锁屏时同样会被拒绝，需要用户点亮并解锁。" + note
            ),
            args_model=NoArgs,
            handler=clear_text,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_list_apps",
            description=(
                "列出手机上已安装的 App **包名**（可按 query 过滤）。"
                "不知道该启动哪个包时先调它，别一个个猜——猜错一次就是白跑一步。"
                "包名里没有中文应用名：按包名里的词判断（浏览器 → browser/chrome，"
                "设置 → settings，微信 → wechat/tencent.mm）。拿到包名后用 mobile_launch_app 启动。"
                "这只是读设备上装了什么，不会启动任何东西。" + note
            ),
            args_model=ListAppsArgs,
            handler=list_apps,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=60.0,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_launch_app",
            description=(
                "按**包名**启动一个 App（不是应用名）。会等前台真的切过去再判定："
                "前台变成该包 → 成功；前台换成了别的 → unexpected_screen；"
                "前台没变 → 无法确认（冷启动可能还没完成，别急着重发）。"
                "包不存在或没有可启动入口会明确报错，不会因为 adb 退出码是 0 就说成功。" + note
            ),
            args_model=LaunchArgs,
            handler=launch_app,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_swipe",
            description=(
                "在屏幕上从起点滑到终点（像素），用于滚动列表、翻页。**先用 mobile_observe 拿分辨率与 bounds**。"
                "四个坐标都要落在屏幕内，距离至少 60px，起点不能落在系统手势区"
                "（顶部状态栏 / 底部导航 / 左右边缘），否则会被当成拉通知栏或返回，直接拒绝。"
                "滑动比较慢（约 5 秒）：会等惯性停下再抓屏，所以一次划到位，别小步快滑。"
                "判定不看「界面变没变」，而看**内容有没有整体位移、方向与手势是否一致**："
                "位移方向对 → 成功；测过但没动 → no_movement（可能已到列表边界，正常结果，不要重发）；"
                "可比较的节点太少、或界面一直没静止 → insufficient_evidence（测不出，不是失败，"
                "用 mobile_screenshot 存图人工看）。"
                "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。" + note
            ),
            args_model=SwipeArgs,
            handler=swipe,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=SwipeSnapshot,
            world="mobile",
        ),
    ]

    # 视觉定位器是**可选配件**：没配就不注册这个工具，而不是注册一个必然失败的工具。
    # 模型看不到 mobile_locate，就不会声称自己"能看图找按钮"——这正是 P5 要的如实。
    if vision is not None:
        tools.append(
            ToolDefinition(
                name="mobile_locate",
                description=(
                    "按文字描述找一个控件的坐标，**只定位、不点击**（要点击再调 mobile_tap）。"
                    "先用 mobile_observe：控件树里有能对上名字的节点时，这个工具会直接用控件树的坐标，"
                    "不会看图；只有控件树里找不到（自绘界面、游戏画面、纯图标）才真的去问视觉模型"
                    f"（{vision.model}）。"
                    "返回三种结论：落点控件的文字与目标一致（confirmed）、"
                    "控件树在这个位置没有可点节点所以核对不了（unverified，自绘界面常见）、"
                    "落点控件是别的东西（mismatch，**不要点**）。"
                    "控件树里只找到一句**更长的文字**恰好包含目标时（提示语、说明文字）"
                    "也算 unverified：坐标仍然给，但先看清楚它是不是目标再点。"
                    "找不到时会明确说找不到——不要自己编坐标。"
                    "描述要写屏幕上能看到的文字（如「蓝牙」「齿轮」），不要写「那个开关」。"
                    "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。" + note
                ),
                args_model=LocateArgs,
                handler=locate,
                danger=DangerLevel.READ,
                timeout_s=120.0,
                output_model=LocateResult,
                world="mobile",
            )
        )

    # 统一套一层归因记录：只采集工具名/入参/耗时/结论，不改任何判定逻辑。
    # 放在这里而不是散进 8 个 handler，是为了保证"新增工具不会漏记"。
    #
    # 写动作还要额外推动视觉代次：它们执行后屏幕内容可能已经变了，
    # 上一代的视觉枚举不能再用来解释编号（否则 observe 给的 [2] 与
    # 下一次 tap 的 [2] 可能不是同一个元素）。
    stale = [_bump_vision_generation(td, generation) for td in tools if td.name in _WRITE_TOOLS]
    by_name = {td.name: td for td in stale}
    return [instrument(by_name.get(td.name, td)) for td in tools]


__all__ = [
    "KeyArgs",
    "LaunchArgs",
    "ListAppsArgs",
    "LocateArgs",
    "MobileStore",
    "NoArgs",
    "SwipeArgs",
    "TapArgs",
    "TextArgs",
    "build_mobile_tools",
]
