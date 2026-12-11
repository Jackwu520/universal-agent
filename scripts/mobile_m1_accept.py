"""M1 真机验收：观察桌面 → 点图标 → 确认打开 → 返回 → 确认离开。不经过 Agent。

用法::

    set UA_MOBILE_SERIAL=6HJ4C19925002902
    set UA_MOBILE_ADB_PATH=E:/industry-agent/.iot/android/platform-tools/adb.exe
    .venv/Scripts/python.exe scripts/mobile_m1_accept.py            # 默认目标：设置
    .venv/Scripts/python.exe scripts/mobile_m1_accept.py 浏览器      # 换成别的图标

为什么要单独一个脚本：Agent 跑通只说明"整条链路通"，出问题时无法区分是适配器、
验证逻辑还是模型的坐标算错了。这个脚本把范围缩到"手机 + 验证逻辑"，坐标从
`mobile_observe` 的 bounds 现算，不硬编码。

退出码：0 成功；2 锁屏；3 屏幕上找不到目标；1 其它失败。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.worlds.mobile.providers.adb import AdbMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import MobileSnapshot
from universal_agent.extensions.worlds.mobile.services.caps import (
    KeyArgs,
    NoArgs,
    TapArgs,
    build_mobile_tools,
)
from universal_agent.platform.configuration.config import Settings


def _snapshot(outcome: object) -> MobileSnapshot | None:
    value = getattr(outcome, "value", None)
    if not isinstance(value, dict):
        return None
    # mobile_observe 的 value 就是快照；写操作的 value 是 {snapshot, verification}
    raw = value.get("snapshot", value)
    if not isinstance(raw, dict) or "device" not in raw:
        return None
    return MobileSnapshot.model_validate(raw)


def _report(label: str, outcome: object) -> str | None:
    action = getattr(outcome, "action", None)
    if action is None:
        print(f"{label}：无 action（不是写操作）")
        return None
    observed = action.observed or {}
    print(
        f"{label}：status={action.status.value} verification={observed.get('verification')} "
        f"foreground={observed.get('foreground')}"
    )
    return str(observed.get("verification"))


async def main(target: str) -> int:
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
    ctx = ToolContext(session_id="m1-accept", turn=0, step=1)

    async def call(name: str, args: object) -> object:
        return await tools[name].handler(ctx, args)

    print("== 1. 观察当前屏幕 ==")
    snap = _snapshot(await call("mobile_observe", NoArgs()))
    if snap is None or snap.foreground is None:
        print("拿不到快照")
        return 1
    texts = [node.text for node in snap.nodes if node.text]
    print(f"前台={snap.foreground.component} 节点={len(snap.nodes)}")
    if any("解锁" in text for text in texts):
        print("设备锁屏：请先在手机上解锁并保持亮屏")
        return 2

    node = next((item for item in snap.nodes if item.text.strip() == target and item.clickable), None)
    if node is None or node.bounds is None:
        print(f"当前屏幕没有可点的「{target}」。可见的可点节点：")
        for item in snap.nodes:
            if item.clickable and (item.text or item.desc):
                print(f"  [{item.index}] {item.label()!r} {item.bounds}")
        return 3

    x1, y1, x2, y2 = node.bounds
    x, y = (x1 + x2) // 2, (y1 + y2) // 2
    print(f"目标「{node.label()}」bounds={node.bounds} → 中心 ({x}, {y})")
    before_shot = await call("mobile_screenshot", NoArgs())
    print("  截图：", before_shot.value.get("path") if isinstance(before_shot.value, dict) else "?")

    print("\n== 2. 点击 ==")
    tap = await call("mobile_tap", TapArgs(x=x, y=y))
    _report("mobile_tap", tap)
    print("   ", str(getattr(tap, "content", "")).splitlines()[1])

    print("\n== 3. 重新观察（确认真打开了） ==")
    snap2 = _snapshot(await call("mobile_observe", NoArgs()))
    fg2 = snap2.foreground.component if snap2 and snap2.foreground else None
    print(f"前台={fg2}")
    await call("mobile_screenshot", NoArgs())

    print("\n== 4. 返回 ==")
    back = await call("mobile_press_key", KeyArgs(key="back"))
    _report("mobile_press_key(back)", back)

    print("\n== 5. 再观察 ==")
    snap3 = _snapshot(await call("mobile_observe", NoArgs()))
    fg3 = snap3.foreground.component if snap3 and snap3.foreground else None
    print(f"前台={fg3}")
    await call("mobile_screenshot", NoArgs())

    component = await store.home_component()
    home_pkg = component.split("/", 1)[0] if component else None
    left_target = bool(fg2 and fg3 and fg2 != fg3)
    print("\n== 结论 ==")
    print(f"点击后界面变化: {left_target} | 返回后界面: {fg3} | 桌面包: {home_pkg}")
    failed = getattr(tap, "is_error", True) or getattr(back, "is_error", True)
    return 0 if (not failed and left_target) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "设置")))
