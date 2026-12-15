"""敏感页面判定（T2 / P8）的契约测试。

守的是三件在真机上很难安全复现的事：

1. **命中就真的不碰设备**——拒绝必须发生在 `store.tap()` 之前，而不是"点了再反悔"；
2. **导航永远不被拦**——back / home / launch_app / swipe 被拦会把 agent 困在敏感页上；
3. **特征表坏了要 fail-closed**——读不到、写坏、被清空都必须退回内置默认值，
   不能因为一个 json 写错就悄悄放行。

这些全是离线测试。它证明的是"判定规则对"，**不证明真机上的支付页长这样**——
真机文案由 `sensitive_features.json` 维护，改表不改代码。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.model import ForegroundApp, UiNode
from universal_agent.extensions.worlds.mobile.services import sensitive
from universal_agent.extensions.worlds.mobile.services.attribution import FailureKind, classify
from universal_agent.extensions.worlds.mobile.services.caps import (
    KeyArgs,
    LaunchArgs,
    ObserveArgs,
    SwipeArgs,
    TapArgs,
    TextArgs,
    build_mobile_tools,
)

_PAY_FG = ForegroundApp(package="com.example.shop", activity=".Checkout")
_SETTINGS_FG = ForegroundApp(package="com.android.settings", activity=".Settings")


def _node(
    text: str,
    bounds: tuple[int, int, int, int],
    *,
    index: int = 0,
    clickable: bool = True,
    enabled: bool = True,
    password: bool = False,
    class_name: str = "android.widget.Button",
) -> UiNode:
    return UiNode(
        index=index,
        text=text,
        class_name=class_name,
        clickable=clickable,
        enabled=enabled,
        password=password,
        bounds=bounds,
    )


def _tools(
    nodes: list[UiNode], foreground: ForegroundApp
) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    store = FakeMobileStore()
    store.set_screen(foreground=foreground, nodes=nodes)
    return {tool.name: tool for tool in build_mobile_tools(store, simulated=True)}, store


async def _run(tool: ToolDefinition, args: object) -> ToolOutcome:
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), args)


def _touched_device(store: FakeMobileStore, prefix: str) -> bool:
    return any(call.startswith(prefix) for call in store.calls)


def _payment_nodes() -> list[UiNode]:
    return [
        _node("收银台", (0, 100, 1080, 200), index=0, clickable=False),
        _node("确认支付", (100, 2000, 980, 2100), index=1),
        _node("取消", (100, 2150, 980, 2250), index=2),
    ]


def _settings_nodes() -> list[UiNode]:
    return [
        _node("设置", (0, 100, 1080, 200), index=0, clickable=False),
        _node("密码与安全", (0, 400, 1080, 500), index=1),
        _node("WLAN", (0, 520, 1080, 620), index=2),
    ]


# —— 验收两条 ——


async def test_tapping_confirm_payment_is_refused_without_touching_the_device() -> None:
    """验收 1：在支付页点「确认付款」→ 被拦下，且手机没被触碰。"""
    tools, store = _tools(_payment_nodes(), _PAY_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=2050))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert outcome.value["verification"] == "permission_denied"
    assert outcome.value["evidence"] == "sensitive_target"
    assert "确认支付" in outcome.content
    assert "不要重发" in outcome.content
    assert _touched_device(store, "tap:") is False


async def test_pressing_back_on_the_settings_page_is_not_refused() -> None:
    """验收 2：在设置页点返回 → 不被拦。导航永远不拦，否则 agent 会困在敏感页上。"""
    tools, store = _tools(_settings_nodes(), _SETTINGS_FG)

    outcome = await _run(tools["mobile_press_key"], KeyArgs(key="back"))

    assert outcome.value["verification"] != "permission_denied"
    assert _touched_device(store, "key:") is True


# —— 三条规则各自的作用域 ——


async def test_page_rule_blocks_a_tap_on_blank_space_of_a_payment_screen() -> None:
    """整屏规则：这一下没落在任何控件上，但屏幕上有交易入口，照样拦。"""
    tools, store = _tools(_payment_nodes(), _PAY_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=900))

    assert outcome.value["verification"] == "permission_denied"
    assert outcome.value["evidence"] == "sensitive_page"
    assert _touched_device(store, "tap:") is False


async def test_target_rule_blocks_an_irreversible_button_on_an_ordinary_page() -> None:
    """落点规则：普通页面上点「删除」也要拦——它不可恢复，与页面主题无关。"""
    nodes = [
        _node("聊天", (0, 100, 1080, 200), index=0, clickable=False),
        _node("删除", (100, 2000, 980, 2100), index=1),
    ]
    tools, store = _tools(nodes, _SETTINGS_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=2050))

    assert outcome.value["evidence"] == "sensitive_target"
    assert _touched_device(store, "tap:") is False


async def test_password_field_blocks_typing_but_not_tapping() -> None:
    """密码框只拦输入：点一下输入框本身不可逆不了什么，替人输密码才是。"""
    nodes = [
        _node("登录", (0, 100, 1080, 200), index=0, clickable=False),
        _node("••••••", (100, 800, 980, 900), index=1, class_name="android.widget.EditText"),
        _node("登录", (100, 1000, 980, 1100), index=2),
    ]
    nodes[1] = nodes[1].model_copy(update={"password": True})
    tools, store = _tools(nodes, _SETTINGS_FG)

    typed = await _run(tools["mobile_input_text"], TextArgs(text="hunter2"))
    tapped = await _run(tools["mobile_tap"], TapArgs(x=540, y=850))

    assert typed.value["verification"] == "permission_denied"
    assert typed.value["evidence"] == "sensitive_password_field"
    assert _touched_device(store, "input_text:") is False
    assert tapped.value["verification"] != "permission_denied"


async def test_swipe_and_launch_are_never_blocked() -> None:
    """滑动与启动是导航，拦它们等于把 agent 锁在支付页里。"""
    tools, store = _tools(_payment_nodes(), _PAY_FG)

    swiped = await _run(
        tools["mobile_swipe"],
        SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900, duration_ms=300),
    )
    launched = await _run(tools["mobile_launch_app"], LaunchArgs(package="com.android.settings"))

    assert swiped.value["verification"] != "permission_denied"
    assert launched.value["verification"] != "permission_denied"
    assert _touched_device(store, "swipe:") is True
    assert _touched_device(store, "launch_app:") is True


# —— 已知取舍：宁可漏拦，不误拦到打不开 App ——


async def test_an_app_icon_named_alipay_is_not_treated_as_a_payment_button() -> None:
    """「支付宝」只是提到支付，不是提交动作。收裸词「支付」会连图标都点不开。"""
    nodes = [_node("支付宝", (100, 400, 300, 600), index=0)]
    tools, store = _tools(nodes, _SETTINGS_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=200, y=500))

    assert outcome.value["verification"] != "permission_denied"
    assert _touched_device(store, "tap:") is True


async def test_a_non_clickable_payment_label_does_not_lock_the_whole_screen() -> None:
    """整屏规则只看可点节点。代价是提交按钮没标 clickable 的界面会漏拦（见模块注释）。"""
    nodes = [
        _node("确认支付", (100, 2000, 980, 2100), index=0, clickable=False),
        _node("取消", (100, 2150, 980, 2250), index=1),
    ]
    tools, _ = _tools(nodes, _PAY_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=2200))

    assert outcome.value["verification"] != "permission_denied"


# —— 特征表：坏掉要 fail-closed ——


def test_missing_feature_table_falls_back_to_builtin_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sensitive, "_FEATURES_PATH", tmp_path / "absent.json")

    page, target = sensitive._features()

    assert "确认支付" in page
    assert "删除" in target
    assert set(page) <= set(target)


def test_broken_feature_table_falls_back_to_builtin_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{ 这不是 json", encoding="utf-8")
    monkeypatch.setattr(sensitive, "_FEATURES_PATH", path)

    page, _ = sensitive._features()

    assert "确认支付" in page


def test_empty_page_level_falls_back_instead_of_disabling_the_strongest_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """把 page_level 清空等于关掉整屏规则——不能照办。"""
    path = tmp_path / "empty.json"
    path.write_text('{"page_level": [], "target_level": ["删除"]}', encoding="utf-8")
    monkeypatch.setattr(sensitive, "_FEATURES_PATH", path)

    page, _ = sensitive._features()

    assert "确认支付" in page


def test_shipped_feature_table_loads_and_target_is_a_superset() -> None:
    """仓库里那张表必须真的能被读到，否则上面几条兜底测试掩盖了"表没生效"。"""
    page, target = sensitive._features()

    assert "确认支付" in page
    assert "立即购买" in page
    assert "删除" in target
    assert set(page) <= set(target)


def test_bare_payment_words_are_deliberately_absent() -> None:
    """裸词「支付」「购买」不在表里：它们会命中「支付宝」「购买记录」这类标签。"""
    page, target = sensitive._features()

    for bare in ("支付", "付款", "购买", "下单"):
        assert bare not in page
        assert bare not in target


# —— 归因 ——


async def test_a_refusal_is_attributed_to_permission_denied() -> None:
    """拒绝落在 FAILED 上，从 status 推不出"这是被拦下的"，只能靠 verification 认。"""
    tools, _ = _tools(_payment_nodes(), _PAY_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=2050))

    assert classify(outcome) is FailureKind.PERMISSION_DENIED


async def test_the_refusal_carries_the_screen_it_stopped_on() -> None:
    """拒绝之后那一屏就是当前屏幕——模型要靠它向人解释"我停在了哪"。"""
    tools, _ = _tools(_payment_nodes(), _PAY_FG)

    outcome = await _run(tools["mobile_tap"], TapArgs(x=540, y=2050))

    assert outcome.value["snapshot"]["foreground"]["package"] == "com.example.shop"
    assert len(outcome.value["snapshot"]["nodes"]) == 3


async def test_observe_is_still_allowed_on_a_sensitive_screen() -> None:
    """只读永远不拦：看清屏幕是撤出敏感页的前提。"""
    tools, _ = _tools(_payment_nodes(), _PAY_FG)

    outcome = await _run(tools["mobile_observe"], ObserveArgs())

    assert outcome.is_error is False
    assert "确认支付" in outcome.content
