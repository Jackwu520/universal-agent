"""插上手机后的一条命令自检：不经过 Agent，直接问适配器三个只读问题。

它的用途很具体：**真机验收时不用起 Agent、不用起前端**。
Agent 跑通只能说明"整条链路通"，出问题时无法判断是适配器还是工具层的错；
这个脚本把范围缩到"adb 到手机"这一段。

用法::

    set UA_MOBILE_SERIAL=R5CT30XXXXX
    set UA_MOBILE_ADB_PATH=E:/platform-tools/adb.exe
    .venv/Scripts/python.exe scripts/mobile_probe.py

退出码 0 = 三项都成功；1 = 有一项失败（会打印 status 与原因）。
无线调试（`adb connect 192.168.1.23:5555` 之后）把 serial 换成那个 IP:端口 即可，
适配器不区分两者。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.extensions.worlds.mobile.providers.adb import AdbMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import MobileError
from universal_agent.platform.configuration.config import Settings


def main() -> int:
    settings = Settings.load()
    if not settings.mobile_serial:
        print("缺少 UA_MOBILE_SERIAL（如 R5CT30XXXXX 或 192.168.1.23:5555）")
        return 2

    store = AdbMobileStore(
        settings.mobile_serial,
        adb_path=settings.mobile_adb_path,
        timeout_s=settings.mobile_adb_timeout_s,
        attachments=AttachmentStore(
            settings.attachments_dir, workspace_root=settings.workspace
        ),
    )

    async def run() -> int:
        failures = 0
        try:
            info = await store.device_info()
            print("[1/3] device_info")
            print(f"      serial={info.serial} model={info.model} android={info.android_version}")
            print(f"      resolution={info.resolution} connection={info.connection.value}")
        except (MobileError, ConfigError) as exc:
            failures += 1
            print(f"[1/3] device_info 失败：{getattr(exc, 'status', 'config')} {exc}")

        try:
            snapshot = await store.observe()
            print("[2/3] observe")
            print(f"      前台={snapshot.foreground.component if snapshot.foreground else '未知'}")
            print(f"      节点 {len(snapshot.nodes)}/{snapshot.total_nodes}"
                  f"{'（已截断）' if snapshot.truncated else ''}")
            for node in snapshot.nodes[:5]:
                print(f"      [{node.index}] {node.label()}")
        except (MobileError, ConfigError) as exc:
            failures += 1
            print(f"[2/3] observe 失败：{getattr(exc, 'status', 'config')} {exc}")

        try:
            ref = await store.screenshot()
            print("[3/3] screenshot")
            print(f"      {ref.path} {ref.width}x{ref.height} {ref.human_size} sha256={ref.sha256[:16]}…")
            target = settings.workspace / ref.path
            print(f"      文件存在：{target.is_file()}")
        except (MobileError, ConfigError) as exc:
            failures += 1
            print(f"[3/3] screenshot 失败：{getattr(exc, 'status', 'config')} {exc}")

        return 0 if failures == 0 else 1

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
