"""一轮里发生多次预算裁剪时，日志区间必须始终合法。

现场（与验收场景 S5 同构）：持续任务由驱动发起，驱动指令以 developer 消息注入，
真实用户消息在更早的历史里。预算不大而工具结果很长时，一个 turn 内会连续裁剪
好几次。第二次裁剪丢弃的节点里包含上一轮 `context/trimmed` 的注记——它的身份
seq 在日志末尾（大），出现位置却在被它替代区间的起点（队首）。旧实现取
`dropped_seqs[0]` / `[-1]` 当区间端点，于是写出 `start > end`，`fold_surface_nodes`
报 SESSION_CORRUPT，整轮 turn 直接失败，看起来像模型崩了。

这条用例钉两件事：turn 正常结束且驱动把目标推进到 complete；每条
`surface.replace` 都是合法且引用真实 seq 的闭区间（否则重放同一份日志还会炸）。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.persistent import (
    PersistentTaskDriver,
    RuntimeTaskHost,
)
from universal_agent.config.settings import Settings
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.goal import fold_goal

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        max_prompt_chars=9_000,
        compact_at=0.5,
        compact_keep=0.3,
        max_steps=20,
        # 工具结果必须内联，否则落盘之后上下文根本不长，裁剪不会被触发。
        spill_max_inline_chars=200_000,
        # 第一层结果治理会按 max_prompt_chars//50（此处 180 字）压短单条结果，
        # 5 次 read_file 的长结果就进不了上下文；显式关闭，保留"预算小、工具结果长"
        # 的原始场景，让重复裁剪真实发生。
        tool_result_single_chars=0,
        tool_result_batch_chars=0,
    )


async def _runtime(tmp_path: Path, script: list[object]) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    return runtime, fake


async def test_repeated_trimming_writes_only_valid_ranges(tmp_path: Path) -> None:
    for index in range(1, 6):
        (tmp_path / f"p{index}.txt").write_text(
            f"第{index}章：" + "内容" * 2400 + "\n", encoding="utf-8"
        )
    script: list[object] = [
        tool_stream([(f"c{index}", "read_file", {"path": f"p{index}.txt"})])
        for index in range(1, 6)
    ]
    script.append(tool_stream([("cw", "write_file", {"path": "done.txt", "content": "OK"})]))
    script.append(tool_stream([("cg", "update_goal", {"action": "complete", "revision": 2})]))
    script.append(text_stream("全部读完了"))
    runtime, _fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="trim")
        sid = str(log.session_id)
        # 不写 user 消息：真实持续任务由驱动指令（developer 消息）发起，历史里没有
        # 用户消息时裁剪可以一直砍到 `min_units`，这正是现场会连续裁剪多次的原因。
        log.goal_change(
            Goal(
                id="g1",
                objective=(
                    "依次读取 p1.txt 到 p5.txt 五个文件，把 done.txt 写成 OK，全部完成后标记完成。"
                ),
                phase=GoalPhase.ACTIVE,
                max_rounds=3,
                acceptance=GoalAcceptance(
                    conditions=[
                        AcceptanceCondition(
                            kind=AcceptanceKind.FILE_EQUALS,
                            path="done.txt",
                            value="OK",
                        )
                    ],
                    source="test",
                    version=1,
                ),
            ),
            operation="create",
            turn=0,
            step=0,
        )
        await log.flush(durable=True)

        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)
        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]

        final = await runtime.open_session(sid)
        events = final.events
        goal = fold_goal(events)
        assert goal is not None and goal.phase is GoalPhase.COMPLETE
        ends = [event for event in events if event.type is SessionEventType.TURN_END]
        assert ends, "必须有 turn/end 事件"
        assert ends[-1].data.get("reason") == TurnEndReason.COMPLETED.value, (
            f"turn 不应报错：{ends[-1].data.get('error')}"
        )
        trims = [event for event in events if event.type is SessionEventType.CONTEXT_TRIMMED]
        compactions = [event for event in events if event.type is SessionEventType.COMPACTION]
        assert len(trims) >= 2, (
            f"这组数据必须触发至少两次裁剪，否则用例没覆盖到现场（trims={len(trims)} "
            f"compactions={len(compactions)}）"
        )

        known = {event.seq for event in events}
        for event in events:
            surface = event.surface
            if surface is None:
                continue
            assert surface.start_seq <= surface.end_seq, (
                f"非法区间 {surface.start_seq}..{surface.end_seq} at seq {event.seq}"
            )
            missing = [
                seq for seq in range(surface.start_seq, surface.end_seq + 1) if seq not in known
            ]
            assert not missing, f"区间引用不存在的 seq：{missing[:3]} at seq {event.seq}"

        # 重放同一份日志仍然能折出消息序列（旧实现会在这里抛 SESSION_CORRUPT）。
        from universal_agent.session.surface import fold_surface_nodes

        nodes = fold_surface_nodes(events)
        assert nodes, "折叠结果不能为空"
        # 重放一致性：同一份日志再折一次，节点序列必须逐项一致。
        assert fold_surface_nodes(events) == nodes
        assert report.disposition.value == "complete" or report.detail is None, report.detail
    finally:
        await runtime.close()
