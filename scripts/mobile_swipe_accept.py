"""M1 第二阶段真机验收：滑动。不经过 Agent，坐标全部从 `mobile_observe` 的 bounds 现算。

用法::

    set UA_MOBILE_SERIAL=6HJ4C19925002902
    set UA_MOBILE_ADB_PATH=E:/industry-agent/.iot/android/platform-tools/adb.exe
    .venv/Scripts/python.exe scripts/mobile_swipe_accept.py

为什么要单独一个脚本：Agent 跑通只说明"整条链路通"，出问题时无法区分是适配器、
判定树，还是模型的坐标算错了。这个脚本把范围缩到"手机 + 判定树"。

输出分三类**分开记**（与报告口径一致）：
    MEASURED   —— 自动测到了位移
    UNMEASURED —— 命令送达但测不出（图片网格等），用截图人工确认
    REJECTED   —— 服务端拒绝（几何/手势带）或设备不可达/超时

退出码：0 全部符合预期；1 有不符合预期的项（不掩盖，报告照抄）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.worlds.mobile.providers.adb import AdbMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import MobileSnapshot
from universal_agent.extensions.worlds.mobile.services.caps import (
    KeyArgs,
    NoArgs,
    SwipeArgs,
    TapArgs,
    build_mobile_tools,
)
from universal_agent.platform.configuration.config import Settings

GALLERY_HINTS = ("图库", "相册", "照片", "Gallery", "Photos", "gallery")


@dataclass
class Record:
    step: str
    action: str
    status: str
    verification: str
    detail: str
    category: str  # MEASURED / UNMEASURED / REJECTED
    extra: dict = field(default_factory=dict)


RESULTS: list[Record] = []


def _value(outcome: object) -> dict:
    value = getattr(outcome, "value", None)
    return value if isinstance(value, dict) else {}


def _snapshot(outcome: object) -> MobileSnapshot | None:
    value = _value(outcome)
    raw = value.get("snapshot", value)
    if not isinstance(raw, dict) or "device" not in raw:
        return None
    return MobileSnapshot.model_validate(raw)


def _classify(verification: str, movement: dict) -> str:
    if verification in {"no_movement", "insufficient_evidence"}:
        return "UNMEASURED"
    if verification in {"confirmed", "reached", "already_satisfied", "inert_target"}:
        return "MEASURED"
    return "REJECTED"


def record(step: str, action: object, outcome: object) -> Record:
    action_result = getattr(outcome, "action", None)
    status = action_result.status.value if action_result is not None else "none"
    value = _value(outcome)
    verification = str(value.get("verification", "-"))
    movement = value.get("movement") or {}
    detail = (getattr(action_result, "detail", None) or "").replace("\n", " ")
    category = _classify(verification, movement) if action_result is not None else "REJECTED"
    if action_result is not None and status in {"failed", "unreachable", "timeout"}:
        category = "REJECTED"
    item = Record(
        step=step,
        action=action,
        status=status,
        verification=verification,
        detail=detail,
        category=category,
        extra={
            "measurable": movement.get("measurable"),
            "moved": movement.get("moved"),
            "px": movement.get("px"),
            "direction": movement.get("direction"),
            "matched": movement.get("matched"),
            "stable": value.get("stable"),
        },
    )
    RESULTS.append(item)
    px = movement.get("px")
    print(
        f"[{category:10}] {step:22} {action:34} status={status:10} "
        f"verification={verification:20} px={px} dir={movement.get('direction')} "
        f"measurable={movement.get('measurable')} stable={value.get('stable')}"
    )
    if detail:
        print(f"{'':13}└─ {detail[:150]}")
    return item


def find_scrollable(snapshot: MobileSnapshot | None) -> tuple[int, int, int, int] | None:
    best: tuple[int, int, int, int] | None = None
    best_area = 0
    if snapshot is None:
        return None
    for node in snapshot.nodes:
        if not node.scrollable or node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if area > best_area:
            best, best_area = node.bounds, area
    return best


def inside(bounds: tuple[int, int, int, int], fx: float, fy: float) -> tuple[int, int]:
    x1, y1, x2, y2 = bounds
    return int(x1 + (x2 - x1) * fx), int(y1 + (y2 - y1) * fy)


async def main() -> int:
    settings = Settings.load()
    if not settings.mobile_serial:
        print("缺少 UA_MOBILE_SERIAL")
        return 1

    store = AdbMobileStore(
        settings.mobile_serial,
        adb_path=settings.mobile_adb_path,
        timeout_s=settings.mobile_adb_timeout_s,
        attachments=AttachmentStore(settings.attachments_dir, workspace_root=settings.workspace),
    )
    tools = {tool.name: tool for tool in build_mobile_tools(store)}
    ctx = ToolContext(session_id="swipe-accept", turn=0, step=1)

    async def call(name: str, args: object) -> object:
        return await tools[name].handler(ctx, args)

    # —— 0. 准备：回桌面，确认设备与分辨率 ——
    info = await store.device_info()
    print(f"设备：{info.model} Android {info.android_version} {info.resolution} density={info.density}")
    await call("mobile_press_key", KeyArgs(key="home"))
    home = _snapshot(await call("mobile_observe", NoArgs()))
    if home is None or home.foreground is None:
        print("拿不到快照（可能锁屏），先解锁")
        return 1
    width = home.device.width or info.width or 1080
    height = home.device.height or info.height or 2340
    print(f"屏幕 {width}x{height} 前台 {home.foreground.component}")

    # —— 1. 桌面横向翻页（不看 scrollable，测"整屏替换"） ——
    horizontal = SwipeArgs(
        start_x=int(width * 0.78), start_y=int(height * 0.5),
        end_x=int(width * 0.22), end_y=int(height * 0.5), duration_ms=300,
    )
    record("6 桌面横划", "launcher page turn", await call("mobile_swipe", horizontal))
    await call("mobile_press_key", KeyArgs(key="home"))

    # —— 2. 进入设置，找可滚动容器 ——
    home = _snapshot(await call("mobile_observe", NoArgs()))
    target = None
    if home is not None:
        target = next(
            (node for node in home.nodes if node.text.strip() == "设置" and node.clickable),
            None,
        )
    if target is None or target.bounds is None:
        print("桌面上找不到「设置」图标，跳过列表相关步骤")
        return 1
    x1, y1, x2, y2 = target.bounds
    record("0 进入设置", "tap 设置", await call("mobile_tap", TapArgs(x=(x1 + x2) // 2, y=(y1 + y2) // 2)))

    snapshot = _snapshot(await call("mobile_observe", NoArgs()))
    container = find_scrollable(snapshot)
    if container is None:
        print("!! 设置页 UI 树里没有 scrollable 节点（R5 降级），改用屏幕中部区域并记录")
        container = (0, int(height * 0.2), width, int(height * 0.8))
    else:
        print(f"可滚动容器 bounds={container}")

    start = inside(container, 0.5, 0.78)
    end = inside(container, 0.5, 0.28)

    # 先把列表划回顶部：设置页会记住上次的滚动位置，不先归位的话
    # "第一步向上滑"可能一上手就在边界，测出来是 0 位移，被误当成失败。
    for index in range(3):
        record(
            f"0.{index + 1} 回顶部",
            "swipe down to top",
            await call(
                "mobile_swipe",
                SwipeArgs(start_x=end[0], start_y=end[1], end_x=start[0], end_y=start[1], duration_ms=500),
            ),
        )

    # —— 3. 向上滑（300ms）与向上滑（600ms），比较惯性 ——
    up_300 = SwipeArgs(start_x=start[0], start_y=start[1], end_x=end[0], end_y=end[1], duration_ms=300)
    record("1 设置向上滑300", "swipe up 300ms", await call("mobile_swipe", up_300))
    up_600 = SwipeArgs(
        start_x=start[0], start_y=start[1], end_x=end[0], end_y=end[1], duration_ms=600
    )
    record("2 设置向上滑600", "swipe up 600ms", await call("mobile_swipe", up_600))

    # —— 4. 向下滑（方向符号验收） ——
    down = SwipeArgs(start_x=end[0], start_y=end[1], end_x=start[0], end_y=start[1], duration_ms=300)
    record("3 设置向下滑", "swipe down 300ms", await call("mobile_swipe", down))

    # —— 5. 一直滑到底，再滑一次（边界语义） ——
    still = 0
    for attempt in range(8):
        outcome = await call("mobile_swipe", up_300)
        item = record(f"4.1 向上滑#{attempt + 1}", "swipe up to bottom", outcome)
        still = still + 1 if item.verification in {"no_movement", "insufficient_evidence"} else 0
        if still >= 2:
            break
    bottom = await call("mobile_swipe", up_300)
    record("4.2 到底再滑", "swipe up at bottom", bottom)
    bottom_again = await call("mobile_swipe", up_300)
    record("4.3 到底再滑(2)", "swipe up at bottom again", bottom_again)

    # —— 6. 系统手势带拒绝（顶部 / 底部 / 左边缘） ——
    for label, args in (
        ("7.1 顶部手势带", SwipeArgs(start_x=int(width * 0.5), start_y=6, end_x=int(width * 0.5), end_y=int(height * 0.5))),
        ("7.2 底部手势带", SwipeArgs(start_x=int(width * 0.5), start_y=height - 6, end_x=int(width * 0.5), end_y=int(height * 0.5))),
        ("7.3 左边缘", SwipeArgs(start_x=6, start_y=int(height * 0.5), end_x=int(width * 0.5), end_y=int(height * 0.5))),
    ):
        record(label, "gesture zone reject", await call("mobile_swipe", args))

    # —— 7. 相册/图库：UI 树可能缺乏节点的页面 ——
    await call("mobile_press_key", KeyArgs(key="home"))
    home = _snapshot(await call("mobile_observe", NoArgs()))
    icon = None
    if home is not None:
        icon = next(
            (
                node
                for node in home.nodes
                if node.clickable
                and node.bounds is not None
                and any(hint in (node.text + node.desc) for hint in GALLERY_HINTS)
            ),
            None,
        )
    if icon is None or icon.bounds is None:
        print("[SKIP      ] 8 图片网格：桌面上没找到图库/相册图标")
    else:
        ix1, iy1, ix2, iy2 = icon.bounds
        await call("mobile_tap", TapArgs(x=(ix1 + ix2) // 2, y=(iy1 + iy2) // 2))
        grid = _snapshot(await call("mobile_observe", NoArgs()))
        texts = [node.text for node in grid.nodes if node.text] if grid is not None else []
        print(f"图库前台={grid.foreground.component if grid and grid.foreground else '?'} 文本节点={len(texts)} {texts[:5]}")
        shot = await call("mobile_screenshot", NoArgs())
        shot_path = _value(shot).get("path")
        grid_container = find_scrollable(grid)
        print(f"{'':13}└─ 图库可滚动容器={grid_container}")
        area = grid_container or (0, int(height * 0.2), width, int(height * 0.8))
        g_start = inside(area, 0.5, 0.8)
        g_end = inside(area, 0.5, 0.3)
        item = record(
            "8 相册网格滑动",
            "swipe in image grid",
            await call(
                "mobile_swipe",
                SwipeArgs(start_x=g_start[0], start_y=g_start[1], end_x=g_end[0], end_y=g_end[1]),
            ),
        )
        item.extra["screenshot"] = shot_path
        shot_after = await call("mobile_screenshot", NoArgs())
        item.extra["screenshot_after"] = _value(shot_after).get("path")
        print(f"{'':13}└─ 人工核对截图：{shot_path} → {item.extra['screenshot_after']}")

    # —— 8. 断连：用不存在的 serial（真拔线做不到，脚本不碰数据线） ——
    ghost = AdbMobileStore(
        "GHOST00000000",
        adb_path=settings.mobile_adb_path,
        timeout_s=5.0,
        attachments=AttachmentStore(settings.attachments_dir, workspace_root=settings.workspace),
    )
    ghost_tools = {tool.name: tool for tool in build_mobile_tools(ghost)}
    record(
        "9 不存在设备",
        "swipe on absent serial",
        await ghost_tools["mobile_swipe"].handler(
            ctx, SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
        ),
    )

    # —— 9. 超时：把超时压到 10ms，强制走 `_run` 的 TIMEOUT 分支 ——
    hasty = AdbMobileStore(
        settings.mobile_serial,
        adb_path=settings.mobile_adb_path,
        timeout_s=0.01,
        attachments=AttachmentStore(settings.attachments_dir, workspace_root=settings.workspace),
    )
    hasty_tools = {tool.name: tool for tool in build_mobile_tools(hasty)}
    record(
        "10 强制超时",
        "swipe with 10ms timeout",
        await hasty_tools["mobile_swipe"].handler(
            ctx, SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
        ),
    )

    # —— 10. 回归：M1 第一阶段的 home 仍然可用 ——
    await call("mobile_press_key", KeyArgs(key="home"))
    regress = await call("mobile_press_key", KeyArgs(key="home"))
    record("11 回归 home", "press home", regress)

    # —— 汇总 ——
    print("\n== 汇总（三类分开记，不互相折算） ==")
    for category in ("MEASURED", "UNMEASURED", "REJECTED"):
        items = [item for item in RESULTS if item.category == category]
        print(f"{category:10} {len(items):2} 项：" + "；".join(f"{i.step}={i.verification}" for i in items))

    out = Path(".ua/mobile-swipe-accept.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    # 收尾写一个小 JSON：真机验收脚本，跑完就退出，不值得为它开线程池
    out.write_text(  # noqa: ASYNC240
        json.dumps([item.__dict__ for item in RESULTS], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n明细已写入 {out}")

    # 判据：方向必须对、边界不能报成功、手势带必须被拒
    problems: list[str] = []
    for item in RESULTS:
        if item.step.startswith("1 ") and item.verification != "confirmed":
            problems.append(f"向上滑没有 confirmed：{item.verification} {item.detail[:60]}")
        if item.step.startswith("3 ") and item.extra.get("direction") not in (None, "down"):
            problems.append(f"向下滑方向不对：{item.extra.get('direction')}")
        if item.step.startswith("4.2") and item.verification in {"confirmed", "reached"}:
            problems.append("到底后仍然报成功")
        if item.step.startswith("7.") and item.status != "failed":
            problems.append(f"手势带未拦截：{item.step} status={item.status}")
        if item.step.startswith("9 ") and item.status != "unreachable":
            problems.append(f"不存在设备未报 unreachable：{item.status}")
        if item.step.startswith("10") and item.status != "timeout":
            problems.append(f"强制超时未报 timeout：{item.status}")
    if problems:
        print("\n!! 不符合预期的项：")
        for problem in problems:
            print("  -", problem)
        return 1
    print("\n全部判据通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
