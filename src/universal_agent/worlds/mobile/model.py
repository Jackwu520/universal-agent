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

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from universal_agent.tools.types import ActionStatus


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
    width: int | None = None
    height: int | None = None
    density: int | None = None
    connection: ConnectionKind = ConnectionKind.UNKNOWN
    state: DeviceState = DeviceState.UNKNOWN
    battery: int | None = None

    @property
    def resolution(self) -> str | None:
        if self.width is None or self.height is None:
            return None
        return f"{self.width}x{self.height}"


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
    bounds: tuple[int, int, int, int] | None = Field(
        default=None, description="(x1, y1, x2, y2)，屏幕像素坐标"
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


class MobileSnapshot(BaseModel):
    """一次完整的现场观察：设备 + 前台 + 屏幕上的节点。

    这里**没有 revision**，与 `HomeSnapshot` 的区别是本质的：Home 的状态由设备推送维护，
    可以给"变了几次"计数；手机的屏幕没有推送，每次都是现场抓的一份新样本，
    两次观察之间发生的变化无人知晓。冒充一个 revision 只会让模型误以为它能增量对比。
    """

    device: DeviceInfo
    foreground: ForegroundApp | None = None
    nodes: list[UiNode] = Field(default_factory=list)
    total_nodes: int = 0
    truncated: bool = False
    captured_at: float = Field(default=0.0, description="抓取时刻（epoch 秒）")


class ScreenshotRef(BaseModel):
    """截图的**引用**，不是截图本身。

    截图默认不进模型上下文（一张 1080p 截图编码后动辄上万 token，而 M0 要做的
    只是"确认屏幕能抓到"）。所以工具返回这个引用：文件在哪、多大、什么尺寸、校验和。
    要看内容的时候再由人或后续的 VLM 步骤按路径取。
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
]

KeyName = Literal["back", "home"]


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
    "ActionSnapshot",
    "ConnectionKind",
    "ContentMovement",
    "DeviceInfo",
    "DeviceState",
    "ForegroundApp",
    "KeyName",
    "MobileError",
    "MobileSnapshot",
    "ScreenshotRef",
    "SwipeDelivery",
    "SwipeSnapshot",
    "UiDump",
    "UiNode",
    "Verification",
]
