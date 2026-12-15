"""`input_text` 与 `launch_app` 的判定 + capability 契约测试。

这两个能力是 Mobile World 里**唯一没有现成外部实现可抄**的写动作：

- `input_text`：`adb shell input text` 只吃 ASCII；设备端默认输入法是 ADB Keyboard 时
  改走广播，中文原样提交。所以判定的重点不是"字符进去了没有"，而是**"没进去时要分清
  是没焦点、测不出、还是真失败"**。
- `launch_app`：`am start` / `monkey` 在失败时退出码常常是 0，只有 stdout 说实话。
  所以判定的重点是**前台包名**，而不是命令有没有报错。

全部离线。它证明判定树与错误分类对，**不证明真机能输入/能启动**——后者只能插线验。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources import apps as mobile_apps
from universal_agent.extensions.worlds.mobile.resources.model import (
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
    UiNode,
)
from universal_agent.extensions.worlds.mobile.services.caps import (
    LaunchArgs,
    ListAppsArgs,
    NoArgs,
    TextArgs,
    build_mobile_tools,
)
from universal_agent.extensions.worlds.mobile.services.verify import (
    text_occurrences,
    verify_launch,
    verify_text,
)
from universal_agent.security.policy.permission import (
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)

DEVICE = DeviceInfo(serial="TEST", model="Fake", width=1080, height=2400)
SETTINGS = ForegroundApp(package="com.android.settings", activity=".Settings")
LAUNCHER = ForegroundApp(package="com.huawei.android.launcher", activity=".Home")
OTHER = ForegroundApp(package="com.tencent.mm", activity=".ui.LauncherUI")


def snap(foreground: ForegroundApp | None, *nodes: UiNode) -> MobileSnapshot:
    return MobileSnapshot(
        device=DEVICE, foreground=foreground, nodes=list(nodes), total_nodes=len(nodes)
    )


def text_node(text: str, *, desc: str = "") -> UiNode:
    return UiNode(index=0, text=text, desc=desc, class_name="android.widget.EditText")


def button(text: str) -> UiNode:
    return UiNode(index=0, text=text, clickable=True, bounds=(0, 0, 200, 100))


# —— text_occurrences ——


def test_text_occurrences_counts_repeats_not_just_presence() -> None:
    """往已有 abc 的框里再输入 abc，结果里"有 abc"依然成立——只能靠次数分辨。"""
    assert text_occurrences(snap(SETTINGS, text_node("abc")), "abc") == 1
    assert text_occurrences(snap(SETTINGS, text_node("abcabc")), "abc") == 2


def test_text_occurrences_looks_at_desc_too() -> None:
    """图标类控件的文字常在 content-desc 里，漏掉它就等于漏掉一半屏幕。"""
    assert text_occurrences(snap(SETTINGS, text_node("", desc="发送")), "发送") == 1


def test_text_occurrences_ignores_resource_id_and_class_name() -> None:
    """控件身份不是界面文字：拿目标串去匹配 id / class 会凭空制造命中。"""
    node = UiNode(index=0, text="", resource_id="com.example:id/hello", class_name="hello.Widget")
    assert text_occurrences(snap(SETTINGS, node), "hello") == 0


def test_text_occurrences_of_empty_needle_is_zero() -> None:
    assert text_occurrences(snap(SETTINGS, text_node("abc")), "") == 0


# —— verify_text ——


def test_text_appearing_is_confirmed() -> None:
    verdict = verify_text(
        snap(SETTINGS, text_node("")), snap(SETTINGS, text_node("hello")), "hello"
    )

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "text_appeared"


def test_text_repeated_into_existing_content_is_still_confirmed() -> None:
    verdict = verify_text(
        snap(SETTINGS, text_node("abc")), snap(SETTINGS, text_node("abcabc")), "abc"
    )

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"


def test_text_already_on_screen_without_count_change_is_insufficient() -> None:
    """前后都在、次数没变：分不清"这次输进去了"与"那只是页面上的同名文字"。"""
    before = snap(SETTINGS, text_node("搜索"), text_node("搜索设置"))
    verdict = verify_text(before, before, "搜索")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "text_pre_existing"


def test_text_missing_although_screen_changed_is_insufficient() -> None:
    """软键盘弹出也会让界面变化：那既不能算输入成功，也不能算输入失败。"""
    verdict = verify_text(
        snap(SETTINGS, text_node("")),
        snap(SETTINGS, text_node(""), button("键盘")),
        "hello",
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "screen_changed_text_missing"


def test_text_missing_with_no_change_is_no_effect_and_points_at_focus() -> None:
    verdict = verify_text(snap(LAUNCHER, button("设置")), snap(LAUNCHER, button("设置")), "hello")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_effect"
    assert "焦点" in verdict.detail


def test_truncated_snapshot_gives_up_instead_of_claiming_failure() -> None:
    """节点被截断时目标可能落在没列出来的部分：这是"测不出"，不是"没输入"。"""
    after = MobileSnapshot(
        device=DEVICE,
        foreground=SETTINGS,
        nodes=[text_node("")],
        total_nodes=500,
        truncated=True,
    )

    verdict = verify_text(snap(SETTINGS, text_node("")), after, "hello")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient_evidence"
    assert verdict.evidence == "snapshot_truncated"


# —— verify_launch ——

TARGET = ForegroundApp(package="com.android.settings", activity=".Settings")


def test_launch_reaching_target_package_is_reached() -> None:
    verdict = verify_launch(snap(LAUNCHER), snap(TARGET), TARGET.package)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "reached"
    assert verdict.evidence == "launch_reached"


def test_launch_when_already_in_target_is_already_satisfied() -> None:
    verdict = verify_launch(snap(TARGET), snap(TARGET), TARGET.package)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "already_satisfied"


def test_launch_landing_on_another_app_is_unexpected_screen() -> None:
    verdict = verify_launch(snap(LAUNCHER), snap(OTHER), TARGET.package)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "unexpected_screen"


def test_launch_without_foreground_change_is_insufficient_not_failed() -> None:
    """冷启动可能还没完成：命令确实执行了，只是屏幕还没给证据。"""
    verdict = verify_launch(snap(LAUNCHER), snap(LAUNCHER), TARGET.package)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert "无法确认" in verdict.detail


def test_launch_ignores_content_change_within_the_same_foreground() -> None:
    """同一前台里节点变了（启动画面、骨架屏）不代表 App 起来了。"""
    verdict = verify_launch(
        snap(LAUNCHER, button("旧")), snap(LAUNCHER, button("新")), TARGET.package
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"


# —— capability 层：参数、Policy、端到端 ——


def _tools(*, unicode_text: bool = False) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    fake = FakeMobileStore(unicode_text=unicode_text)
    return {tool.name: tool for tool in build_mobile_tools(fake, simulated=True)}, fake


async def _invoke(tool: ToolDefinition, args: object) -> ToolOutcome:
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), args)


def test_text_and_launch_arguments_are_shape_checked() -> None:
    """形状错误（空串、超长、非法包名）在参数层就被拒，不必等一次 adb 往返。"""
    with pytest.raises(ValidationError):
        TextArgs(text="")
    with pytest.raises(ValidationError):
        TextArgs(text="a" * 201)
    with pytest.raises(ValidationError):
        LaunchArgs(package="com.android.settings; reboot")
    with pytest.raises(ValidationError):
        LaunchArgs(package="设置")  # 中文应用名不是包名
    with pytest.raises(ValidationError):
        LaunchArgs(package="com.android.settings", activity="../evil")


def test_both_new_tools_are_write_level_so_readonly_mode_denies_them() -> None:
    """它们必须走现有 Policy：只读模式下被拒，而不是"因为名字里没有 delete 就放行"。"""
    tools, _ = _tools()
    policy = Policy(mode=PermissionMode.READONLY)

    for name in ("mobile_input_text", "mobile_launch_app"):
        assert tools[name].danger is DangerLevel.WRITE
        decision = policy.check(name, {}, tools[name].danger)
        assert decision.kind is DecisionKind.DENY, name


async def test_input_text_into_a_focused_field_is_confirmed() -> None:
    tools, fake = _tools()
    fake.use_screen("settings")  # 这一屏上有一个 EditText

    outcome = await _invoke(tools["mobile_input_text"], TextArgs(text="hello"))

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert "hello" in outcome.content
    assert any("hello" in node.text for node in fake.nodes)


async def test_input_text_without_a_field_reports_no_effect() -> None:
    """桌面屏没有输入框：文字没地方去，判定必须说"没生效"并指向焦点问题。"""
    tools, _ = _tools()  # 默认在桌面屏

    outcome = await _invoke(tools["mobile_input_text"], TextArgs(text="hello"))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert "焦点" in outcome.content


async def test_input_text_rejects_chinese_before_touching_the_store() -> None:
    """设备端输入法不支持中文时，中文被明确拒绝：不能静默丢弃，也不能先发一半再报错。"""
    tools, fake = _tools()
    fake.use_screen("settings")

    outcome = await _invoke(tools["mobile_input_text"], TextArgs(text="你好"))

    assert outcome.is_error is True
    assert "不支持" in outcome.content
    # 只问一次"设备能不能打中文"，然后就停手：连 observe 都不该有。
    assert fake.calls == ["unicode_text_supported"]


async def test_input_text_accepts_chinese_when_the_device_ime_supports_unicode() -> None:
    """设备端默认输入法能收非 ASCII 时，中文原样进去，一个字都不该被改。"""
    tools, fake = _tools(unicode_text=True)
    fake.use_screen("settings")

    outcome = await _invoke(tools["mobile_input_text"], TextArgs(text="你好"))

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert any("你好" in node.text for node in fake.nodes)


async def test_clear_text_empties_the_focused_field() -> None:
    tools, fake = _tools(unicode_text=True)
    fake.use_screen("settings")
    await _invoke(tools["mobile_input_text"], TextArgs(text="hello"))

    outcome = await _invoke(tools["mobile_clear_text"], NoArgs())

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert not any(node.text for node in fake.nodes if node.class_name.endswith("EditText"))


async def test_clear_text_without_a_capable_ime_is_refused() -> None:
    """没装 ADB Keyboard 就没法可靠清空：必须拒绝，而不是让模型以为清干净了。"""
    tools, fake = _tools()
    fake.use_screen("settings")

    outcome = await _invoke(tools["mobile_clear_text"], NoArgs())

    assert outcome.is_error is True
    assert "ADB Keyboard" in outcome.content


async def test_clear_text_on_a_screen_without_fields_reports_no_effect() -> None:
    tools, fake = _tools(unicode_text=True)
    fake.set_screen(foreground=LAUNCHER, nodes=[button("相册")])

    outcome = await _invoke(tools["mobile_clear_text"], NoArgs())

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.observed is not None
    assert outcome.action.observed["verification"] == "insufficient"


async def test_list_apps_returns_package_names_not_app_names() -> None:
    """包名里没有中文名：工具必须把这一点说给模型，否则它会去找「浏览器」这四个字。"""
    tools, _ = _tools()

    outcome = await _invoke(tools["mobile_list_apps"], ListAppsArgs())

    assert outcome.is_error is False
    assert "com.android.settings" in outcome.content
    assert "没有中文应用名" in outcome.content
    assert outcome.value == {
        "query": "",
        "total": 2,
        "truncated": False,
        "packages": ["com.android.settings", "com.fake.launcher"],
    }


async def test_list_apps_filters_by_query() -> None:
    tools, _ = _tools()

    outcome = await _invoke(tools["mobile_list_apps"], ListAppsArgs(query="SETTINGS"))

    assert outcome.value["packages"] == ["com.android.settings"]
    assert outcome.value["total"] == 1


async def test_list_apps_says_so_when_nothing_matches() -> None:
    tools, _ = _tools()

    outcome = await _invoke(tools["mobile_list_apps"], ListAppsArgs(query="browser"))

    assert "没有匹配的包名" in outcome.content
    assert outcome.value["packages"] == []


async def test_launch_app_reaching_the_package_is_confirmed() -> None:
    tools, fake = _tools()  # 默认在桌面屏

    outcome = await _invoke(tools["mobile_launch_app"], LaunchArgs(package="com.android.settings"))

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert fake.foreground is not None
    assert fake.foreground.package == "com.android.settings"


async def test_launch_app_missing_package_is_reported_as_failure() -> None:
    tools, _ = _tools()

    outcome = await _invoke(tools["mobile_launch_app"], LaunchArgs(package="com.example.missing"))

    assert outcome.is_error is True
    assert outcome.action is not None and not outcome.action.ok
    assert "没有找到" in outcome.content


def test_baicizhan_resolves_to_the_package_its_launcher_icon_opens() -> None:
    """表里的包名以桌面图标点开后的前台为准（2026-12-06 真机核对，小米平板 5）。

    这一行曾经写成 `cn.com.langeasy.LangEasyLexis`——同一台平板上的另一个 App。
    写错的后果不是"打不开"，而是打开了错的还报成功：用户读到「百词斩已成功打开」。
    """
    assert mobile_apps.resolve("百词斩") == "com.jiongji.andriod.card"
    assert "cn.com.langeasy.LangEasyLexis" not in mobile_apps.THIRD_PARTY.values()
