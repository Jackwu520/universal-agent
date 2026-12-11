"""Mobile World 的数据模型：设备、屏幕、UI 节点、截图引用。

与 Home 的 Entity 模型**刻意不同**，这不是偷懒，是因为对象本身的形状不同：

- 灯的"状态"是四五个字段，可以完整枚举；
- 手机的"状态"是**一整块屏幕**——前台是哪个 App、屏幕上有什么可点的东西。
  把屏幕硬塞进 `EntityState` 会得到 `state={power:..., text:"..."}` 这种谁都不认的东西。

所以两边共享的不是数据模型，而是**下面三样东西**（都在 `tools/types.py` 里）：
`ActionStatus` 五态、`ActionResult`、`ToolOutcome`。Agent 看到的失败语义与 Home 完全一致，
只是 `observed` 里装的是屏幕快照而不是灯的开关。

`MobileError` 也自成一体，不共用 `HomeError`：两个世界住在不同的包里，
让 Mobile 去 import `worlds.home.model` 只为了异常类，会造出一条本不该存在的依赖边。
形状相同（`status` + `message`）就够了——**结构一致比类型同一更重要**。
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from universal_agent.extensions.capabilities.contracts.types import ActionStatus


class ConnectionKind(StrEnum):
    """设备是怎么连上来的。

    它不只是"给人看的信息"：`TCP` 意味着断连是**网络抖动**（可以重试），
    `USB` 意味着断连是**线被拔了**（重试没用，得叫人插回去）。
    """

    USB = "usb"
    TCP = "tcp"
    UNKNOWN = "unknown"


class DeviceState(StrEnum):
    """`adb devices` 报告的状态。只有 `DEVICE` 才代表"能执行命令"。

    `UNAUTHORIZED` 是最常见的新手坑：线插好了、设备也在，但手机上那个
    "允许 USB 调试吗"的对话框没点——此时任何命令都会失败，而错误信息很晦涩。
    """

    DEVICE = "device"
    OFFLINE = "offline"
    UNAUTHORIZED = "unauthorized"
    UNKNOWN = "unknown"


class DeviceInfo(BaseModel):
    """一台手机的身份证 + 当前连接状况。

    每个字段都允许 `None`：`getprop` 在不同厂商 ROM 上可能返回空字符串，
    而"不知道型号"和"设备不在"是两件事，不能因为拿不到型号就报成不可达。
    """

    serial: str = Field(description="adb 设备序列号；USB 形如 R5CT30XXXXX，Wi-Fi 形如 192.168.1.23:5555")
    model: str | None = None
    android_version: str | None = None
    sdk: int | None = None
    # 屏幕宽高，**当前朝向下的像素**：与 observe / tap / swipe 用的是同一个坐标系。
    # 以前这里是 `wm size` 的自然（竖屏）尺寸，而 observe 按当前朝向换算——同一台横屏的
    # 平板，device_info 报 1600x2560、observe 报 2560x1600。模型被要求"操作前先读
    # device_info"，于是它先认定屏幕宽 1600，再看到 observe 里的 (2000, 300) 就不敢点了。
    width: int | None = None
    height: int | None = None
    # 面板的自然尺寸（竖屏），即 `wm size` 的口径。转屏时 observe 用它加当前旋转角重新换算，
    # 不必依赖最多可能过期 60 秒的缓存。
    panel_width: int | None = None
    panel_height: int | None = None
    # 0 / 2 = 竖屏，1 / 3 = 横屏（Android 的 Surface.ROTATION_0 / 90 / 180 / 270）。
    # None 表示没问到——此时 width/height 只能按自然朝向报，文案里不会冒充知道朝向。
    rotation: int | None = None
    density: int | None = None
    connection: ConnectionKind = ConnectionKind.UNKNOWN
    state: DeviceState = DeviceState.UNKNOWN
    battery: int | None = None

    @model_validator(mode="after")
    def _fill_panel_from_current(self) -> Self:
        """没单独给面板尺寸时，按当前朝向反推：横屏下当前尺寸是面板尺寸转了 90°。

        保证"width/height 已知则 panel 已知"——observe 换算坐标空间时依赖这一点。
        """
        if self.panel_width is None and self.width is not None:
            self.panel_width = self.height if self.rotation in (1, 3) else self.width
        if self.panel_height is None and self.height is not None:
            self.panel_height = self.width if self.rotation in (1, 3) else self.height
        return self

    @property
    def resolution(self) -> str | None:
        """`宽x高`，当前朝向。"""
        if self.width is None or self.height is None:
            return None
        return f"{self.width}x{self.height}"

    @property
    def orientation(self) -> str | None:
        """「横屏」/「竖屏」；没问到旋转角时为 None，不猜。"""
        if self.rotation is None:
            return None
        return "横屏" if self.rotation in (1, 3) else "竖屏"


class UiNode(BaseModel):
    """UI 树里的一个节点——只保留"模型看了有用"的部分。

    uiautomator 的原始 dump 里 90% 是纯布局容器（FrameLayout/ViewGroup），
    对"屏幕上有什么"这个问题毫无贡献，却要按节点数消耗上下文。
    所以解析时就过滤掉（见 `dump.py`），这里只留可见文本与可交互元素。
    """

    index: int = Field(description="本次快照内的序号，从 0 开始；后续动作可以用它指代节点")
    text: str = ""
    desc: str = Field(default="", description="content-desc（无障碍描述），图标按钮往往只有它")
    resource_id: str = ""
    class_name: str = ""
    clickable: bool = False
    scrollable: bool = False
    enabled: bool = True
    # —— 状态三件套 ——
    #
    # 这三个属性描述的不是"这一屏有什么"，而是"这些东西现在是什么状态"。
    # 缺了它们，**所有靠状态变化的交互都不可见**：闹钟时间盘上点一下只是换了
    # `selected`，复选框只是换了 `checked`，输入框只是换了 `focused`——而
    # `(text, desc, resource_id, class_name, bounds)` 这五个属性一个都不动。
    # 真机实测：32 次滑动里 26 次被判"没动"，其中 19 次在时间盘上；
    # 48 次点击里 15 次"命中控件但界面没变"，其中 11 次点的是时间盘。
    # 那些"没反应"的点击其实是生效的，只是生效在没人读的属性里。
    #
    # `checked` 与 `selected` 分开而不是合并：Switch/CheckBox 用 checked，
    # Tab/列表项用 selected，同一个 ROM 上两者可以同时为真且含义不同。
    selected: bool = Field(default=False, description="是否被选中（Tab、列表项、时间盘当前行）")
    checked: bool = Field(default=False, description="是否勾选（Switch、CheckBox、RadioButton）")
    focused: bool = Field(default=False, description="是否持有输入焦点")
    # 密码框。`text` 已经被掩码成圆点（见 `dump.py`），但"这是个密码框"这件事本身
    # 必须让 World 知道——往里输入是 T2 要拦的动作，而靠文字猜是猜不出来的。
    password: bool = False
    bounds: tuple[int, int, int, int] | None = Field(
        default=None, description="(x1, y1, x2, y2)，屏幕像素坐标"
    )
    # 这个节点**是怎么来的**。视觉枚举出来的候选节点被并进同一份 `nodes` 列表
    # （编号统一，`tap(node=n)` 不必知道来源），但两者的证据强度根本不是一回事：
    #
    # - `tree`：uiautomator 报的，`clickable` / `enabled` / `selected` 都是设备说的**事实**；
    # - `vision`：小模型看着图说"这里有个东西"，`clickable=True` 是我们**假设**的，
    #   `bounds` 是一个**单点** (x, y, x, y)（它只知道大概在哪，不知道边界）。
    #
    # 混为一谈的后果在真机上出现过：`tap` 命中一个视觉节点后报
    # "命中可点控件，但界面没变化"，把一个"猜的位置可能不准"包装成了"控件无响应"；
    # 更糟的是视觉节点被算进界面指纹，导致**每次**带视觉的观测都判成"界面变了"
    # （before 有视觉节点、after 没有，两边永远不同）。
    source: Literal["tree", "vision"] = Field(
        default="tree", description="tree=控件树实测；vision=看图猜的落点"
    )

    def label(self) -> str:
        """节点的一句话标签。优先可见文本，其次无障碍描述，最后类名。"""
        if self.text:
            return self.text
        if self.desc:
            return self.desc
        short = self.class_name.rsplit(".", 1)[-1] if self.class_name else "节点"
        return f"（无文字 {short}）"


class ForegroundApp(BaseModel):
    """前台是谁。Android 的"前台"永远是一个 Activity，不是一个 App 名。"""

    package: str
    activity: str

    @property
    def component(self) -> str:
        return f"{self.package}/{self.activity}"


class ConnectedDevice(BaseModel):
    """`adb devices` 里的一台设备。

    `selected` 标记当前 World 实际操作的是哪一台：多设备时模型最容易犯的错
    就是"以为在操作 A，其实在操作 B"，所以列表必须带这个标记。
    """

    serial: str
    state: str
    connection: ConnectionKind
    selected: bool = False



class UiDump(BaseModel):
    """一次 UI dump 的解析结果。

    `total_nodes` 与 `len(nodes)` 故意分开：前者说明"这一屏有多复杂"，
    后者是"过滤后剩下多少"。只有前者能让人判断"是不是界面太复杂被截断了"。
    """

    nodes: list[UiNode] = Field(default_factory=list)
    total_nodes: int = 0
    truncated: bool = False
    width: int | None = None
    height: int | None = None
    rotation: int | None = None


# 屏幕状态，来自电源管理（`dumpsys power`），与控件树**互不相干**。
#
# 为什么需要它：控件树读不到内容时，树自己解释不了原因。小米平板 5（MIUI / Android 11）
# 实测——锁屏唤醒后不碰它，约 7 秒屏幕开始变暗，此时 uiautomator dump 只剩 SystemUI 的
# 两个遮罩节点、screencap 是全黑图，而 `mWakefulness` 还是 Awake、Display Power 还是 ON，
# 再过约 3 秒才变成 Asleep。也就是说"空树"是屏幕状态造成的，不是界面上没有东西；
# 只看控件树（甚至只看 mWakefulness）都会把这读成"亮着屏的空白页面"。
ScreenState = Literal["on", "dim", "off", "dozing", "dreaming", "unknown"]

# 各状态的陈述。只说**量到了什么**，不猜界面内容（以前这里是"可能是纯图形界面、视频、
# 或锁屏"——三个猜测里没有一个是量出来的）。
_SCREEN_PHRASES = {
    "dim": "屏幕正在变暗，马上要自动熄屏",
    "off": "屏幕已熄灭",
    "dozing": "屏幕处于息屏显示状态",
    "dreaming": "屏幕上正在显示屏保",
}


class MobileSnapshot(BaseModel):
    """一次完整的现场观察：设备 + 屏幕 + 前台 + 屏幕上的节点。

    这里**没有 revision**，与 `HomeSnapshot` 的区别是本质的：Home 的状态由设备推送维护，
    可以给"变了几次"计数；手机的屏幕没有推送，每次都是现场抓的一份新样本，
    两次观察之间发生的变化无人知晓。冒充一个 revision 只会让模型误以为它能增量对比。
    """

    device: DeviceInfo
    foreground: ForegroundApp | None = None
    screen: ScreenState = Field(
        default="unknown",
        description="屏幕亮着 / 正在变暗 / 已熄灭 / 息屏显示 / 屏保；unknown=没问到，不等于看不见",
    )
    keyguard: bool | None = Field(
        default=None, description="锁屏是否正在显示；None=没问到。锁屏显示时控件树里是锁屏，不是应用"
    )
    nodes: list[UiNode] = Field(default_factory=list)
    total_nodes: int = 0
    truncated: bool = False
    captured_at: float = Field(default=0.0, description="抓取时刻（epoch 秒）")
    visual: VisualObservation | None = Field(
        default=None,
        description="视觉兜底补出的界面描述；树可用时必须是 None（P3）",
    )

    @property
    def unseen(self) -> str | None:
        """这份快照**代表不了用户眼前的界面**时返回原因，否则返回 None。

        "没问到"（unknown / None）一律按看得见处理：没有证据说看不见，就不能拒绝动作。
        """
        phrase = _SCREEN_PHRASES.get(self.screen)
        if self.keyguard:
            return f"锁屏显示中，{phrase}" if phrase else "锁屏显示中"
        return phrase


class VisualObservation(BaseModel):
    """视觉兜底补出来的界面描述。

    只有在控件树**客观不可用**时才产生（树空、或全是没文字的图标）。
    它与树节点共用一套编号空间：`candidates` 里的 index 已经接在树节点之后，
    所以 `mobile_tap(node=n)` 不需要知道这个节点来自树还是图。

    `reason` 必须说明为什么触发——"为什么这次看了图"要能被回溯，P3 要求调用次数可统计。
    """

    reason: str = Field(description="触发视觉的客观原因，如 tree_empty / no_labels")
    model: str = Field(default="", description="用的视觉模型名")
    summary: str = Field(default="", description="模型对这一屏的文字描述")
    candidates: list[UiNode] = Field(default_factory=list)
    elapsed_ms: int = Field(default=0, description="视觉调用耗时")
    screenshot_path: str | None = Field(default=None, description="存档的截图路径，供人复核")


class ScreenshotRef(BaseModel):
    """截图的**引用**，不是截图本身。

    工具返回这个引用：文件在哪、多大、什么尺寸、校验和。会话日志里存的也只是它。
    模型要看画面时，走的是另一条路：截图先压成长边 `MODEL_IMAGE_MAX_SIDE` 的 JPEG
    （原图 1080p 编码后动辄上万 token），再作为 `ToolOutcome.images` 附在结果里；
    `UA_LLM_IMAGES=1` 时每次观察都附（D-045）。不附图的时候，工具的文字里会明说没附。
    """

    path: str = Field(description="相对工作区的路径，如 .ua/attachments/shot-1a2b3c4d.png")
    width: int
    height: int
    bytes: int
    sha256: str

    @property
    def human_size(self) -> str:
        if self.bytes < 1024:
            return f"{self.bytes} B"
        if self.bytes < 1024 * 1024:
            return f"{self.bytes / 1024:.1f} KB"
        return f"{self.bytes / (1024 * 1024):.1f} MB"


# 一次写操作的验证结论。它**不是** ActionStatus 的同义词，而是"凭什么这么判"：
# 同一个 MISMATCH 既可能是"看到了明确的相反状态"，也可能是"命令执行了但无法确认"，
# 这两件事对模型的意义完全不同——前者该换方法，后者该再观察一次或问人。
Verification = Literal[
    "confirmed",          # 有正向证据：目标控件 + 界面变化
    "reached",            # 明确到达目标状态（如前台就是桌面）
    "already_satisfied",  # 动作前就已经处于目标状态
    "inert_target",       # 点/滑在没有可交互、可滚动的位置，未变化符合预期
    "no_effect",          # 命中了可点控件，但界面没有任何变化
    "unexpected_screen",  # 界面变了，但不是期望的那个（如按 home 到了别的 App）
    "insufficient",       # 命令已执行，但无法确认效果
    # —— 以下两个是 M1 第二阶段（swipe）新增，专治"零位移"与"测不出"的混淆 ——
    "no_movement",          # **测过了**，位移小于阈值：确实没动（如已到列表边界）
    "insufficient_evidence",  # **测不出**：可匹配节点不足 / 界面未静止，不能下任何结论
    # —— T2 新增：动作**没有发出**，因为它会落在敏感位置 ——
    "permission_denied",    # 被 World 内的敏感特征判定拒绝，设备未被触碰
]

# 允许按的键，闭集而不是"任意 keycode"：模型没有"输入任意键值"的通道。
#
# `enter` 是这一组里最关键的一个：搜索框输完字**必须提交**，否则界面停在联想词列表上，
# 而"已经输进去了"看起来像"已经搜索了"。真机实测过一次：模型输完 "US President"
# 看到满屏联想词，直接回报"搜索已完成…任务完成"，其实一次搜索都没发出去。
# `delete` 补的是"输入错了要能改"，否则只能整段重打。
# `power` 只在需要人配合点亮屏幕时用，判定一律报"无法确认"——熄屏后没有界面可依据。
KeyName = Literal[
    "back",
    "home",
    "enter",
    "delete",
    "tab",
    "space",
    "volume_up",
    "volume_down",
    "power",
]

# —— 文本输入的字符域 ——
#
# 为什么这份定义在这里（而不是 `adb.py` 或 `caps.py`）：它是"手机世界"的共同词汇——
# capability 层要在调设备**之前**就拒绝（否则一次越界输入要先等两次 observe），
# 适配器层要在真正发送**之前**再拒一次（防御别的调用方）。两边都需要同一份事实，
# 而两份复制的白名单必然会漂移，所以放在两边都已 import 的这里。
#
# 为什么是白名单而不是转义：`adb shell <args>` 会把 argv 用空格拼成一个字符串发给
# 设备端，由**设备上的 sh** 执行。所以"我们没用本地 shell"只挡住了本机注入，
# 挡不住 `a;reboot` 在设备端被拆成两条命令。而转义规则取决于对方是 mksh / toybox /
# bash，各 ROM 并不统一；白名单的边界可以穷举、可以测试。
#
# 空格单独处理：Android `input text` 约定用 `%s` 表示空格（其余字符不做任何替换，
# 静默改字比报错更坏）。
TEXT_INPUT_SAFE_PUNCT = frozenset(" .,:@_-+=/")
# 单次输入的字符上限。adb 的命令行本身有长度限制（Windows 上约 8k），
# 而"一次输入 500 字"在真实任务里几乎总是模型在乱来——分成多次比一次超长更可控。
TEXT_INPUT_MAX_CHARS = 200


# 包名与 Activity 名的字符域。与文本输入同理：`am start -n pkg/act` 也要经过
# 设备端 sh，所以字符集必须收窄到"不含任何 shell 元字符"。
# 允许单段包名（`android` 这种系统包真实存在），但要求至少两个字符。
PACKAGE_PATTERN = r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*$"
ACTIVITY_PATTERN = r"^[A-Za-z0-9_.$]+$"


def launch_problem(package: str, activity: str | None) -> str | None:
    """这个启动目标合不合规？合规返回 None，否则返回原因。

    校验放在这里而不是只放在参数模型里：适配器层是最后一道门，它不认识
    Pydantic，也不该假设所有调用方都从工具参数进来。
    """
    if not re.fullmatch(PACKAGE_PATTERN, package):
        return (
            f"包名 {package!r} 不合法：只允许字母开头的字母/数字/下划线/点，"
            "如 com.android.settings。**不接受应用名**，也不接受含空格或符号的字符串"
        )
    if activity is not None and not re.fullmatch(ACTIVITY_PATTERN, activity):
        return (
            f"Activity 名 {activity!r} 不合法：只允许字母/数字/下划线/点/`$`，"
            "如 .Settings 或 com.android.settings.Settings"
        )
    return None


# deep link 的字符域。`am start -d <uri>` 同样要经过设备端 sh——而且 adb 客户端
# （Windows 的 list2cmdline）会改写 token 里的引号，"给 URI 包一层引号再传"
# 这条常规防线在 Windows 上不可靠。所以这里把防线做进字符集：
# **URI 的合法字符减去全部 shell 元字符**。代价是 `&`（query 参数分隔符）被禁——
# 带多个查询参数的 deep link 第一版不支持，报错信息里写明。
URI_SCHEME_PATTERN = r"^[a-zA-Z][a-zA-Z0-9+.\-]*$"
_URI_BODY_OK = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~:/?#%=,+@!()*"
)
URI_MAX_CHARS = 500


def uri_problem(uri: str) -> str | None:
    """这条 deep link URI 能不能安全地交给 `am start -d`？能就返回 None。"""
    if not uri:
        return "URI 为空：没有要打开的目标"
    if len(uri) > URI_MAX_CHARS:
        return f"URI 有 {len(uri)} 个字符，超过上限 {URI_MAX_CHARS}。请检查是否复制了多余内容"
    scheme, sep, rest = uri.partition("://")
    if not sep:
        return (
            f"URI {uri!r} 缺少 scheme：必须写成 scheme://路径 的形式"
            "（如 sf-express://send、taobao://item?id=1）"
        )
    if not re.fullmatch(URI_SCHEME_PATTERN, scheme):
        return f"URI 的 scheme {scheme!r} 不合法：只允许字母/数字/点/加号/连字符，且字母开头"
    if not rest:
        return f"URI {uri!r} 的 scheme 后面没有内容（如 {scheme}://send）"
    bad = sorted(set(rest) - _URI_BODY_OK)
    if bad:
        return (
            f"URI 里含有不允许的字符：{'、'.join(repr(c) for c in bad)}。"
            "这是安全边界：这些字符会被设备端 shell 解释。"
            "注意 `&`（多参数分隔符）目前不支持，带空格的参数请先做 URL 编码（空格 → %20）"
        )
    return None


def input_text_problem(text: str, *, unicode_ok: bool = False) -> str | None:
    """这段文本能不能输入？能就返回 None，不能就返回原因。

    只回答"能不能"，不负责转换：把空格换成 `%s` 是适配器的事，
    因为那是**执行方式**的细节，不是"这串字符合不合规"的判断。

    `unicode_ok=True` 表示设备端输入法能收非 ASCII（ADB Keyboard 之类），此时只查空与长度；
    默认 False 对应 `adb input text`，只吃 ASCII。
    """
    if text == "":
        return "输入文本为空：没有要输入的内容"
    if len(text) > TEXT_INPUT_MAX_CHARS:
        return (
            f"输入文本 {len(text)} 个字符，超过上限 {TEXT_INPUT_MAX_CHARS}。"
            "请拆成多次输入"
        )
    if unicode_ok:
        return None
    bad: list[str] = []
    for char in text:
        if char in TEXT_INPUT_SAFE_PUNCT:
            continue
        # `isascii()` 必须先判：Python 的 `isalnum()` 对中文也返回 True，
        # 单用它会把汉字当成"字母数字"放过去。
        if char.isascii() and char.isalnum():
            continue
        if char not in bad:
            bad.append(char)
    if not bad:
        return None
    shown = "、".join(repr(char) for char in bad[:5])
    more = f" 等 {len(bad)} 种" if len(bad) > 5 else ""
    return (
        f"输入文本含不支持的字符：{shown}{more}。"
        "当前只支持 ASCII 字母、数字、空格以及 `.,:@_-+=/`。"
        "中文等非 ASCII 文本需要设备端输入法（ADB Keyboard）的支持，本机没有接入，"
        "**不会**被静默丢弃或替换。"
        "**不要自己把中文换成英文或拼音**：改用别的词就是改了用户要做的事，"
        "遇到这种情况先停下来问用户，由用户决定怎么继续"
    )


class ContentMovement(BaseModel):
    """内容位移的**测量结果**，只陈述事实，不判断成败。

    为什么单独一个结构而不是塞进 `evidence` 字符串：这是"三轴分离"里的第二轴
    （Action Delivery / Content Movement / Task Achievement）。把它写成一句话，
    前端和日志就只能靠正则去猜；而模型最需要判断的恰恰是
    **"没动"与"测不出"**——两者都可能出现在 detail 里，但决策完全不同。
    """

    measurable: bool = Field(
        description="本次快照里是否有足够可匹配的节点（≥2）来测量位移。False 时下面几个字段无意义"
    )
    moved: bool = Field(default=False, description="测得的位移是否超过阈值（measurable 为 False 时恒为 False）")
    axis: Literal["x", "y"] | None = Field(default=None, description="手势的主轴：纵向滚动是 y，翻页是 x")
    px: int = Field(default=0, description="带符号的位移中位数（像素）；正值表示朝屏幕右/下")
    direction: Literal["up", "down", "left", "right"] | None = Field(
        default=None, description="内容移动的方向；None 表示测量不出来"
    )
    matched: int = Field(default=0, description="参与配对的可匹配节点数；<2 视为测不出")
    threshold_px: int = Field(
        default=0, description="本次判定用的位移阈值（视口 5%，不低于 24px）；回弹/重排的残位移就卡在这条线以下"
    )


class SwipeDelivery(BaseModel):
    """`store.swipe()` 的返回：只说"送达到没到、内容停没停"，不说成败。

    为什么不能让 `swipe()` 返回 `None`：手势结束后内容可能还在惯性滚动，
    而 capability 只拿到一个 `after` 快照，分辨不出"这是最终画面"还是"这是 fling 中途"。
    `stable=False` 时唯一正确的做法是**放弃结论**（verification=insufficient_evidence），
    而不是把中途快照当成最终状态——那会让位移量凭空变小或变大。
    """

    stable: bool = Field(description="连续两次 dump 内容一致（已静止）")
    waited_ms: int = Field(default=0, description="实际等待了多久")
    samples: int = Field(default=0, description="采了几次 dump")


class ActionSnapshot(BaseModel):
    """写操作的输出：动作后的真实快照 + 验证结论。

    `snapshot` 是**动作之后重新抓的**，不是命令回显。`verification` 让人和前端
    能区分"确认成功"与"执行了但没法确认"——两者都可能是 `MISMATCH`。
    """

    snapshot: MobileSnapshot
    verification: Verification
    evidence: str


class SwipeSnapshot(ActionSnapshot):
    """滑动的输出：在 `ActionSnapshot` 之上补两轴（M1 第二阶段）。

    `ActionSnapshot` 只有"快照 + 凭什么这么判"，对滑动不够：
    模型需要分开知道"内容停没停"（这份快照可不可信）与"内容到底动没动、动了多少"。
    tap/press_key 继续用 `ActionSnapshot`，不被迫背上这两个字段。
    """

    stable: bool = Field(description="抓 `snapshot` 时界面是否已静止；False 表示快照可能仍在动")
    movement: ContentMovement = Field(description="内容位移的测量结果")


# 定位结论。`confidence` 是这一层最重要的字段：它把"找到了"拆成三种，
# 因为"模型给了坐标"与"这个坐标确实是目标"是两件事（实测阴性对照里编出来的坐标
# 照样能过 hit_test）。
LocateConfidence = Literal["confirmed", "unverified", "mismatch"]


class LocateResult(BaseModel):
    """一次定位的结论：坐标 + 凭什么信它。"""

    description: str = Field(description="调用方给的目标描述")
    found: bool = Field(description="有没有给出可用坐标")
    source: Literal["tree", "vision"] | None = Field(
        default=None, description="tree=控件树文本匹配（没有调用视觉模型）；vision=看图定位"
    )
    x: int | None = None
    y: int | None = None
    bounds: tuple[int, int, int, int] | None = Field(
        default=None, description="命中节点的 bounds；视觉定位且落点无节点时为 None"
    )
    clickable: bool = Field(default=False, description="命中的节点本身是否可点")
    confidence: LocateConfidence | None = None
    landed_label: str | None = Field(
        default=None, description="落点控件上人眼看到的文字；用于核对是否就是目标"
    )
    parse_error: bool = Field(
        default=False, description="模型有输出但解析不出坐标（与「模型弃答」是两件事）"
    )
    screenshot: ScreenshotRef | None = Field(
        default=None, description="视觉定位时用的那张截图，供人复核"
    )
    raw: str | None = Field(default=None, description="模型原文（截断），解析失败时用来查原因")


class MobileError(Exception):
    """Mobile World 的可归因失败。

    与 `HomeError` 同样的用法：**分类放在抛出点**，因为只有适配器知道
    "设备离线"和"adb 参数写错了"的区别；capability 层只负责把它翻译成 `ActionResult`。
    """

    def __init__(self, status: ActionStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


__all__ = [
    "ACTIVITY_PATTERN",
    "PACKAGE_PATTERN",
    "TEXT_INPUT_MAX_CHARS",
    "TEXT_INPUT_SAFE_PUNCT",
    "URI_MAX_CHARS",
    "URI_SCHEME_PATTERN",
    "ActionSnapshot",
    "ConnectedDevice",
    "ConnectionKind",
    "ContentMovement",
    "DeviceInfo",
    "DeviceState",
    "ForegroundApp",
    "KeyName",
    "LocateConfidence",
    "LocateResult",
    "MobileError",
    "MobileSnapshot",
    "ScreenState",
    "ScreenshotRef",
    "SwipeDelivery",
    "SwipeSnapshot",
    "UiDump",
    "UiNode",
    "Verification",
    "VisualObservation",
    "input_text_problem",
    "launch_problem",
    "uri_problem",
]
