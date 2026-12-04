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

from typing import Protocol

from pydantic import BaseModel

from universal_agent.kernel.errors import ErrorCode
from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import (
    ActionResult,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.worlds.mobile.model import (
    DeviceInfo,
    MobileError,
    MobileSnapshot,
    ScreenshotRef,
    UiNode,
)

# 一次观察喂给模型的字符上限。节点数上限在适配器里（默认 60），
# 但"60 个节点每个 120 字"仍可能上万字，所以这里再加一道按字符的闸。
_MAX_CONTENT_CHARS = 3_600
_MAX_NODES_IN_TEXT = 40


class MobileStore(Protocol):
    """capability 层对手机世界的最低要求：三件事，全部只读。

    三个方法都是 async，因为它们**都真的在做 I/O**（adb 往返 100ms~3s）。
    这是与 HomeStore 最本质的区别：那里只有"动作"是 async，因为观察读的是缓存。
    """

    serial: str

    async def device_info(self) -> DeviceInfo: ...

    async def observe(self) -> MobileSnapshot: ...

    async def screenshot(self) -> ScreenshotRef: ...


class NoArgs(BaseModel):
    """只读工具不需要参数。空模型而不是 `BaseModel` 本身：后者生成的 schema 不能用。"""


def _failure(target: str, exc: MobileError) -> ToolOutcome:
    return ToolOutcome(
        content=f"{target}：{exc.message}",
        is_error=True,
        # 与世界层其它失败一致：对 Agent Loop 而言都是"这个动作没成"，
        # 细分在 action.status 里——那是给模型判断下一步用的。
        code=str(ErrorCode.TOOL_FAILED),
        action=ActionResult(status=exc.status, target=target, detail=exc.message),
    )


def _describe_device(info: DeviceInfo) -> str:
    lines = [f"serial={info.serial}"]
    lines.append(f"model={info.model or '未知'}")
    if info.android_version:
        lines.append(f"android={info.android_version}（SDK {info.sdk}）" if info.sdk else f"android={info.android_version}")
    else:
        lines.append("android=未知")
    resolution = info.resolution
    lines.append(f"resolution={resolution or '未知'}" + (f"（{info.density}dpi）" if info.density else ""))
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
    header = [
        f"设备：{info.model or '未知型号'}（Android {info.android_version or '未知'}，"
        f"{resolution}，{info.connection.value}，{info.state.value}）",
    ]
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
    used = sum(len(line) + 1 for line in lines)
    shown = 0
    for node in snapshot.nodes:
        if shown >= _MAX_NODES_IN_TEXT:
            break
        line = _describe_node(node)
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
        lines.append("（这一屏没有可读文本或可交互节点：可能是纯图形界面、视频、或锁屏）")
    return "\n".join(lines)


def build_mobile_tools(store: MobileStore, *, simulated: bool = False) -> list[ToolDefinition]:
    """造出 Mobile World 的 M0 capability。

    `simulated` 只影响描述文案：模型必须知道"这是假设备"，
    否则它会跟用户说"你的手机现在在设置页"，而真机可能根本没连。
    """
    note = "（当前连接的是模拟设备，数据是预设样本，不是真机）" if simulated else ""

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
            snapshot = await store.observe()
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

    return [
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
                "（含坐标）。这是「手机现在是什么样」的唯一入口。" + note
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
    ]


__all__ = ["MobileStore", "NoArgs", "build_mobile_tools"]
