"""Mobile capability 的契约测试：用 `FakeMobileStore` 覆盖每一条失败分支。

守的是三件在真机上很难复现的事：

1. **不可达与超时是两种不同的下一步**（去插线 vs 等一会儿），不能被折叠成"失败了"；
2. **截图只给引用**，工具输出必须明说"图没给模型"，否则模型会描述一个它没看过的屏幕；
3. **观察文本有上限**，一屏 300 个节点的界面不能把上下文撑爆。

这些全部是离线测试。它证明的是"capability 层的行为对"，**不证明真机能跑**——
后者只能由 `test_mobile_adb.py` + 插上真机的人工验收给出。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import ActionStatus, ToolContext, ToolDefinition, ToolOutcome
from universal_agent.worlds.mobile.attachments import AttachmentStore
from universal_agent.worlds.mobile.caps import NoArgs, build_mobile_tools
from universal_agent.worlds.mobile.fake import FakeMobileStore
from universal_agent.worlds.mobile.model import (
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
    ScreenshotRef,
    UiNode,
)


def _tools(store: FakeMobileStore | None = None, tmp_path: Path | None = None) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    attachments = AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path) if tmp_path else None
    fake = store or FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(fake, simulated=True)
    return {tool.name: tool for tool in tools}, fake


async def _call(tool: ToolDefinition) -> ToolOutcome:
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), NoArgs())


def test_tools_are_read_only_and_scoped_to_mobile_world() -> None:
    tools, _ = _tools()
    assert set(tools) == {"mobile_device_info", "mobile_observe", "mobile_screenshot"}
    for tool in tools.values():
        # M0 没有任何写操作：三个工具都必须是 READ，否则会平白触发审批弹窗。
        assert tool.danger is DangerLevel.READ
        assert tool.world == "mobile"


async def test_device_info_reports_model_resolution_and_connection() -> None:
    tools, _ = _tools()
    outcome = await _call(tools["mobile_device_info"])

    assert outcome.is_error is False
    assert "model=Pixel 7（模拟）" in outcome.content
    assert "resolution=1080x2400" in outcome.content
    assert "connection=usb" in outcome.content
    assert "state=device" in outcome.content
    # 假设备必须自曝身份，否则模型会对着样本数据描述用户的真手机。
    assert "模拟设备" in outcome.content
    assert DeviceInfo.model_validate(outcome.value).serial == "FAKE00000001"


async def test_observe_reports_foreground_and_nodes_with_bounds() -> None:
    tools, _ = _tools()
    outcome = await _call(tools["mobile_observe"])

    assert "前台：com.android.settings/.Settings" in outcome.content
    assert "WLAN" in outcome.content
    assert "(760,520)-(1020,610)" in outcome.content
    assert "可点" in outcome.content
    assert "原始 143 个节点" in outcome.content
    snapshot = MobileSnapshot.model_validate(outcome.value)
    assert snapshot.foreground is not None
    assert snapshot.nodes[0].index == 0


async def test_observe_says_unknown_when_foreground_cannot_be_detected() -> None:
    tools, fake = _tools()
    fake.set_screen(foreground=None, nodes=[UiNode(index=0, text="锁屏")])
    outcome = await _call(tools["mobile_observe"])
    assert "前台：未知" in outcome.content
    assert "锁屏" in outcome.content


async def test_observe_marks_empty_screen_explicitly() -> None:
    tools, fake = _tools()
    fake.set_screen(foreground=ForegroundApp(package="com.netflix.mediaclient", activity=".Main"), nodes=[])
    outcome = await _call(tools["mobile_observe"])
    assert "没有可读文本或可交互节点" in outcome.content


async def test_observe_text_is_capped_for_huge_screens() -> None:
    """300 个节点的界面必须只说前 40 个，并明确告诉模型"截断了"。"""
    tools, fake = _tools()
    nodes = [UiNode(index=i, text=f"项目{i}", bounds=(0, i, 100, i + 8)) for i in range(300)]
    fake.set_screen(foreground=ForegroundApp(package="com.tencent.mm", activity=".ui.LauncherUI"), nodes=nodes)
    outcome = await _call(tools["mobile_observe"])

    assert outcome.content.count("「项目") == 40
    assert "已截断" in outcome.content
    assert len(outcome.content) < 4_000


async def test_offline_device_returns_unreachable_not_failure() -> None:
    tools, fake = _tools()
    fake.set_offline()
    outcome = await _call(tools["mobile_observe"])

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.UNREACHABLE
    assert "FAKE00000001" in outcome.content


async def test_timeout_is_distinguished_from_unreachable() -> None:
    tools, fake = _tools()
    fake.set_timeout()
    outcome = await _call(tools["mobile_screenshot"])

    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.TIMEOUT


async def test_screenshot_saves_file_and_returns_reference_only(tmp_path: Path) -> None:
    tools, fake = _tools(tmp_path=tmp_path)
    outcome = await _call(tools["mobile_screenshot"])

    ref = ScreenshotRef.model_validate(outcome.value)
    assert ref.width == 1080
    assert ref.height == 2400
    assert not Path(ref.path).is_absolute()
    assert Path(ref.path).parent.name == "attachments"
    saved = tmp_path / ref.path
    assert saved.is_file()
    assert saved.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # 关键：不能让模型以为自己看到了画面。
    assert "没有" in outcome.content and "发送给模型" in outcome.content
    assert fake.calls == ["screenshot"]


async def test_screenshot_is_content_addressed(tmp_path: Path) -> None:
    """同样的画面保存两次应该指向同一个文件，而不是把磁盘塞满。"""
    store = FakeMobileStore(attachments=AttachmentStore(tmp_path / "a", workspace_root=tmp_path))
    tools = {tool.name: tool for tool in build_mobile_tools(store)}
    first = ScreenshotRef.model_validate((await _call(tools["mobile_screenshot"])).value)
    second = ScreenshotRef.model_validate((await _call(tools["mobile_screenshot"])).value)

    assert first.path == second.path
    assert first.sha256 == second.sha256
    assert len(list((tmp_path / "a").iterdir())) == 1


@pytest.mark.parametrize("fault", ["offline", "timeout"])
async def test_every_tool_maps_faults_consistently(fault: str) -> None:
    tools, fake = _tools()
    if fault == "offline":
        fake.set_offline()
    else:
        fake.set_timeout()
    outcomes = [await _call(tool) for tool in tools.values()]
    assert all(item.is_error for item in outcomes)
    assert all(item.action is not None and not item.action.ok for item in outcomes)
