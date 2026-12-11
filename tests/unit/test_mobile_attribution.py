"""动作级归因：分类映射的边界，以及包装层不改变任何工具行为。

守的是两件事：

1. 六类失败 + 兜底各自只对应**唯一的结构信号**，不靠文本匹配——
   文本会随文案调整而失效，而 `ActionStatus` / `verification` 是契约。
2. `instrument()` 只加记录。它包在 8 个 handler 外面，一旦它改了返回值，
   所有工具的判定就都不可信了。

这两个都是离线测试，证明的是"记录层没撒谎"，不证明真机能跑。
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from universal_agent.extensions.capabilities.contracts.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.services.attribution import (
    FailureKind,
    classify,
    instrument,
    record,
    summarize_args,
)
from universal_agent.extensions.worlds.mobile.services.caps import (
    NoArgs,
    ObserveArgs,
    TapArgs,
    build_mobile_tools,
)
from universal_agent.security.policy.permission import DangerLevel

LOGGER = "universal_agent.extensions.worlds.mobile.services.attribution"


def _outcome(
    status: ActionStatus,
    *,
    verification: str | None = None,
    is_error: bool = True,
    detail: str = "原因",
) -> ToolOutcome:
    return ToolOutcome(
        content="x",
        is_error=is_error,
        value={"verification": verification, "evidence": "e"} if verification else None,
        action=ActionResult(status=status, target="mobile:TEST", detail=detail),
    )


def _ctx() -> ToolContext:
    return ToolContext(session_id="s_attr", turn=0, step=0)


# ------------------------------------------------------------------ 分类映射


def test_success_has_no_failure_kind() -> None:
    assert classify(_outcome(ActionStatus.SUCCEEDED, is_error=False)) is None


def test_unreachable_maps_to_device_unavailable() -> None:
    assert classify(_outcome(ActionStatus.UNREACHABLE)) is FailureKind.DEVICE_UNAVAILABLE


def test_timeout_maps_to_timeout() -> None:
    assert classify(_outcome(ActionStatus.TIMEOUT)) is FailureKind.TIMEOUT


def test_mismatch_with_no_effect_maps_to_action_no_effect() -> None:
    assert (
        classify(_outcome(ActionStatus.MISMATCH, verification="no_effect"))
        is FailureKind.ACTION_NO_EFFECT
    )


def test_unexpected_screen_is_not_folded_into_action_no_effect() -> None:
    """`unexpected_screen` 是「走到了别处」，不是「控件没响」。合并会把下一步带偏。"""
    assert (
        classify(_outcome(ActionStatus.MISMATCH, verification="unexpected_screen"))
        is FailureKind.UNCLASSIFIED
    )


def test_argument_error_stays_unclassified() -> None:
    """坐标越界归 action_no_effect，就会把「参数给错了」说成「操作没生效」。"""
    assert (
        classify(_outcome(ActionStatus.FAILED, detail="坐标 (9999, 9999) 超出屏幕范围"))
        is FailureKind.UNCLASSIFIED
    )


def test_error_without_action_is_unclassified() -> None:
    """有错但没有动作结论：哪一类测不出来，不猜。"""
    assert classify(ToolOutcome(content="x", is_error=True)) is FailureKind.UNCLASSIFIED


def test_success_status_with_error_flag_is_unclassified() -> None:
    """实现矛盾（is_error 为真但结论是成功）必须显形，不能被当成成功。"""
    assert classify(_outcome(ActionStatus.SUCCEEDED, is_error=True)) is FailureKind.UNCLASSIFIED


@pytest.mark.parametrize(
    "kind",
    [FailureKind.LOCATE_MISS, FailureKind.PERMISSION_DENIED, FailureKind.MODEL_OUTPUT_INVALID],
)
def test_explicit_failure_overrides_derived(kind: FailureKind) -> None:
    """这三类从 ActionStatus 推不出来，只能由产生方（T2 / T3 / 上游解析）标注。"""
    outcome = _outcome(ActionStatus.SUCCEEDED, is_error=False)
    rec = record(tool="t", args=None, outcome=outcome, duration_ms=1, failure=kind)
    assert rec["failure"] == str(kind)


# ------------------------------------------------------------------ 记录形态


def test_record_writes_queryable_fields(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rec = record(
            tool="mobile_tap",
            args=TapArgs(x=1, y=2),
            outcome=_outcome(ActionStatus.MISMATCH, verification="no_effect"),
            duration_ms=7,
        )

    # 三问：做了什么 / 凭什么这么判 / 归到哪一类
    assert rec["tool"] == "mobile_tap"
    assert rec["args"] == {"x": 1, "y": 2}
    assert rec["verification"] == "no_effect"
    assert rec["evidence"] == "e"
    assert rec["failure"] == "action_no_effect"
    assert rec["duration_ms"] == 7
    assert rec["ok"] is False

    payload = caplog.records[-1].extra_fields  # type: ignore[attr-defined]
    assert payload["kind"] == "mobile_attribution"
    assert payload["failure"] == "action_no_effect"


def test_record_of_success_has_no_failure(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rec = record(
            tool="mobile_observe",
            args=NoArgs(),
            outcome=_outcome(ActionStatus.SUCCEEDED, is_error=False),
            duration_ms=3,
        )
    assert rec["failure"] is None
    assert rec["ok"] is True


def test_record_keeps_ui_reference_but_not_the_tree(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """观察类工具没有动作结论，但仍要能回答「当时看到的是哪一屏」。

    只记引用（前台组件、节点数、截图指纹），不记节点内容——
    否则一条日志会把整棵树搬进来，检索价值反而归零。
    """
    outcome = ToolOutcome(
        content="x",
        value={
            "foreground": {"component": "com.android.settings/.Settings"},
            "nodes": [{"text": "a"}, {"text": "b"}],
            "path": "/tmp/shot.png",
            "sha256": "0123456789abcdef" + "f" * 48,
        },
    )
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rec = record(tool="mobile_observe", args=NoArgs(), outcome=outcome, duration_ms=1)

    assert rec["foreground"] == "com.android.settings/.Settings"
    assert rec["nodes"] == 2
    assert rec["artifact"] == {"path": "/tmp/shot.png", "sha256": "0123456789abcdef"}
    assert rec["failure"] is None


def test_context_fields_tolerate_missing_foreground() -> None:
    outcome = ToolOutcome(content="x", value={"foreground": None, "nodes": []})
    rec = record(tool="mobile_observe", args=None, outcome=outcome, duration_ms=1)
    assert "foreground" not in rec
    assert rec["nodes"] == 0


def test_summarize_args_drops_none_and_clips_long_text() -> None:
    long_text = "a" * 200
    got = summarize_args(TapArgs(x=1, y=2))
    assert got == {"x": 1, "y": 2}
    assert summarize_args(None) == {}
    assert summarize_args({"text": long_text})["text"].endswith("…")
    assert len(summarize_args({"text": long_text})["text"]) == 80


# ------------------------------------------------------------------ 包装层


def test_instrument_passes_outcome_through_unchanged() -> None:
    """包装层只旁听。返回值必须是同一个对象，不能被复制或改写。"""
    expected = _outcome(ActionStatus.SUCCEEDED, is_error=False)

    async def handler(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        return expected

    tool = ToolDefinition(
        name="mobile_probe_only",
        description="测试用",
        args_model=NoArgs,
        handler=handler,
        danger=DangerLevel.READ,
    )
    wrapped = instrument(tool)
    assert wrapped.handler is not handler
    got = asyncio.run(wrapped.handler(_ctx(), NoArgs()))
    assert got is expected


def test_instrument_reraises_original_exception() -> None:
    """吞异常会改变调用方行为，必须原样抛。"""

    async def handler(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        raise RuntimeError("boom")

    tool = ToolDefinition(
        name="mobile_probe_only",
        description="测试用",
        args_model=NoArgs,
        handler=handler,
        danger=DangerLevel.READ,
    )
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(instrument(tool).handler(_ctx(), NoArgs()))


def test_every_mobile_tool_is_instrumented() -> None:
    """新增工具不会漏记：包装放在 build_mobile_tools 的返回处，不是逐个 handler。"""
    tools = build_mobile_tools(FakeMobileStore(), simulated=True)
    assert len(tools) == 19  # 17 个既有工具 + mobile_batch + mobile_set_text
    assert all(hasattr(tool.handler, "__wrapped__") for tool in tools)


# ------------------------------------------------------------------ 真实链路


def test_offline_device_is_recorded_as_device_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeMobileStore()
    fake.set_offline(True)
    tools = {t.name: t for t in build_mobile_tools(fake, simulated=True)}

    with caplog.at_level(logging.INFO, logger=LOGGER):
        outcome = asyncio.run(tools["mobile_observe"].handler(_ctx(), ObserveArgs()))

    assert outcome.is_error
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.UNREACHABLE
    assert caplog.records[-1].extra_fields["failure"] == str(  # type: ignore[attr-defined]
        FailureKind.DEVICE_UNAVAILABLE
    )


def test_timeout_device_is_recorded_as_timeout(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeMobileStore()
    fake.set_timeout(True)
    tools = {t.name: t for t in build_mobile_tools(fake, simulated=True)}

    with caplog.at_level(logging.INFO, logger=LOGGER):
        outcome = asyncio.run(tools["mobile_observe"].handler(_ctx(), ObserveArgs()))

    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.TIMEOUT
    assert caplog.records[-1].extra_fields["failure"] == str(FailureKind.TIMEOUT)  # type: ignore[attr-defined]
