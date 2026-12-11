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
from asyncio import sleep as _sleep
from asyncio import to_thread as _to_thread
from math import hypot
from time import monotonic
from typing import Annotated, Any, Literal, Protocol, cast

from pydantic import BaseModel, Field, model_validator

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolImage,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.resources import apps as mobile_apps
from universal_agent.extensions.worlds.mobile.resources.attachments import (
    MODEL_IMAGE_MAX_SIDE,
    AttachmentStore,
    png_size,
    trim_to_png,
)
from universal_agent.extensions.worlds.mobile.resources.model import (
    ACTIVITY_PATTERN,
    PACKAGE_PATTERN,
    TEXT_INPUT_MAX_CHARS,
    ActionSnapshot,
    ConnectedDevice,
    ContentMovement,
    DeviceInfo,
    DeviceState,
    ForegroundApp,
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
    uri_problem,
)
from universal_agent.extensions.worlds.mobile.resources.vision import (
    VisionLocator,
    find_by_resource_id,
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
from universal_agent.extensions.worlds.mobile.services.attribution import instrument
from universal_agent.extensions.worlds.mobile.services.sensitive import (
    SensitiveHit,
    assess_action,
    assess_typing,
)
from universal_agent.extensions.worlds.mobile.services.verify import (
    SwipeVerdict,
    Verdict,
    foreground_of,
    hit_test,
    is_wheel,
    normalize_wheel_value,
    same_node,
    shift_phrase,
    verify_back,
    verify_cleared,
    verify_home,
    verify_key,
    verify_launch,
    verify_open_uri,
    verify_set_text,
    verify_swipe,
    verify_tap,
    verify_text,
    wheel_value,
    wheel_value_number,
)
from universal_agent.security.policy.permission import DangerLevel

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

    async def list_devices(self) -> list[ConnectedDevice]: ...

    async def current_app(self) -> ForegroundApp | None: ...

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

    async def open_uri(self, uri: str) -> str | None: ...

    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int
    ) -> SwipeDelivery: ...

    async def home_component(self) -> str | None: ...


class NoArgs(BaseModel):
    """只读工具不需要参数。空模型而不是 `BaseModel` 本身：后者生成的 schema 不能用。"""


class TapArgs(BaseModel):
    """点击目标：四路定位，**语义优先、坐标兜底**。

    四条路按可靠性从高到低，工具按 `node → text → resource_id → (x,y)` 的顺序取第一条可用的：

    | 路 | 谁算坐标 | 抗界面变化 | 何时用 |
    |---|---|---|---|
    | `node` | World 从快照取 | 差（编号会整体后移） | 刚 observe 完，编号还新鲜 |
    | `text` | World 在树里找 | 好（文字比编号稳） | **最常用**：点「添加」「发送」 |
    | `resource_id` | World 在树里找 | 最好（改版也常沿用） | 文字为空或会变的图标按钮 |
    | `(x, y)` | 模型自己算 | 无 | 前三路都失败时兜底 |

    `text` 走 `find_in_tree`：完全相等 > 可点且可用 > 面积小，并且对"一段提示语里
    恰好提到了目标"的弱命中会降级说明。真机上查「浏览器」时，控件树里唯一含这三个字的
    是桌面提示「浏览器双指上滑即可展示服务卡片」，不加这层防护就会点到提示语上。

    **为什么不再要求模型自己算中心点**：读 bounds 再算 `(x1+x2)//2` 这件事，
    9B 模型实测会算错（负值、用错轴、把 x2 当宽度）。坐标由 World 取，模型不参与换算。
    """

    node: int | None = Field(
        default=None,
        ge=0,
        description="mobile_observe 里的 [n] 编号；给了就按节点 bounds 中心点点击",
    )
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description=(
            "目标控件上人眼看到的文字（如「添加」「发送」「搜索」）。"
            "比编号稳：编号来自最近一次 observe，界面变了就失效"
        ),
    )
    resource_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="控件的资源 id（mobile_observe 里的 id=……），可只给后半段如 send_btn",
    )
    x: int | None = Field(default=None, ge=0, le=20_000, description="屏幕像素 x")
    y: int | None = Field(default=None, ge=0, le=20_000, description="屏幕像素 y")

    @model_validator(mode="after")
    def _require_target(self) -> TapArgs:
        if self.node is not None or self.text is not None or self.resource_id is not None:
            return self
        if self.x is None or self.y is None:
            raise ValueError("必须给 node / text / resource_id 之一，或者同时给 x 和 y")
        return self


class KeyArgs(BaseModel):
    """系统按键。是枚举而不是 keycode：模型没有「输入任意键值」的通道。"""

    key: KeyName = Field(
        description=(
            "back=返回上一屏；home=回到桌面；"
            "**enter=提交**（搜索框输完字必须按它，否则界面停在联想词列表上，"
            "看起来像搜过了其实没有）；delete=退格；tab；space；"
            "volume_up / volume_down；power=电源键（熄屏后无法验证效果）"
        )
    )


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


class SetTextArgs(BaseModel):
    """把输入框的内容**替换**成指定文字（一步到位，不是追加）。

    为什么要这个工具：搜索框里常有上一页留下的字或提示语（「搜索…」），模型看到就
    先清空、再验证、发现没变、再清一次——真机上在搜索页反复转圈。问题不在它认错字，
    而在于"先清再输"这件事被推给了模型。这里把三步合成一个动作，模型只说"填什么"。

    `field` / `node` 都是**可选**的定位手段：已经点过输入框就不用传。传了会先点一下
    那个框再填——虚影正是"字在框里、焦点不在框里"造成的。
    """

    text: str = Field(
        min_length=1,
        max_length=TEXT_INPUT_MAX_CHARS,
        description=(
            "要填进输入框的**完整内容**（会先清空再填，不是追加）。"
            "字符域与 mobile_input_text 相同：ASCII 一定能打，中文需 ADB Keyboard"
        ),
    )
    field: str | None = Field(
        default=None,
        max_length=60,
        description=(
            "要填哪个输入框：传框上现在显示的字（包括那行像是上次留下/提示语的文字），"
            "World 会先点它一下再填。**已经点过输入框就留空**"
        ),
    )
    node: int | None = Field(
        default=None,
        ge=0,
        description="输入框在最近一次 mobile_observe 里的编号；比 field 更精确，界面没变时才可用",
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

    两种给法，**优先用 `name`**：

    - `name`：应用名，「百词斩」「淘宝」「美团」。模型知道的就是这个名字，
      World 在 `apps.py` 的映射表里换成包名。
    - `package`：包名。只在名字命不中、或调用方本来就握着包名时才用。

    为什么把 `name` 放在前面：原来只收包名，模型为了打开「百词斩」**连续猜了 15 次
    包名**，最后开错 app。这不是它蠢——它知道该打开什么，但工具只给了它一条它走不通的路。
    """

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=60,
        description="应用名，如「百词斩」「淘宝」「微信」；**优先用它**，不要猜包名",
    )
    package: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        pattern=PACKAGE_PATTERN,
        description="Android 包名，如 com.android.settings（不是应用名「设置」）",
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

    @model_validator(mode="after")
    def _require_target(self) -> LaunchArgs:
        if self.name is None and self.package is None:
            raise ValueError("必须给 name（应用名，如「百词斩」）或 package（包名）")
        return self


class ObserveArgs(BaseModel):
    """观察这一屏。

    文字（控件树）和画面（截图）是两条互补的证据，`attach_image` 决定这次带不带画面：
    树说得出"哪个节点可点、编号是多少、文字是什么"，图说得出"这一屏到底长什么样"——
    弹窗压着什么、这是结果页还是输入联想的下拉、图标挨着图标是什么关系。
    区别很实在：`visual_trigger` 那套自动汇流会把界面压成"12 个带标签的点"，
    而模型真正需要的往往是"这个弹窗的按钮在哪、哪个是取消"——那种问题只有像素能回答。

    默认（不传）跟随配置 `UA_LLM_IMAGES`：配置打开时每次观察都带图。不让模型自己决定，
    是因为真机实测过——开关交给模型之后，一个会话 31 次工具调用它一次都没开，
    而同一个模型在没有图的时候会**编**出屏幕上的时间和电量。
    传 `false` 可以在只要文字时省掉这张图，传 `true` 可以在配置关闭时强制带上。
    """

    attach_image: bool | None = Field(
        default=None,
        description=(
            "是否把当前屏幕截图**直接给你看**（压缩后的 JPEG）。不传时跟随配置，"
            "配置打开就带图；false 只要控件树；true 强制带图"
        ),
    )


class ScreenshotArgs(BaseModel):
    """截图。`attach=True` 时图会跟着这次结果一起给模型看。"""

    attach: bool = Field(
        default=False,
        description=(
            f"true 把截图**直接给模型看**（长边压到 {MODEL_IMAGE_MAX_SIDE} 的 JPEG）。"
            "false 时只落盘存档、告诉模型文件在哪，内容不发送"
        ),
    )


class WaitArgs(BaseModel):
    """等待界面就绪。**这是省预算的工具，不是兜底工具。**

    两种用法，`text` 优先：

    - `text`：等到这段文字出现在屏幕上再返回。比"睡 N 秒"准，也比"再 observe 一次
      看有没有"省——它一次调用内部轮询，不占模型的决策步数。
    - `seconds`：纯定时等。冷启动动画、提交后的网络请求用它。

    为什么这个工具必须有：没有它时，模型面对"点完还没变化"只有两个选择——立刻再点一次
    （如果界面正在切换，这一下就点到了旧位置），或者再 observe 一次（多花 2 秒和一步预算）。
    真机的 24 步预算里有相当一部分消耗在这种重试上。
    """

    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="等到这段文字出现在屏幕上再返回，如「搜索结果」「发送」",
    )
    seconds: float = Field(
        default=0.0,
        ge=0.0,
        le=30.0,
        description="纯定时等待的秒数（0-30）。给了 text 时忽略",
    )
    timeout_s: float = Field(
        default=10.0,
        ge=0.5,
        le=60.0,
        description="等 text 出现的最长秒数；到点还没出现会如实说没等到",
    )


class _BatchStepBase(BaseModel):
    """批次里的一步。`intent` 会原样出现在审批卡和结果里，便于一次看清整批。"""

    intent: str = Field(
        default="",
        max_length=120,
        description="这一步为什么做，简短一句；会展示在审批卡片上",
    )


class BatchTapStep(TapArgs, _BatchStepBase):
    action: Literal["tap"] = "tap"


class BatchTypeStep(TextArgs, _BatchStepBase):
    action: Literal["type"] = "type"


class BatchKeyStep(KeyArgs, _BatchStepBase):
    action: Literal["key"] = "key"


class BatchWaitStep(WaitArgs, _BatchStepBase):
    action: Literal["wait"] = "wait"


BatchStep = Annotated[
    BatchTapStep | BatchTypeStep | BatchKeyStep | BatchWaitStep,
    Field(discriminator="action"),
]


class BatchArgs(BaseModel):
    """v1 批量：最多 5 步，只允许 tap/type/key/wait。

    上限写死在 schema 里，不靠 handler 自觉；一次批准覆盖整批，但批内每一步仍走
    原来的敏感判定与验证，首个未确认的步骤就停下。
    """

    steps: list[BatchStep] = Field(
        min_length=1,
        max_length=5,
        description="按顺序执行的步骤，最多 5 步；遇到未确认即停，后续步骤不执行",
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


class WheelArgs(BaseModel):
    """把一个滚轮拨到目标值。模型只说「哪个滚轮、拨成什么」，怎么滑由代码现场标定。

    为什么不让模型自己滑：滚轮的"一格多少像素、一次甩几格"随 App、密度、字号而变
    （同一个 390px 的手势，在闹钟分钟轮上慢拖是 1 格、快甩是 30 格），写死的标定
    换个软件就全错。这个工具把"读当前值 → 探一步 → 学会这一轮的刻度 → 修正 →
    直到值等于目标"做成代码内的闭环，终判是**值相等**，与刻度无关。
    """

    value: str = Field(
        min_length=1,
        max_length=40,
        description=(
            "拨到这个值，按滚轮上显示的写（如「09时」「35分」「上午」）。"
            "写法会自动归一化（9时 = 09时）；单位别写错（12时 ≠ 12分）"
        ),
    )
    node: int | None = Field(
        default=None,
        ge=0,
        description="mobile_observe 里的 [n] 编号；编号指向滚轮本身",
    )
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="滚轮上**当前显示**的文字（如「03时」）；按它在树里找滚轮",
    )
    resource_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="滚轮的资源 id（如 com.android.deskclock:id/hour），最稳的定位方式",
    )

    @model_validator(mode="after")
    def _require_locator(self) -> WheelArgs:
        given = [name for name in ("node", "text", "resource_id") if getattr(self, name) is not None]
        if len(given) != 1:
            raise ValueError("必须且只能给一种定位：node / text / resource_id 之一")
        return self


class ScrollToArgs(BaseModel):
    """滚动直到找到目标。模型只说「找什么」，滑几屏、滑多远由代码现场执行。

    为什么不让模型自己"滑一下看看"：屏幕外有什么、一屏是多少像素，模型都不知道——
    那个循环（observe → 没看到 → 猜坐标滑 → 再 observe）每一步都要过一次 LLM 和
    一次 dump，还经常滑反方向。这个工具把整个循环放进代码：dump 找 → 没找到滑一屏
    → 再 dump，最多 `max_screens` 屏。模型只见结果："找到了，节点 [n]"，
    或"8 屏扫完没有，每一屏看到的是……"。

    `direction="auto"` 是默认：先往下找，滑到底（连续两屏内容没动）自动折返向上——
    "目标在上方还是下方"模型本来就不该猜。
    """

    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="要找的文字（如「张三」「蓝牙」），按屏幕上人眼看到的样子写",
    )
    resource_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="目标控件的资源 id（可只给后半段），文字为空的图标行用这个",
    )
    direction: Literal["down", "up", "auto"] = Field(
        default="auto",
        description=(
            "往下找=down（先试），往上找=up，auto=先 down 到底自动折返 up。"
            "明知道目标在上面就传 up，省一次到底探测"
        ),
    )
    max_screens: int = Field(
        default=8,
        ge=1,
        le=12,
        description="最多滑几屏，默认 8。长列表想多翻一点可以加大，但每屏约 7 秒",
    )

    @model_validator(mode="after")
    def _require_target(self) -> ScrollToArgs:
        if self.text is None and self.resource_id is None:
            raise ValueError("必须给 text 或 resource_id 之一：滚动要有要找的东西")
        return self


class SwipePageArgs(BaseModel):
    """按「页」滑动，坐标由代码算。

    翻页、刷内容这类"滑本身就是目的"的场景不需要模型碰像素：一页 = 可用高度
    （扣掉系统手势带）的约六成，起点终点都落在安全区里，时长给死。模型只说
    方向和页数——这是 `mobile_swipe` 的语法糖，四坐标原语仍然保留给
    "从这一行往上划"这类精细手势。

    方向按**手指移动方向**命名（与 mobile_swipe 的坐标语义一致）：
    `up` = 手指上滑 = 看下面的内容 = 下一页。
    """

    direction: Literal["up", "down", "left", "right"] = Field(
        description="手指移动方向：up=上滑看下一页，down=下滑回上一页，left/right=横翻"
    )
    pages: int = Field(
        default=1,
        ge=1,
        le=3,
        description="翻几页，默认 1，一次最多 3（每页约 5 秒，要等惯性停下）",
    )


class MobileOpenArgs(BaseModel):
    """deep link 直达。模型只说「门牌号」，跳转和校验由代码做。"""

    uri: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "要打开的 deep link，如 taobao://item?id=1。"
            "scheme 必须是目标 app 注册过的；写错了会明确报错，"
            "那时改用 mobile_launch_app 先开应用再找入口"
        ),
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

# —— 滚轮拨动（mobile_set_wheel）——
#
# 拨动是**慢拖**不是甩：甩的位移由惯性决定（今天真机实测，120ms/460px 甩了 30 多格），
# 谁也预测不了。所以时长给死，距离由闭环按实测的"每单位像素数"现算。
_WHEEL_DRAG_MS = 650
# 每次拨动 = 一次滑动（真机 3~10s：要等滚轮停稳）+ 一次观察（约 2.3s）。
# 10 次封顶，给 240s 的工具超时留了余量；到顶就如实报"没拨到"，绝不假装成功。
_WHEEL_MAX_SWIPES = 10
# 单次拖动距离的上下限。下限要高过 touch slop，否则等于一次长按；上限防"一滑跨半屏"。
_WHEEL_MIN_DRAG_PX = 80
_WHEEL_MAX_DRAG_PX = 700

# —— 滚动搜索（mobile_scroll_to）——
#
# 一屏 = 可用高度（扣掉系统手势带）的六成：滑太短会漏内容、太长容易跳过目标；
# 300ms 与 SwipeArgs 的默认一致，是"能预测的慢滚"而不是 fling。
_SCROLL_PAGE_RATIO = 0.6
_SCROLL_DRAG_MS = 300
# 连续两次滑动内容都没动 = 到了列表边界（第一次可能是手势没被识别，第二次起手
# 位置已变，仍然没动就只能是没有更多内容）。
_SCROLL_STALE_LIMIT = 2
# 每屏摘要收集多少个有文字的节点：8 屏 × 6 条 ≈ 50 行，足够模型认出目标在哪一屏。
_SUMMARY_NODES_PER_SCREEN = 6


def _px_per_dp(density: int | None) -> float:
    if density is None or density <= 0:
        return _UNKNOWN_DENSITY_ASSUMPTION
    return density / 160.0


def _pick_scroll_container(nodes: list[UiNode]) -> tuple[int, int, int, int] | None:
    """竖/横滚动手势该走哪条车道：从树里挑承载滚动的容器，返回它的 bounds。

    为什么不能想当然用屏幕几何：横屏平板的系统设置是**双 pane**——左侧列表、
    右侧详情，屏幕中线 x 往往正落在详情 pane 上。在那儿滑，折叠头部只动百来
    像素，真正的列表从头到尾没被碰过（真机 2026-12-08：应用管理页 4 屏全部
    误判"到底了"）。

    选择规则：可滚动容器里**罩住节点最多的**赢——列表 pane 天然塞着几十个
    条目，详情 pane 只有零星几行；并列时取面积大的。平铺 dump 没有父子关系，
    但 bounds 包含关系等价于"谁的条目多"。树里没有可滚动容器（自绘界面）
    返回 None，调用方退回全屏几何。
    """
    best: tuple[int, int, int, int] | None = None
    best_score: tuple[int, int] = (0, 0)
    for node in nodes:
        bounds = node.bounds
        if not node.scrollable or bounds is None:
            continue
        x1, y1, x2, y2 = bounds
        if x2 <= x1 or y2 <= y1:
            continue
        inside = sum(
            1
            for other in nodes
            if other is not node
            and other.bounds is not None
            and x1 <= other.bounds[0]
            and other.bounds[2] <= x2
            and y1 <= other.bounds[1]
            and other.bounds[3] <= y2
        )
        score = (inside, (x2 - x1) * (y2 - y1))
        if score > best_score:
            best_score = score
            best = bounds
    return best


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


def _field_center(
    snapshot: MobileSnapshot, args: SetTextArgs
) -> tuple[int, int, str] | None:
    """`mobile_set_text` 要点哪个输入框：给 (x, y, 描述)；不该点时返回 None。

    三条路按可靠性排：编号（界面没变时最准）→ 框上的文字（虚影也能当路标）→
    当前屏第一个可用的输入框。返回 None 表示"不点了，直接在现有焦点上填"——
    没有输入框可找时不该硬点屏幕，那会点到别的地方。
    """
    node: UiNode | None = None
    if args.node is not None:
        if args.node >= len(snapshot.nodes):
            raise MobileError(
                ActionStatus.FAILED,
                f"节点 [{args.node}] 不存在：本次快照只有 {len(snapshot.nodes)} 个可交互节点。"
                "编号来自最近一次 mobile_observe，界面变了要重新观察",
            )
        node = snapshot.nodes[args.node]
    elif args.field is not None:
        node = find_in_tree(snapshot.nodes, args.field)
        if node is None:
            raise MobileError(
                ActionStatus.FAILED,
                f"控件树里没有能对上「{args.field}」的节点，找不到要填的那个框。"
                "先 mobile_observe 看这一屏的原文，或直接 tap 那个框再用 mobile_set_text（不传 field）",
            )
    else:
        fields = [
            item
            for item in snapshot.nodes
            if item.class_name.endswith("EditText") and item.enabled
        ]
        node = next((item for item in fields if item.focused), None) or (
            fields[0] if fields else None
        )
        if node is None:
            # 没有输入框可点：交回给"当前焦点"，让验证层如实报"没填进去"。
            return None

    if node.bounds is None:
        raise MobileError(
            ActionStatus.FAILED,
            f"「{node.label()}」没有 bounds，无法算出点击位置；请先 mobile_observe 再指定 node",
        )
    x1, y1, x2, y2 = node.bounds
    return (x1 + x2) // 2, (y1 + y2) // 2, f"「{node.label()}」"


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
    top = round(_EDGE_TOP_DP * per_dp)
    bottom = round(_EDGE_BOTTOM_DP * per_dp)
    side = round(_EDGE_SIDE_DP * per_dp)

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
    # 输入框单独标出来：模型最容易犯的错不是"找不到框"，而是把框里那行
    # 提示语/上次残留当成**要处理的文字**，于是反复清空（真机搜索页死循环）。
    # 标出"这是输入框"＋「要改内容用 mobile_set_text」，它就不用去判断那行字是什么。
    if node.class_name.endswith("EditText"):
        marks.append("输入框（改内容用 mobile_set_text）")
    # 状态排在交互属性之前：模型最先要回答的是"这一项现在是什么状态"，
    # 而不是"它能不能点"。时间盘上「10时」可点且选中，两个都要说，
    # 但只有"选中"能解释"点它为什么没反应"。
    if node.checked:
        marks.append("已勾选")
    if node.selected:
        marks.append("选中")
    if node.focused:
        marks.append("有焦点")
    if not node.enabled:
        marks.append("已禁用")
    if is_wheel(node):
        # 滚轮只显示**当前值**：想要「上午」时，树上只有「下午」。标成"可点 可滚动"时，
        # 模型会去找「上午」这个节点，找不到就盲点，一下把整个设置页点没了
        # （真机上连着循环了三轮）。直接说清：改值走专用工具，点击没用。
        marks.append("滚轮：树里只有当前值，点击无效；改值用 mobile_set_wheel（拨到目标值）")
    else:
        if node.clickable:
            marks.append("可点")
        if node.scrollable:
            marks.append("可滚动")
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
    # 只在真的有输入框时说这一句：搜索框里的「虚影」是模型反复清空的源头，
    # 而它没法从节点上分辨那行字是内容还是提示语——干脆告诉它不必分辨。
    if any(node.class_name.endswith("EditText") for node in snapshot.nodes):
        header.append(
            "输入框里的字可能是提示语或上一页留下的虚影：要改内容用 mobile_set_text"
            "（会先点框、清空、再填），**不要反复 mobile_clear_text**"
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
    for node in snapshot.nodes:
        if shown >= _MAX_NODES_IN_TEXT:
            break
        line = _describe_node(node)
        # 来源必须写在节点自己身上（`source`），不能按"编号是否超过树节点数"推。
        # 推出来的那个数在视觉缓存命中的时候会算错（缓存里的候选数与当前树节点数
        # 不是同一次观测的结果），结果是真树节点被标成"视觉"。
        if node.source == "vision":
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


def _screen_summary(nodes: list[UiNode], limit: int = _SUMMARY_NODES_PER_SCREEN) -> str:
    """一屏的**一行摘要**：前 `limit` 个有文字的节点，顿号相连。

    给 scroll_to 的闭环用：每滑一屏记一行，找不到目标时把整份"扫描清单"还给模型。
    这些行替代的是"滑一下、observe、滑一下"的 8 轮循环——模型从 8 行里认出目标
    在哪一屏，第二次调用就能精确定位，而不是每屏都看一遍完整快照。
    """
    labels = [node.label() for node in nodes if node.text or node.desc]
    if not labels:
        return "（这一屏没有文字节点）"
    shown = labels[:limit]
    line = " · ".join(shown)
    if len(labels) > len(shown):
        line += f" 等 {len(labels)} 项"
    return line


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
        "也可能是界面正在切换、这次没读到。最直接的办法是 mobile_observe(attach_image=true) "
        "让截图直接给你看，或隔一两秒再观察一次）"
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
                # 必须标来源：这个节点被并进了同一个 `nodes` 列表，编号与树节点连续，
                # 但它的 bounds 只是一个点、clickable 是假设值。验证层靠这个字段
                # 把它排除出"界面指纹"和"命中可点控件"这两条证据链。
                source="vision",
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
    target: str,
    header: str,
    verdict: Verdict,
    after: MobileSnapshot,
    *,
    images: list[ToolImage] | None = None,
    extra: str = "",
) -> ToolOutcome:
    """把判定结论变成 ToolOutcome。

    content 的结构是固定的三段：**做了什么 → 凭什么这么判 → 现在是什么样**。
    缺第二段，模型就只会看到"成功/失败"，然后开始猜；缺第三段，它还得再观察一次。

    `images` / `extra` 是判定没能确认时附上的"动作后的屏幕"（见 `_view_on_failure`）：
    这时第三段只有一行前台信息，模型要靠那张图才知道下一步该怎么办。
    """
    lines = [header.rstrip("。") + "。", verdict.detail, "", _describe_frame(after)]
    if not verdict.ok:
        lines.append(
            "（这次调用没有得到可验证的结果，先看附图再决定下一步，不要直接重发同样的动作）"
            if images
            else "（这次调用没有得到可验证的结果，先看当前屏幕再决定下一步，不要直接重发同样的动作）"
        )
    if extra:
        lines.append(extra)
    attached = images or []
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
        images=attached,
    )


def _swipe_outcome(
    target: str,
    args: SwipeArgs,
    verdict: SwipeVerdict,
    delivery: SwipeDelivery,
    after: MobileSnapshot,
    *,
    images: list[ToolImage] | None = None,
    extra: str = "",
) -> ToolOutcome:
    """滑动的输出：**三轴分行写**，而不是揉成一句"成功/失败"。

    | 行 | 轴 | 回答 |
    |---|---|---|
    | ① | Action Delivery | 命令送达到了吗 |
    | ② | Content Movement | 测到内容位移了吗、多少、方向 |
    | ③ | Task Achievement | 这次滑动达到目的了吗 |

    三行缺一不可：只有 ③ 时，模型分不清"没动"与"测不出"；只有 ② 时，
    它会把"内容动了"当成"滚到位了"。

    `images` / `extra` 是判定没能确认时附上的"动作后的屏幕"（见 `_view_on_failure`）。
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
    elif verdict.evidence == "value_changed":
        # 滚轮改了值：位置确实没动，但"等于没动"这四个字会直接和 ③ 的结论打架。
        move_line = (
            f"② 位移：内容没有位移（{movement.px}px，阈值 {movement.threshold_px}px），"
            f"变的是控件的值，见 ③；{movement.matched} 个可匹配节点参与测量"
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
        lines.append(
            "（这次调用没有得到可验证的结果，先看附图再决定下一步，不要直接重发同样的动作）"
            if images
            else "（这次调用没有得到可验证的结果，先看当前屏幕再决定下一步，不要直接重发同样的动作）"
        )
    if extra:
        lines.append(extra)

    attached = images or []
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
        images=attached,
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
        "mobile_batch",
        "mobile_swipe",
        "mobile_press_key",
        "mobile_input_text",
        "mobile_set_text",
        "mobile_clear_text",
        "mobile_launch_app",
        "mobile_set_wheel",
        "mobile_scroll_to",
        "mobile_swipe_page",
        "mobile_open",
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
    view_by_default: bool = False,
) -> list[ToolDefinition]:
    """造出 Mobile World 的 M0 capability。

    `simulated` 只影响描述文案：模型必须知道"这是假设备"，
    否则它会跟用户说"你的手机现在在设置页"，而真机可能根本没连。

    `view_by_default` 是"主模型能不能直接看图"的总开关（配置 `UA_LLM_IMAGES`）。
    打开之后：每次 `mobile_observe` 默认带一张压缩截图；写动作的判定没能确认时，
    结果里附一张动作后的截图。关闭时回到"模型自己传 attach_image 才带图"——
    文字模型收不了图，所以默认必须是关的。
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

    async def _attach_view(
        target: str,
        label: str,
        screen: tuple[int | None, int | None],
        *,
        hint: str = "要点某个位置请用下面的节点编号/文字，或 mobile_tap(text=...)",
    ) -> tuple[ToolImage | None, str]:
        """抓一张图、压一份给模型看的版本。返回 (附图, 附在文字末尾的一句话)。

        三条纪律：

        1. **没给图必须说明为什么**。模型看不见画面却以为自己看过时，会描述一个它
           根本没见过的界面——这种"自信的空想"比报错难查得多。实测过：不给图的时候，
           模型会直接编出状态栏上的时间和电量，而且编得毫不犹豫。
        2. **必须说清缩放比**。图是长边 `MODEL_IMAGE_MAX_SIDE` 的缩略图，屏幕是原始尺寸；
           不说这句，模型会把图上的像素当屏幕坐标直接 tap，全落在错误的位置。
        3. **只压不发原图**。1080p 的 PNG base64 之后 3~4MB，一次 observe 就能把
           本地 9B 的首 token 拖到几十秒。
        """
        if attachments is None:
            return None, "\n（**没有附图**：这个会话没有配置附件目录，截图无处落盘）"
        try:
            image = trim_to_png(await store.capture_png())
            # 解码 + 缩放 + 编码是纯 CPU 活，一张 2560x1600 要上百毫秒；
            # 默认每次观察都带图之后，它不该卡住事件循环。
            view = await _to_thread(attachments.save_model_jpeg, image)
        except MobileError as exc:
            return None, f"\n（**附图失败**：{exc.message}。这次结果里没有画面）"
        except OSError as exc:
            return None, f"\n（**附图失败**：截图写不进附件目录（{exc.strerror or exc}）。这次结果里没有画面）"
        screen_w, screen_h = screen
        scale = ""
        if screen_w and screen_h and view.width and view.height:
            scale = (
                f"；图是 {view.width}x{view.height}，屏幕是 {screen_w}x{screen_h}，"
                "已等比缩小——**不要把图上的像素当屏幕坐标**"
            )
        return (
            ToolImage(
                path=str(attachments.absolute(view)),
                media_type="image/jpeg",
                caption=label,
            ),
            f"\n（**附图**：{label}{scale}；截图比控件树晚抓一瞬间，界面正在动时两者可能对不上。"
            f"{hint}，不要直接照图算坐标）",
        )

    async def _view_on_failure(
        target: str, verdict: Verdict, after: MobileSnapshot
    ) -> tuple[list[ToolImage], str]:
        """判定没能确认时，把"动作后的屏幕"给模型看一眼。

        判定成功时不附图：文字已经说清了发生了什么，再带一张图只是多花时间和 token。
        判定不成功时恰恰相反——"界面没有任何变化""无法测量"这类结论，模型只有亲眼
        看到这一屏才知道下一步该怎么办：是到了边界、点歪了，还是弹了个控件树读不出的东西。

        看不见界面时不附（熄屏、锁屏的截图里同样没有应用界面），由调用方照常说明原因。
        """
        if not view_by_default or verdict.ok or after.unseen is not None:
            return [], ""
        image, extra = await _attach_view(
            target,
            "动作后的屏幕",
            (after.device.width, after.device.height),
            hint="要点某个东西请用 mobile_tap(text=...)，或先 mobile_observe 拿节点编号",
        )
        return ([image] if image is not None else []), extra

    async def device_info(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            info = await store.device_info()
        except MobileError as exc:
            return _failure("mobile", exc)
        return ToolOutcome(
            content=_describe_device(info) + note,
            value=info.model_dump(mode="json"),
        )

    async def list_devices(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            devices = await store.list_devices()
        except MobileError as exc:
            return _failure("mobile", exc)
        if not devices:
            return ToolOutcome(
                content=(
                    "`adb devices` 里一台设备都没有。检查：① 平板/手机的 USB 调试是否开启；"
                    "② 无线调试的 IP:端口 是否变了；③ `adb connect <ip>:5555` 是否已执行"
                )
            )
        lines = []
        for d in devices:
            state = "在线" if d.state == DeviceState.DEVICE.value else d.state
            mark = " ← **当前操作这台**" if d.selected else ""
            lines.append(f"- {d.serial}（{d.connection.value}，{state}）{mark}")
        return ToolOutcome(
            content=(
                f"adb 里共有 {len(devices)} 台设备：\n" + "\n".join(lines) + note
            ),
            value=[d.model_dump(mode="json") for d in devices],
        )

    async def current_app(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        try:
            fg = await store.current_app()
        except MobileError as exc:
            return _failure("mobile", exc)
        if fg is None:
            return ToolOutcome(
                content=(
                    "查不到前台窗口：屏幕可能正熄灭或停在锁屏（这时 `dumpsys window` "
                    "不会给出 mCurrentFocus）。先确认屏幕状态，要看完整信息用 mobile_observe"
                )
            )
        return ToolOutcome(
            content=(
                f"前台是 `{fg.package}/{fg.activity}`。"
                "这只是个快速探针，不包含屏幕内容——要看节点和截图用 mobile_observe"
                + note
            ),
            value=fg.model_dump(mode="json"),
        )

    async def observe(ctx: ToolContext, args: ObserveArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        try:
            snapshot = await _observed()
        except MobileError as exc:
            return _failure(target, exc)
        # 三态：显式给了的以显式为准；没给就跟随配置。
        attach = view_by_default if args.attach_image is None else args.attach_image
        images: list[ToolImage] = []
        extra = ""
        if attach and snapshot.unseen is None:
            image, extra = await _attach_view(
                target,
                "当前屏幕",
                (snapshot.device.width, snapshot.device.height),
            )
            if image is not None:
                images.append(image)
        elif attach:
            # 熄屏、锁屏时不附图：那时的截图和空树一样，说明的是屏幕，不是应用界面。
            extra = "\n（**没有附图**：屏幕熄灭或停在锁屏，截图里同样看不到应用界面）"
        return ToolOutcome(
            content=_describe_snapshot(snapshot) + extra + note,
            value=snapshot.model_dump(mode="json"),
            images=images,
        )

    async def screenshot(ctx: ToolContext, args: ScreenshotArgs) -> ToolOutcome:
        target = f"mobile:{store.serial}"
        if not args.attach:
            try:
                ref = await store.screenshot()
            except MobileError as exc:
                return _failure(target, exc)
            return ToolOutcome(
                # 明确告诉模型"图没给你"：不写这句，模型会以为自己已经看过画面，
                # 进而描述一个它根本没看到的界面。
                content=(
                    f"截图已保存：{ref.path}（{ref.width}x{ref.height}，{ref.human_size}，"
                    f"sha256={ref.sha256[:16]}…）。\n"
                    "图片内容**没有**发送给模型。要看画面请加 attach=True 再调一次；"
                    "要读界面文本请用 mobile_observe。"
                ),
                value=ref.model_dump(mode="json"),
            )
        if attachments is None:
            return _failure(
                target,
                MobileError(
                    ActionStatus.FAILED,
                    "无法附图：这个会话没有配置附件目录，压缩后的图无处落盘",
                ),
            )
        try:
            image = trim_to_png(await store.capture_png())
            ref = attachments.save_png(image)  # 存档用原图：人要能看清每个像素
            view = attachments.save_model_jpeg(image)
        except MobileError as exc:
            return _failure(target, exc)
        return ToolOutcome(
            content=(
                f"截图已附图（存档 {ref.path}，{ref.width}x{ref.height}，{ref.human_size}；"
                f"发给模型的是长边 {MODEL_IMAGE_MAX_SIDE} 的 JPEG，{view.bytes // 1024}KB）。"
                "看图得到的坐标是**图上**的像素，不能直接拿来 tap；"
                "要点某个东西请用 mobile_observe 的节点编号/文字。"
            ),
            value=ref.model_dump(mode="json"),
            images=[
                ToolImage(
                    path=str(attachments.absolute(view)),
                    media_type="image/jpeg",
                    caption="当前屏幕截图",
                )
            ],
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
            elif args.text is not None or args.resource_id is not None:
                # 语义定位：模型说"点什么"，World 负责"它在哪"。这是 tap 的主路——
                # 编号会随界面后移，坐标要模型自己算（9B 实测会算错），文字和 id 都不会。
                found = (
                    find_in_tree(before.nodes, args.text)
                    if args.text is not None
                    else find_by_resource_id(before.nodes, args.resource_id or "")
                )
                if found is None:
                    wanted = args.text or args.resource_id
                    raise MobileError(
                        ActionStatus.FAILED,
                        f"控件树里没有能对上「{wanted}」的节点。"
                        "它可能不在当前屏幕上（界面变了就重新 mobile_observe），"
                        "也可能文字不是这样写的（看 observe 里的原文再改）——"
                        "**不要**改成坐标盲点，那会点到不知道什么地方",
                    )
                if found.bounds is None:
                    raise MobileError(
                        ActionStatus.FAILED,
                        f"「{found.label()}」没有 bounds，无法算出点击位置",
                    )
                x1, y1, x2, y2 = found.bounds
                node = found
                x, y = (x1 + x2) // 2, (y1 + y2) // 2
                if args.text is not None and weak_label_match(
                    args.text, visible_label(node, before.nodes)
                ):
                    # 弱命中：目标只是某段更长文字的一部分。坐标照给，但必须降级说明，
                    # 否则模型会以为"找到了"而实际点在一句提示语上。
                    what = (
                        f"「{node.label()}」({x}, {y})——**弱命中**：「{args.text}」只是这段"
                        "文字里的一段，落点可能是提示语/说明文字而不是目标控件本身"
                    )
                else:
                    what = f"「{node.label()}」({x}, {y})"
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
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target, f"已点击 {what}", verdict, after, images=images, extra=extra
        )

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
        # 三种键的"期望"完全不同：home 有可命名的目标状态，back 期望"离开当前界面"，
        # 其余键（enter/delete/…）只期望"有可见变化"。混成一套判据会把它们全判错。
        if args.key == "home":
            verdict: Verdict = verify_home(before, after, home_package)
        elif args.key == "back":
            verdict = verify_back(before, after, home_package)
        else:
            # verify_key 内部已经处理了"动作之后看不见"这一支，不必再套 _after_unseen：
            # 那个返回的是 SwipeVerdict（带位移测量），对按键来说 movement 没有意义。
            verdict = verify_key(before, after, args.key)
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target, f"已按下系统键「{args.key}」", verdict, after, images=images, extra=extra
        )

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
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target, f"已输入「{args.text}」", verdict, after, images=images, extra=extra
        )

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
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target, "已请求清空输入框", verdict, after, images=images, extra=extra
        )

    async def set_text(ctx: ToolContext, args: SetTextArgs) -> ToolOutcome:
        """把输入框的内容替换成 `text`：点框拿焦点 → 清空 → 输入 → 判"框里是不是它"。

        与 `input_text` 的分工：`input_text` 是**追加**（光标处插入），它解决不了
        "框里已经有字"的问题；`set_text` 是**替换**，专门对付搜索框里的残留与提示语。

        三步之间不插验证：模型要的是"框里最终是我要的字"，中间那步清空成没成功
        不重要。**这正是不让它反复清空的关键**——清空的成败由这里吸收，不再交给模型判断。
        """
        target = f"mobile:{store.serial}"
        # 字符域与 input_text 同一道门，且在碰设备之前判：设备不支持中文时
        # 连点那一指都不该点——点了会清掉用户框里的字，却填不进新内容。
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
                return _unseen_refusal(target, f"在输入框里填「{args.text}」", before)
            hit = assess_typing(before)
            if hit is not None:
                return _sensitive_refusal(target, f"在输入框里填「{args.text}」", hit, before)
            where = "输入框"
            center = _field_center(before, args)
            if center is not None:
                x, y, label = center
                _check_bounds(before.device, x, y)
                await store.tap(x, y)
                where = f"输入框{label}"
            await store.clear_text()
            await store.input_text(args.text)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = _after_unseen(after, "输入") or verify_set_text(before, after, args.text)
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target,
            f"已在{where}里填入「{args.text}」（先清空再填）",
            verdict,
            after,
            images=images,
            extra=extra,
        )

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
        package = args.package
        resolution = ""
        if package is None:
            assert args.name is not None
            package = mobile_apps.resolve(args.name)
            if package is None:
                # 命不中不是错误，是"这张表覆盖不到"。必须给出**可执行的替代路径**，
                # 否则模型唯一能做的就是猜包名——那正是它上次做的事。
                names = mobile_apps.known_names()
                return _failure(
                    target,
                    MobileError(
                        ActionStatus.FAILED,
                        f"内置表里没有应用名「{args.name}」。三条路，**不要猜包名**："
                        f'1) mobile_find_app(name="{args.name}") 回桌面按图标文字找，'
                        "这条对任何 app 都成立；"
                        "2) mobile_search_apps 按包名里的词缩小范围；"
                        "3) 若你已经从 observe 的前台字段读到包名，直接传 package。"
                        f"内置表覆盖 {len(names)} 个常见应用，例如：{'、'.join(names[:8])}",
                    ),
                )
            resolution = f"（「{args.name}」→ {package}）"
        problem = launch_problem(package, args.activity)
        if problem is not None:
            return _failure(target, MobileError(ActionStatus.FAILED, problem))
        try:
            before = await _observed()
            await store.launch_app(package, args.activity)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = verify_launch(before, after, package)
        # header 只说"发出请求"，不说"已打开"：打开与否由 verdict 回答。
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target,
            f"已请求启动 {package}{resolution}",
            verdict,
            after,
            images=images,
            extra=extra,
        )

    async def wait_for(ctx: ToolContext, args: WaitArgs) -> ToolOutcome:
        """等界面就绪。等到了给证据，等不到说"没等到"，不说"失败"。"""
        target = f"mobile:{store.serial}"
        started = monotonic()

        if args.text is None:
            if args.seconds > 0:
                await _sleep(args.seconds)
            try:
                after = await store.observe()
            except MobileError as exc:
                return _failure(target, exc)
            return ToolOutcome(
                content=f"已等待 {args.seconds:g} 秒。\n\n{_describe_frame(after)}",
                value=ActionSnapshot(
                    snapshot=after, verification="confirmed", evidence="waited"
                ).model_dump(mode="json"),
            )

        try:
            snapshot = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)

        while True:
            node = find_in_tree(snapshot.nodes, args.text)
            elapsed = monotonic() - started
            if node is not None:
                return ToolOutcome(
                    content=(
                        f"等到了：「{node.label()}」在 {elapsed:.1f} 秒后出现。\n\n"
                        f"{_describe_frame(snapshot)}"
                    ),
                    value=ActionSnapshot(
                        snapshot=snapshot,
                        verification="confirmed",
                        evidence="element_appeared",
                    ).model_dump(mode="json"),
                    action=ActionResult(
                        status=ActionStatus.SUCCEEDED,
                        target=target,
                        detail=f"「{args.text}」已出现（{elapsed:.1f}s）",
                    ),
                )
            if monotonic() >= started + args.timeout_s:
                break
            # 轮询间隔 0.4 秒：一次 dump 本身就要 1~2 秒，再密也只是排队。
            await _sleep(0.4)
            try:
                snapshot = await store.observe()
            except MobileError as exc:
                return _failure(target, exc)

        # 没等到是"测不出"，不是"失败"：可能文字写法不同，也可能这一屏本来不需要它。
        # 所以 status 用 TIMEOUT（结果未知）而不是 FAILED（命令没被接受）。
        return ToolOutcome(
            content=(
                f"等了 {args.timeout_s:g} 秒，「{args.text}」始终没有出现在屏幕上。"
                "可能是文字写法不同（先 mobile_observe 看原文），也可能界面没有按预期前进——"
                "**不要重复等同一个东西**。\n\n"
                f"{_describe_frame(snapshot)}"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            value=ActionSnapshot(
                snapshot=snapshot, verification="insufficient", evidence="element_absent"
            ).model_dump(mode="json"),
            action=ActionResult(
                status=ActionStatus.TIMEOUT,
                target=target,
                detail=f"等 {args.timeout_s:g} 秒后「{args.text}」仍未出现",
            ),
        )

    async def batch(ctx: ToolContext, args: BatchArgs) -> ToolOutcome:
        """一次执行多条低风险动作；审批覆盖整批，判定仍逐步做。

        这里不重新实现任何动作：四个 handler 就是权威。批次只负责顺序、留一点界面
        稳定时间、收集结果，并在第一个未确认的步骤停下。任何一步的敏感拒绝和
        验证不足都原样保留——批量不能把"命中即拒绝"变成"继续执行后面几步"。
        """
        target = f"mobile:{store.serial}"
        lines = [f"mobile_batch：共 {len(args.steps)} 步，按顺序执行。"]
        results: list[dict[str, Any]] = []
        images: list[ToolImage] = []
        failed = False
        last_code: str | None = None
        last_action: ActionResult | None = None

        for index, step in enumerate(args.steps, 1):
            # 四类 handler 的签名各带自己的 args 模型；批次只在运行时分派，
            # 这里用 Any 收口，避免把四个同构分支写成四份重复代码。
            decision: tuple[Any, Any, str]
            if isinstance(step, BatchTapStep):
                decision = (
                    tap,
                    TapArgs.model_validate(step.model_dump(exclude={"action", "intent"})),
                    "tap",
                )
            elif isinstance(step, BatchTypeStep):
                decision = (
                    input_text,
                    TextArgs.model_validate(step.model_dump(exclude={"action", "intent"})),
                    "type",
                )
            elif isinstance(step, BatchKeyStep):
                decision = (
                    press_key,
                    KeyArgs.model_validate(step.model_dump(exclude={"action", "intent"})),
                    "key",
                )
            else:
                decision = (
                    wait_for,
                    WaitArgs.model_validate(step.model_dump(exclude={"action", "intent"})),
                    "wait",
                )
            handler, payload, label = decision

            outcome = await cast(Any, handler)(ctx, cast(Any, payload))
            images.extend(outcome.images)
            ok = not outcome.is_error and (
                outcome.action is None or outcome.action.status is ActionStatus.SUCCEEDED
            )
            status = outcome.action.status.value if outcome.action is not None else "unknown"
            verification = (
                outcome.value.get("verification")
                if isinstance(outcome.value, dict)
                else None
            )
            results.append(
                {
                    "index": index,
                    "action": label,
                    "intent": step.intent,
                    "ok": ok,
                    "status": status,
                    "verification": verification,
                    "detail": outcome.action.detail if outcome.action is not None else outcome.content,
                }
            )
            lines.append(
                f"[{index}/{len(args.steps)}] {label}"
                + (f"（{step.intent}）" if step.intent else "")
                + f" → {'ok' if ok else '未确认'}"
                + (f" · {verification}" if verification else "")
            )
            last_action = outcome.action
            if not ok:
                failed = True
                last_code = outcome.code
                lines.append(
                    f"第 {index} 步未确认，批次停止；后面 {len(args.steps) - index} 步没有执行。"
                    "先看当前屏幕，不要重发整批。"
                )
                break
            if index < len(args.steps):
                await _sleep(0.15)

        content = "\n".join(lines)
        if len(content) > _MAX_CONTENT_CHARS:
            content = content[:_MAX_CONTENT_CHARS] + "\n（批次输出已截断，完整分步见 value）"
        status = (
            last_action.status
            if failed and last_action is not None
            else ActionStatus.SUCCEEDED
        )
        value: dict[str, Any] = {
            "target": target,
            "total": len(args.steps),
            "executed": len(results),
            "completed": not failed and len(results) == len(args.steps),
            "steps": results,
        }
        return ToolOutcome(
            content=content,
            is_error=failed,
            code=last_code,
            value=value,
            action=ActionResult(
                status=status,
                target=target,
                detail=f"批次执行 {len(results)}/{len(args.steps)} 步" + ("，中途停止" if failed else ""),
            ),
            images=images,
        )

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
        images, extra = await _view_on_failure(target, verdict, after)
        return _swipe_outcome(
            target, args, verdict, delivery, after, images=images, extra=extra
        )

    async def set_wheel(ctx: ToolContext, args: WheelArgs) -> ToolOutcome:
        """把滚轮拨到目标值。模型只说「哪个滚轮、拨成什么」。

        闭环的每一步都长在真机教训上：

        - **慢拖不用甩**：甩的格数由惯性决定，预测不了；
        - **方向先猜后校**：手指上滑是不是数值增大、环绕怎么走，随 App 而变——每次拨动
          后看"到目标的数值距离"变近了还是变远了，变远就换方向；连续两滑没动也换一边；
        - **刻度现场标定**：每滑一次，用"这次拖了 Xpx、值变了 N"更新每单位的像素数，
          换一个 App 不用改任何数字；
        - **终判只认值相等**：到不了就如实报"停在几、试过哪些值"，绝不假装成功。
        """
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            located: UiNode | None = None
            if args.node is not None:
                if args.node >= len(before.nodes):
                    raise MobileError(
                        ActionStatus.FAILED,
                        f"节点 [{args.node}] 不存在：本次快照只有 {len(before.nodes)} 个可交互节点。"
                        "编号来自最近一次 mobile_observe，界面变了要重新观察",
                    )
                located = before.nodes[args.node]
            elif args.text is not None:
                located = find_in_tree(before.nodes, args.text)
            else:
                located = find_by_resource_id(before.nodes, args.resource_id or "")
            if located is None:
                wanted = args.text or args.resource_id or f"节点 [{args.node}]"
                raise MobileError(
                    ActionStatus.FAILED,
                    f"控件树里没有能对上「{wanted}」的节点。先用 mobile_observe 看这一屏："
                    "滚轮的当前值和 id 都写在节点列表里",
                )
            found = located
            if not is_wheel(found):
                raise MobileError(
                    ActionStatus.FAILED,
                    f"「{found.label()}」不是滚轮（{found.class_name}）：mobile_set_wheel 只拨"
                    "NumberPicker 一类的轮子；滚动列表、翻页用 mobile_swipe",
                )
            if before.unseen is not None:
                return _unseen_refusal(target, f"拨动滚轮「{found.label()}」", before)
            if found.bounds is None:
                raise MobileError(
                    ActionStatus.FAILED,
                    f"「{found.label()}」没有 bounds，无法算出拖动的起点和终点",
                )
            x1, y1, x2, y2 = found.bounds
            center_x, center_y = (x1 + x2) // 2, (y1 + y2) // 2
            hit = assess_action(before, hit_test(before.nodes, center_x, center_y))
            if hit is not None:
                return _sensitive_refusal(target, f"拨动滚轮「{found.label()}」", hit, before)
        except MobileError as exc:
            return _failure(target, exc)

        target_norm = normalize_wheel_value(args.value)
        target_num = wheel_value_number(args.value)
        current = wheel_value(found)
        if normalize_wheel_value(current) == target_norm:
            return _action_outcome(
                target,
                f"滚轮「{found.label()}」已经在「{args.value}」",
                Verdict(
                    status=ActionStatus.SUCCEEDED,
                    verification="already_satisfied",
                    evidence="wheel_already_at_value",
                    detail=f"动作前滚轮就显示「{current}」，与目标一致，没有拨动",
                ),
                before,
            )

        assert before.device.width is not None and before.device.height is not None
        per_dp = _px_per_dp(before.device.density)
        safe_top = round(_EDGE_TOP_DP * per_dp)
        safe_bottom = before.device.height - 1 - round(_EDGE_BOTTOM_DP * per_dp)

        def clamped(y: int) -> int:
            return max(safe_top, min(y, safe_bottom))

        pitch = max((y2 - y1) / 3.0, 40.0)  # 起步估计：一格 ≈ 可视高度的 1/3，滑一次就修正
        upward = True  # 方向先猜（上滑=数值增大是常见约定），拨一次就用实测纠正
        flipped = False
        stale = 0
        history: list[str] = []
        seen_values = {normalize_wheel_value(current): current}
        after = before
        reached = False
        lost = False

        for _attempt in range(1, _WHEEL_MAX_SWIPES + 1):
            swipes = _attempt
            current_num = wheel_value_number(current)
            distance = _WHEEL_MIN_DRAG_PX
            if current_num is not None and target_num is not None and target_num != current_num:
                remaining = abs(target_num - current_num)
                distance = int(min(pitch * remaining, _WHEEL_MAX_DRAG_PX))
            # 拖动的**触点必须落在滚轮内部**。第一次真机标定就栽在这里：以滚轮中心
            # 向两边展开 700px，起点落到了滚轮底边之外（y=1403 > 1324），Android 把
            # 这一手势投给了滚轮下面的列表——滚轮纹丝不动，4 次全空。
            # 所以触点固定在滚轮内部边缘，单次距离封顶为滚轮高度；更远的差值由
            # 闭环多滑几次完成（刻度是学出来的，不靠一次滑到位）。
            inset = 30
            max_drag = max(min(_WHEEL_MAX_DRAG_PX, (y2 - y1) - 2 * inset), _WHEEL_MIN_DRAG_PX)
            distance = max(min(distance, max_drag), _WHEEL_MIN_DRAG_PX)
            if upward:
                start_y = clamped(y2 - inset)
                end_y = clamped(start_y - distance)
            else:
                start_y = clamped(y1 + inset)
                end_y = clamped(start_y + distance)
            try:
                _check_point(before.device, center_x, start_y, "滑动起点")
                _check_point(before.device, center_x, end_y, "滑动终点")
                await store.swipe(center_x, start_y, center_x, end_y, _WHEEL_DRAG_MS)
                after = await store.observe()
            except MobileError as exc:
                return _failure(target, exc)
            node_now = same_node(after, found)
            if node_now is None:
                lost = True
                break
            new_value = wheel_value(node_now)
            seen_values.setdefault(normalize_wheel_value(new_value), new_value)
            if normalize_wheel_value(new_value) == target_norm:
                history.append(f"「{current}」→「{new_value}」")
                current = new_value
                reached = True
                break
            if new_value == current:
                stale += 1
                if stale >= 2:
                    if not flipped:
                        # 连续两滑纹丝不动：这个轮子的方向多半和猜的相反，换一边再试。
                        upward = not upward
                        flipped = True
                        stale = 0
                        continue
                    break  # 换了方向也不动：如实报"拨不动"，不要把 10 次尝试全烧完
                continue
            stale = 0
            history.append(f"「{current}」→「{new_value}」")
            old_num, new_num = wheel_value_number(current), wheel_value_number(new_value)
            if (
                target_num is not None
                and old_num is not None
                and new_num is not None
                and old_num != new_num
            ):
                # 现场标定：这一滑拖了 distance px、值变了 N 个单位。跨环绕的那一次会学偏
                # （03时→12时 数值上是"+9"，实际是倒退 3 格），但每滑都重学，两三次内自愈。
                pitch = max(distance / abs(new_num - old_num), 20.0)
                # 方向对不对，看**到目标的数值距离**是近了还是远了：环绕时差值的正负
                # 不可信，距离的绝对值依旧可信。
                if abs(target_num - new_num) > abs(target_num - old_num):
                    upward = not upward  # 这一滑把值带远了：下一滑换方向
            current = new_value
            found = node_now

        # "拨了几次"按**实际发出的滑动**数：值没动的那些滑也要算进去，
        # 否则"拨了 0 次"会和"滑了 4 次但轮子纹丝不动"互相矛盾。
        attempts = (
            f"拨了 {swipes} 次（{'；'.join(history)}）"
            if history
            else f"拨了 {swipes} 次，值始终没有变化"
        )
        if reached:
            verdict: Verdict = Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="confirmed",
                evidence="wheel_at_value",
                detail=(
                    f"{attempts}，滚轮现在是「{current}」，与目标「{args.value}」一致。"
                    "要确认整组设置，点确定后再观察"
                ),
            )
        elif lost:
            verdict = Verdict(
                status=ActionStatus.MISMATCH,
                verification="insufficient",
                evidence="wheel_lost",
                detail=(
                    f"{attempts}，中途滚轮不在屏幕上了（页面可能被弹窗或滑动带走），"
                    "停在「" + current + "」。先 mobile_observe 看现在的界面再决定，不要盲目重发"
                ),
            )
        else:
            shown = "、".join(dict.fromkeys(seen_values.values()))
            verdict = Verdict(
                status=ActionStatus.MISMATCH,
                verification="insufficient",
                evidence="wheel_value_not_reached",
                detail=(
                    f"{attempts}也没到「{args.value}」，滚轮停在「{current}」。"
                    f"这个轮子出现过的值：{shown}。两种可能：① 目标写法不对（对照上面的值改写法再拨）；"
                    "② 滚轮被页面变化带走或它不接受拖动。先看附图或重新观察再决定"
                ),
            )
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target, f"已尝试把「{found.label()}」拨到「{args.value}」", verdict, after, images=images, extra=extra
        )

    async def scroll_to(ctx: ToolContext, args: ScrollToArgs) -> ToolOutcome:
        """滚动直到找到目标。整个「滑一屏 → dump → 找」的循环都在这段代码里。

        与 set_wheel 同一个模式：模型只提供**意图**（找什么），几何与步数由代码承担。
        每一屏的判定复用 verify_swipe——"滑了但内容没动"在闭环里是**信息**（到底了），
        而在裸滑动里是要模型自己解释的失败。
        """
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            if before.unseen is not None:
                return _unseen_refusal(target, "滚动搜索", before)
        except MobileError as exc:
            return _failure(target, exc)

        def find_in(nodes: list[UiNode]) -> UiNode | None:
            if args.text is not None:
                return find_in_tree(nodes, args.text)
            return find_by_resource_id(nodes, args.resource_id or "")

        wanted = args.text if args.text is not None else args.resource_id or ""
        located = find_in(before.nodes)
        if located is not None:
            hit = assess_action(before, located)
            if hit is not None:
                return _sensitive_refusal(target, f"查看「{located.label()}」", hit, before)
            return _action_outcome(
                target,
                f"「{wanted}」不用滚，起始屏就有：节点 [{located.index}]「{located.label()}」",
                Verdict(
                    status=ActionStatus.SUCCEEDED,
                    verification="confirmed",
                    evidence="found_without_scrolling",
                    detail=(
                        f"目标就在当前屏上（节点 [{located.index}]）。"
                        f"要点它就调 mobile_tap(node={located.index})，不要先滚动"
                    ),
                ),
                before,
            )

        info = before.device
        assert info.width is not None and info.height is not None  # scroll 的前提：知道屏幕多大
        per_dp = _px_per_dp(info.density)
        safe_top = round(_EDGE_TOP_DP * per_dp)
        safe_bottom = info.height - 1 - round(_EDGE_BOTTOM_DP * per_dp)
        usable = safe_bottom - safe_top
        if usable <= _MIN_GESTURE_DISTANCE_PX:
            return _failure(
                target,
                MobileError(
                    ActionStatus.FAILED,
                    f"这块屏幕去掉系统手势带后没有可滚动的区域（{info.width}x{info.height}）",
                ),
            )
        page_px = int(usable * _SCROLL_PAGE_RATIO)
        center_x = info.width // 2
        # 手势车道：优先滚树里罩住节点最多的可滚动容器（双 pane 布局下屏幕
        # 中线可能落在详情 pane 上——真机教训）。挑不出容器才用全屏几何。
        lane = _pick_scroll_container(before.nodes)
        if lane is not None:
            lane_top = max(safe_top, lane[1])
            lane_bottom = min(safe_bottom, lane[3])
            if lane_bottom - lane_top > _MIN_GESTURE_DISTANCE_PX:
                center_x = max(lane[0] + 1, min((lane[0] + lane[2]) // 2, lane[2] - 1))
                safe_top, safe_bottom = lane_top, lane_bottom
                usable = lane_bottom - lane_top
                page_px = int(usable * _SCROLL_PAGE_RATIO)

        summary = [f"起始屏：{_screen_summary(before.nodes)}"]
        going_down = args.direction != "up"  # down 与 auto 都先往下找
        can_flip = args.direction == "auto"
        flipped = False
        stale = 0
        swipes = 0
        after = before
        lost: Verdict | None = None

        for _attempt in range(args.max_screens):
            if going_down:
                start_y = safe_bottom - round(usable * 0.1)
                end_y = start_y - page_px
            else:
                start_y = safe_top + round(usable * 0.1)
                end_y = start_y + page_px
            start_y = max(safe_top, min(start_y, safe_bottom))
            end_y = max(safe_top, min(end_y, safe_bottom))
            try:
                delivery = await store.swipe(center_x, start_y, center_x, end_y, _SCROLL_DRAG_MS)
                after = await store.observe()
            except MobileError as exc:
                return _failure(target, exc)
            swipes += 1
            swipe_verdict = verify_swipe(
                before, after, (center_x, start_y), (center_x, end_y), stable=delivery.stable
            )
            if swipe_verdict.evidence == "unexpected_screen":
                lost = Verdict(
                    status=ActionStatus.MISMATCH,
                    verification="unexpected_screen",
                    evidence="unexpected_screen",
                    detail=(
                        f"滑到第 {swipes} 屏时前台变成了 {foreground_of(after) or '未知'}："
                        "这一滑被系统当成了返回/切页手势。先 mobile_observe 看现在的界面，"
                        "回到原界面后可以用 direction 参数指定方向重试"
                    ),
                )
                break
            if not delivery.stable:
                lost = Verdict(
                    status=ActionStatus.MISMATCH,
                    verification="insufficient_evidence",
                    evidence="unstable",
                    detail=(
                        f"滑到第 {swipes} 屏后界面一直没有静止，抓不到可信的快照。"
                        "等它停下来再用 mobile_observe 看一眼"
                    ),
                )
                break
            if swipe_verdict.evidence == "no_movement":
                stale += 1
                if stale >= _SCROLL_STALE_LIMIT:
                    if can_flip and not flipped:
                        going_down = not going_down
                        flipped = True
                        stale = 0
                        summary.append(
                            f"第 {swipes} 屏：{'到底了，折返向上找' if not going_down else '到顶了，折返向下找'}"
                        )
                        continue
                    break  # 两个方向都到底：再滑也不会有新内容
                continue  # 第一次没动可能只是手势没被识别，下一屏换起点感受
            stale = 0
            summary.append(f"第 {swipes} 屏：{_screen_summary(after.nodes)}")
            located = find_in(after.nodes)
            if located is not None:
                hit = assess_action(after, located)
                if hit is not None:
                    return _sensitive_refusal(target, f"查看「{located.label()}」", hit, after)
                verdict = Verdict(
                    status=ActionStatus.SUCCEEDED,
                    verification="confirmed",
                    evidence="scroll_found",
                    detail=(
                        f"滑了 {swipes} 屏后找到「{located.label()}」（节点 [{located.index}]）。"
                        f"要点它就调 mobile_tap(node={located.index})——编号来自这份最新快照"
                    ),
                )
                images, extra = await _view_on_failure(target, verdict, after)
                return _action_outcome(
                    target,
                    f"已滚动 {swipes} 屏找到「{wanted}」",
                    verdict,
                    after,
                    images=images,
                    extra=extra,
                )

        if lost is not None:
            images, extra = await _view_on_failure(target, lost, after)
            return _action_outcome(target, f"滚动搜索「{wanted}」中断", lost, after, images=images, extra=extra)
        verdict = Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="scroll_exhausted",
            detail=(
                f"滑了 {swipes} 屏（两个方向都到底）也没有找到「{wanted}」。"
                "下面是每一屏看到的东西：目标可能不在列表里、写法对不上，"
                "或需要看图确认。不要用同样的关键词再滚一遍"
            ),
        )
        images, extra = await _view_on_failure(target, verdict, after)
        extra = (extra + "\n\n" if extra else "") + "\n".join(summary)
        return _action_outcome(target, f"已滚动 {swipes} 屏找「{wanted}」", verdict, after, images=images, extra=extra)

    async def swipe_page(ctx: ToolContext, args: SwipePageArgs) -> ToolOutcome:
        """按页滑动：坐标由代码算，模型只说方向和页数。逐页判定，出事即停。"""
        target = f"mobile:{store.serial}"
        try:
            before = await _observed()
            if before.unseen is not None:
                return _unseen_refusal(target, "翻页", before)
        except MobileError as exc:
            return _failure(target, exc)

        info = before.device
        assert info.width is not None and info.height is not None  # 翻页的前提：知道屏幕多大
        per_dp = _px_per_dp(info.density)
        top = round(_EDGE_TOP_DP * per_dp)
        bottom = round(_EDGE_BOTTOM_DP * per_dp)
        side = round(_EDGE_SIDE_DP * per_dp)
        vertical = args.direction in ("up", "down")
        # 手势车道：优先滚树里罩住节点最多的可滚动容器。横屏平板常是双 pane
        # （左列表、右详情），屏幕中线往往正落在详情 pane 上——在那儿滑只动
        # 折叠头部，真正的列表没被碰过（真机 2026-12-08 的教训）。树里挑不出
        # 容器（自绘界面）才退回全屏几何。
        lane = _pick_scroll_container(before.nodes)
        if lane is None:
            left, right = side, info.width - 1 - side
            upper, lower = top, info.height - 1 - bottom
        else:
            left = max(side, lane[0])
            right = min(info.width - 1 - side, lane[2])
            upper = max(top, lane[1])
            lower = min(info.height - 1 - bottom, lane[3])
        usable_h = lower - upper
        usable_w = right - left
        span = usable_h if vertical else usable_w
        if span <= _MIN_GESTURE_DISTANCE_PX:
            return _failure(
                target,
                MobileError(
                    ActionStatus.FAILED,
                    f"这块屏幕去掉系统手势带后没有可滑动的区域（{info.width}x{info.height}）",
                ),
            )
        page_px = int(span * _SCROLL_PAGE_RATIO)
        if vertical:
            x = (
                info.width // 2
                if lane is None
                else max(left + 1, min((left + right) // 2, right - 1))
            )
            start_y = lower - round(usable_h * 0.1)
            end_y = start_y - page_px if args.direction == "up" else start_y + page_px
            start: tuple[int, int] = (x, max(upper, min(start_y, lower)))
            end: tuple[int, int] = (x, max(upper, min(end_y, lower)))
        else:
            y = (
                info.height // 2
                if lane is None
                else max(upper + 1, min((upper + lower) // 2, lower - 1))
            )
            start_x = right - round(usable_w * 0.1)
            end_x = start_x - page_px if args.direction == "left" else start_x + page_px
            start = (max(left, min(start_x, right)), y)
            end = (max(left, min(end_x, right)), y)

        moves: list[str] = []
        after = before
        interrupted: Verdict | None = None
        for page in range(1, args.pages + 1):
            try:
                delivery = await store.swipe(*start, *end, _SCROLL_DRAG_MS)
                after = await store.observe()
            except MobileError as exc:
                return _failure(target, exc)
            verdict = verify_swipe(before, after, start, end, stable=delivery.stable)
            if verdict.evidence == "unexpected_screen":
                interrupted = Verdict(
                    status=ActionStatus.MISMATCH,
                    verification="unexpected_screen",
                    evidence="unexpected_screen",
                    detail=(
                        f"翻到第 {page} 页时前台变成了 {foreground_of(after) or '未知'}："
                        "这个界面的横/竖滑被系统当成了返回或切页。先 mobile_observe 再决定"
                    ),
                )
                break
            if not delivery.stable:
                interrupted = Verdict(
                    status=ActionStatus.MISMATCH,
                    verification="insufficient_evidence",
                    evidence="unstable",
                    detail=(
                        f"翻到第 {page} 页后界面一直没有静止。等它停下来用 mobile_observe 看一眼"
                    ),
                )
                break
            if verdict.evidence == "no_movement":
                interrupted = Verdict(
                    status=ActionStatus.MISMATCH,
                    verification="insufficient",
                    evidence="no_movement",
                    detail=(
                        f"第 {page} 页滑过去内容没有位移：多半已经到边界"
                        f"（{'竖' if vertical else '横'}向没有更多内容）。"
                        f"已翻完 {page - 1} 页，方向换成 "
                        f"{'down（下滑）' if args.direction == 'up' else 'up（上滑）' if args.direction == 'down' else 'right' if args.direction == 'left' else 'left'}"
                        "就能回去"
                    ),
                )
                break
            if verdict.evidence not in ("content_shift", "content_replaced", "value_changed"):
                # 兜住其余全部非成功判定（reverse_shift / empty_tree / insufficient_evidence /
                # inconclusive_change）与 inert_target：这一页没有翻过去，如实中断。
                # 以前它们会掉进成功路径——空树（游戏界面）时位移量是 0px，会拼出
                # "位移 0px 的成功翻页"。detail 用 verify_swipe 的原话，自带恢复建议。
                interrupted = Verdict(
                    status=(
                        ActionStatus.MISMATCH
                        if verdict.status is ActionStatus.SUCCEEDED
                        else verdict.status
                    ),
                    verification=verdict.verification,
                    evidence=verdict.evidence,
                    detail=f"翻到第 {page} 页时：{verdict.detail}",
                )
                break
            if verdict.evidence == "content_shift":
                moves.append(
                    f"第 {page} 页：{shift_phrase(verdict.movement.axis or 'y', verdict.movement.px)}"
                )
            elif verdict.evidence == "content_replaced":
                moves.append(f"第 {page} 页：整屏内容被替换（翻页式界面的正常翻页）")
            else:  # value_changed：位移没到阈值但控件值变了（比如拨轮），也算翻过去了
                moves.append(f"第 {page} 页：{verdict.detail}")
        if interrupted is not None:
            images, extra = await _view_on_failure(target, interrupted, after)
            return _action_outcome(
                target,
                f"已尝试{'竖' if vertical else '横'}向翻页 {args.direction} ×{args.pages}",
                interrupted,
                after,
                images=images,
                extra=extra,
            )
        final = Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="content_shift",
            detail="；".join(moves) + f"。现在在翻完 {args.pages} 页后的这一屏",
        )
        return _action_outcome(
            target,
            f"已{args.direction}翻 {args.pages} 页",
            final,
            after,
        )

    async def open_uri(ctx: ToolContext, args: MobileOpenArgs) -> ToolOutcome:
        """deep link 直达：先送到，再判前台到没到。解析出的包名决定判定走哪条路。"""
        target = f"mobile:{store.serial}"
        problem = uri_problem(args.uri)
        if problem is not None:
            return _failure(target, MobileError(ActionStatus.FAILED, problem))
        try:
            before = await _observed()
            package = await store.open_uri(args.uri)
            after = await store.observe()
        except MobileError as exc:
            return _failure(target, exc)
        verdict = verify_open_uri(before, after, package)
        images, extra = await _view_on_failure(target, verdict, after)
        return _action_outcome(
            target,
            f"已请求打开 {args.uri}" + (f"（目标包 {package}）" if package else ""),
            verdict,
            after,
            images=images,
            extra=extra,
        )


    # 描述随开关变。开关关着时，什么时候看图要模型自己决定；开着时它每一步都看得见，
    # 描述里再叫它"加 attach_image"只会让它多调一次。
    view_note = (
        "判定没能确认时（点了没反应、测不出位移），结果里会附一张**动作后的屏幕**——"
        "先看它再决定下一步。"
        if view_by_default
        else ""
    )
    if view_by_default:
        observe_description = (
            "读取手机当前的屏幕：前台是哪个 App、屏幕上有哪些可见文本与可点控件"
            "（含坐标），并附一张这一屏的截图。这是「手机现在是什么样」的唯一入口。"
            "**两样东西一起看**：控件树告诉你哪个节点可点、编号是多少、文字是什么；"
            "截图告诉你这一屏到底长什么样（弹窗压着什么、图标挨着图标是什么关系）。"
            "**定位和点击一律用节点编号或文字**（mobile_tap(text=...) / node）——"
            "截图是缩小过的，它上面的像素不是屏幕坐标。"
            "屏幕熄灭、变暗或停在锁屏时会直接说明——这时节点为空**不代表界面上没有东西**，"
            "也不会附图，需要用户点亮并解锁。"
            "只要文字、不需要画面时可以传 attach_image=false。" + note
        )
        screenshot_description = (
            "抓一张当前屏幕的截图并把原图存档，返回文件路径与尺寸。"
            "mobile_observe 已经每次带图，这个工具用在**要把原图留档给人看**的时候；"
            f"传 attach=true 时这张图也会直接给你看（长边压到 {MODEL_IMAGE_MAX_SIDE} 的 JPEG）。"
            + note
        )
    else:
        observe_description = (
            "读取手机当前的屏幕：前台是哪个 App、屏幕上有哪些可见文本与可点控件"
            "（含坐标）。这是「手机现在是什么样」的唯一入口。"
            "屏幕熄灭、变暗或停在锁屏时会直接说明——这时节点为空**不代表界面上没有东西**，"
            "需要用户点亮并解锁。"
            "**控件树读不出内容时（节点为 0、或全是没文字的图标）加 attach_image=true**，"
            "截图会直接给你看；那是唯一能回答「这个弹窗长什么样」的通道。" + note
        )
        screenshot_description = (
            "抓一张当前屏幕的截图并保存到本地，返回文件路径与尺寸。"
            "默认**只给引用、不给画面**（attach=false）；要看画面就传 attach=true，"
            f"截图会直接出现在你眼前（长边压到 {MODEL_IMAGE_MAX_SIDE} 的 JPEG）。" + note
        )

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
            name="mobile_list_devices",
            description=(
                "列出 adb 里连接的全部设备，并标出当前操作的是哪一台。"
                "**只在多设备/怀疑连错设备时用**；单台设备用 mobile_device_info 就够"
                + note
            ),
            args_model=NoArgs,
            handler=list_devices,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=30.0,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_current_app",
            description=(
                "快速查当前前台是哪个 App（只跑一条 dumpsys，比 mobile_observe 快一个量级）。"
                "不返回屏幕内容；要看节点和截图还得用 mobile_observe" + note
            ),
            args_model=NoArgs,
            handler=current_app,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=30.0,
            output_model=ForegroundApp,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_observe",
            description=observe_description,
            args_model=ObserveArgs,
            handler=observe,
            danger=DangerLevel.READ,
            timeout_s=90.0,
            output_model=MobileSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_screenshot",
            description=screenshot_description,
            args_model=ScreenshotArgs,
            handler=screenshot,
            danger=DangerLevel.READ,
            timeout_s=90.0,
            output_model=ScreenshotRef,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_tap",
            description=(
                "点击屏幕上的目标。**优先用 text 传「屏幕上看到的文字」**（如 text=\"添加\"），"
                "World 自己在控件树里找它并算中心点；文字为空或会变的图标按钮用 resource_id。"
                "只有刚 observe 完、编号还新鲜时才用 node；"
                "x/y 坐标是最后的兜底，不要拿它当常规手段——自己算中心点容易点偏。"
                "**不要对可滚动的列表/时间盘用 tap**：它们只认 swipe，点了不会变。"
                "点击后会重新抓屏验证：命中可点控件且界面变化 → 成功；"
                "命中可点控件但没有变化 → 视为异常（不要重发，先观察）；"
                "点在空白处没有变化 → 正常（那里本来就没有可点的东西）。"
                "落点或当前屏幕命中敏感特征（支付/删除/发送/授权/密码等）时会被**拒绝**，"
                "手机不会被触碰——那一步要由人在手机上完成，不要重发。"
                "屏幕熄灭或停在锁屏时同样会被拒绝（看不见就不点），需要用户点亮并解锁。"
                + view_note
                + note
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
                "back 靠界面变化判断，若本来就在桌面则无变化属于正常。"
                + view_note
                + note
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
                "往**当前获得焦点**的输入框**追加**文本（先 mobile_tap 点一下输入框）。"
                "**框里已经有字、或看起来有上次留下的虚影/提示语时，改用 mobile_set_text**："
                "它是替换，不用先清空。"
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
                "屏幕熄灭或停在锁屏时同样会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=TextArgs,
            handler=input_text,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_set_text",
            description=(
                "把输入框里的内容**换成**这段文字（先清空再填，一步做完）。"
                "**框里已经有字或提示语时用它，不要先 mobile_clear_text**——"
                "搜索框常留着上次的字或「搜索…」的提示语，那种字清不掉也不用清，"
                "本工具会连点框、清空、填字一起做，最后判定「框里是不是就是你要的内容」。"
                "field 传框上现在显示的字（可含那行残留/提示语）就会先点它拿焦点；"
                "已经点过输入框就留空。"
                "判定分三种，看到就照做：框里**正好是**这段 → 成功；"
                "框里是「原有内容+这段」或夹在中间 → 清空没生效，**别再清**，"
                "用本工具把完整内容重填一次；框里什么也没变 → 焦点不在框上，先 tap 那个框。"
                "中文等非 ASCII 需设备端 ADB Keyboard，不支持会明确拒绝且不碰设备。"
                "当前屏幕有交易入口或密码框时会被**拒绝**，需要人在手机上完成。"
                + view_note
                + note
            ),
            args_model=SetTextArgs,
            handler=set_text,
            danger=DangerLevel.WRITE,
            timeout_s=180.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_clear_text",
            description=(
                "清空**当前获得焦点**的输入框里的全部文字（先 mobile_tap 点一下输入框）。"
                "**要换成别的字请直接用 mobile_set_text**（它自带清空），"
                "只有「只清掉、不填别的」这种需求才用它。"
                "需要设备端输入法支持（ADB Keyboard），不支持会明确报错。"
                "判定看输入框里的字数是否真的变少：清空 → 成功；只清掉一部分 → 光标不在末尾，"
                "先点输入框末尾再清；完全没变 → 没有焦点、命令没被接收，"
                "**或者这段字本来就是提示语/上次残留的虚影**（清不掉也不用清）——"
                "两种情况都**不要重发**，改用 mobile_set_text 填你要的内容。"
                "**空着的输入框可能把提示语（如「搜索…」）当文字读出来**——"
                "那说明已经清空，不是没清干净。"
                "当前屏幕有交易入口或密码框时会被**拒绝**，手机不会被触碰；"
                "屏幕熄灭或停在锁屏时同样会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=NoArgs,
            handler=clear_text,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_wait",
            description=(
                "等待界面就绪。给 text 就等这段文字出现，只给 seconds 就定时等。"
                "**启动 app 之后、提交之后、输入之后**先等，而不是立刻再 observe 或重复点击——"
                "界面正在切换时点下去，点到的是旧位置，看起来像「点了没反应」。"
                "等到了会说明几秒后出现；等不到会如实说没等到（不算失败），"
                "那时先 mobile_observe 看现在是什么，不要重复等同一个东西。" + note
            ),
            args_model=WaitArgs,
            handler=wait_for,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_batch",
            description=(
                "一次执行最多 5 步 tap/type/key/wait，减少模型往返。"
                "每步都走原来的敏感判定与验证；第一个未确认的步骤会停止整批，"
                "后面的步骤不会执行。一次批准覆盖整批，所以 always_confirm。"
                "**不要用它做滚轮、时间盘、下拉选择**：那些用 mobile_set_wheel / "
                "mobile_scroll_to，别自己算滑动量。"
                + note
            ),
            args_model=BatchArgs,
            handler=batch,
            danger=DangerLevel.WRITE,
            always_confirm=True,
            timeout_s=300.0,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_list_apps",
            description=(
                "列出手机上已安装的 App **包名**（可按 query 过滤）。"
                "**但优先用 mobile_launch_app 的 name 参数**（应用名），它内置了常见应用的对照表；"
                "只有表里没有时才来这里按包名里的词找（浏览器 → browser/chrome，"
                "设置 → settings，微信 → wechat/tencent.mm）。"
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
                "启动一个 App。**优先用 name 传应用名**（如 name=\"百词斩\"、name=\"淘宝\"），"
                "内置了 40+ 常见应用的中文名对照表；只有表里没有时才用 package 传包名。"
                "**不要为了打开一个 app 去逐个猜包名**——命不中会明确告诉你表里没有，"
                "并给出三条替代路径。"
                "会等前台真的切过去再判定：前台变成该包 → 成功；前台换成了别的 → "
                "unexpected_screen；前台没变 → 无法确认（冷启动可能还没完成，别急着重发，"
                "先用 mobile_wait 等）。包不存在或没有可启动入口会明确报错，"
                "不会因为 adb 退出码是 0 就说成功。"
                + view_note
                + note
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
                "位移方向对 → 成功；内容没位移但某个控件的值变了（滚轮、计数器："
                "滑动改的是值，不是位置）→ 也算成功；要把滚轮拨到指定值时**优先用 mobile_set_wheel**；"
                "测过但既没位移也没有值变化 → no_movement（可能已到列表边界，也可能手势没被识别，"
                "**先看这一屏再决定**：是边界就换方向或换一块内容，没被识别就换个起点）；"
                "可比较的节点太少、或界面一直没静止 → insufficient_evidence（测不出，不是失败；"
                "需要看画面就 mobile_observe(attach_image=true)）。"
                "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=SwipeArgs,
            handler=swipe,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=SwipeSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_set_wheel",
            description=(
                "把滚轮（时间盘、日期盘、选择器）**拨到指定值**。你只说「哪个滚轮、拨成什么」："
                "拖动方向和每次拖多远由 World 现场标定——先探一小步学会这个轮子的刻度，"
                "再一步步拨到位；终判以滚轮显示的值等于目标为准，到不了会如实说停在几、"
                "见过哪些值，不会假装成功。**滚轮一律优先用它**，不要自己一格一格 mobile_swipe"
                "（一格多少像素随 App 而变，快甩还会甩过头）。定位给 resource_id 最稳，"
                "text 给滚轮当前显示的文字也行；value 按滚轮显示的样子写"
                "（「09时」，写「9时」也可以，会自动归一化；单位别写错，12时 ≠ 12分）。"
                "列表和页面的滚动仍然用 mobile_swipe。"
                "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=WheelArgs,
            handler=set_wheel,
            danger=DangerLevel.WRITE,
            timeout_s=240.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_scroll_to",
            description=(
                "滚动屏幕直到找到目标（列表里翻页找人、设置页里翻某一项）。"
                "你只说「找什么」（text 或 resource_id），滑几屏、往哪个方向由 World 执行："
                "每滑一屏就在控件树里找一次，默认先往下、到底自动折返向上，最多 8 屏。"
                "找到会直接给节点编号（mobile_tap(node=n) 可点）；找不到会把每一屏看到的"
                "文字列出来，供你换关键词或改用视觉。"
                "**不要再用 mobile_swipe 一屏一屏地滑着找东西**——那会把十几轮观察"
                "和坐标计算全压在你自己身上；只有滑本身就是目的（刷内容）才用"
                "mobile_swipe_page 或 mobile_swipe。"
                "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=ScrollToArgs,
            handler=scroll_to,
            danger=DangerLevel.WRITE,
            timeout_s=240.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_swipe_page",
            description=(
                "按页滑动（翻页、刷信息流、轮播图切页）：你只说方向（up/down/left/right，"
                "按**手指移动方向**，up=上滑看下一页）和页数（1-3），起点终点由 World 按"
                "屏幕尺寸和系统手势区计算，不会落进通知栏/返回手势区。"
                "**翻页找某个东西时改用 mobile_scroll_to**（它会在找到时停下来给你编号）；"
                "只有滑本身就是目的时用这个。精细手势（半屏拖动、从某一行往上划）用"
                "四坐标的 mobile_swipe。"
                "屏幕熄灭或停在锁屏时会被拒绝，需要用户点亮并解锁。"
                + view_note
                + note
            ),
            args_model=SwipePageArgs,
            handler=swipe_page,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
            world="mobile",
        ),
        ToolDefinition(
            name="mobile_open",
            description=(
                "用 deep link 直达 app 内的页面（如 taobao://item?id=1），"
                "**跳过启动页、首页和找入口**——比 launch_app 再逐步点击快得多。"
                "需要知道目标 app 注册的 URI 格式；不确定就先 mobile_launch_app 打开应用。"
                "打不开会明确报错（设备上没有 app 认这个 scheme），不要重试同一个 URI。"
                "URI 不允许含 `&`（多参数链接暂不支持）和空格（参数值先做 URL 编码）。"
                + view_note
                + note
            ),
            args_model=MobileOpenArgs,
            handler=open_uri,
            danger=DangerLevel.WRITE,
            timeout_s=120.0,
            output_model=ActionSnapshot,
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
    "MobileOpenArgs",
    "MobileStore",
    "NoArgs",
    "ScrollToArgs",
    "SwipeArgs",
    "SwipePageArgs",
    "TapArgs",
    "TextArgs",
    "build_mobile_tools",
]
