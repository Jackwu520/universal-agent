"""Live2D 桌宠导演层：信号归一 → 13 状态 → 表演补丁，全部假时钟单测。"""

from __future__ import annotations

from universal_agent.interfaces.desktop.pet import director as pet
from universal_agent.interfaces.desktop.pet.live2d_catalog import (
    EXPRESSIONS,
    FACES,
    MOTIONS,
    PARAM_IDS,
    PROPS,
)
from universal_agent.interfaces.desktop.pet.signals import (
    PetSignal,
    activity,
    approval_decided,
    escape_pressed,
    from_agent_event,
    from_approvals,
    from_questions,
    from_trajectory,
    menu_perform,
    poke,
    question_answered,
    submitted,
)


def _tool(name: str, arguments: dict[str, object] | None = None) -> PetSignal:
    return PetSignal("agent.tool", 0.0, {"name": name, "arguments": arguments or {}})


def _started(personality: str = "standard", seed: int = 1) -> pet.PetDirector:
    dr = pet.PetDirector(now=0.0, personality=personality, seed=seed)  # type: ignore[arg-type]
    dr.handle(submitted(0.0))
    return dr


# —— 资产目录口径 ——


def test_catalog_partitions_the_44_expressions_into_13_faces_and_31_props() -> None:
    assert len(FACES) == 13
    assert len(PROPS) == 31
    assert set(FACES) | set(PROPS) == set(EXPRESSIONS)
    assert not set(FACES) & set(PROPS)
    for rows in EXPRESSIONS.values():
        for pid, _ in rows:
            assert pid in PARAM_IDS
    for motion in MOTIONS.values():
        assert motion.params <= PARAM_IDS
    # 自带表情参数的动作独占表演；轻动作不抢脸
    assert MOTIONS["aidale"].solos and MOTIONS["selfie"].solos and MOTIONS["ketchup"].solos
    assert not MOTIONS["splash"].solos and not MOTIONS["selfieQuick"].solos


# —— 信号归一 ——


def test_signal_normalizers_match_scene_event_meanings() -> None:
    assert from_agent_event("agent/turn-start", {}, 1.0)[0].kind == "agent.step"
    assert from_agent_event("agent/step-start", {"step": 2}, 1.0)[0].kind == "agent.step"
    tool = from_agent_event("agent/tool-start", {"name": "browser_click"}, 1.0)[0]
    assert tool.kind == "agent.tool" and tool.payload["name"] == "browser_click"
    assert from_agent_event("agent/turn-end", {"reason": "completed", "text": "ok"}, 2.0)[
        0
    ].kind == ("task.done")
    aborted = from_agent_event("agent/turn-end", {"reason": "aborted"}, 2.0)[0]
    assert aborted.kind == "task.cancelled" and aborted.payload["source"] == "cancel"
    assert from_agent_event("agent/turn-end", {"reason": "blocked"}, 2.0)[0].kind == "task.failed"
    assert from_agent_event("agent/turn-end", {"reason": ""}, 2.0)[0].payload["reason"] == "unknown"
    assert from_agent_event("agent/whatever", {}, 2.0) == []
    assert from_trajectory({}, 1.0) == []
    event = from_trajectory({"kind": "click", "payload": {"x": 3}}, 1.0)[0]
    assert event.kind == "trajectory" and event.payload["kind"] == "click"
    cleared = from_approvals([], 1.0)[0]
    assert cleared.kind == "approval.cleared" and cleared.payload["approved"] is None
    pending = from_approvals([{"tool_call_id": "c1", "tool": "app_control"}], 1.0)[0]
    assert pending.kind == "approval.pending" and pending.payload["call_id"] == "c1"
    assert from_questions([], 1.0)[0].kind == "question.cleared"
    asked = from_questions([{"question_id": "q1", "questions": [{}, {}]}], 1.0)[0]
    assert asked.kind == "question.pending" and asked.payload["count"] == 2
    assert menu_perform("face", "爱心眼", 1.0).payload == {"kind": "face", "name": "爱心眼"}


# —— 待命 / 听取 / 工作态 ——


def test_idle_defaults_to_neutral_pose_following_mouse() -> None:
    dr = pet.PetDirector(now=0.0, personality="quiet", seed=1)
    patch = dr.patch(0.0)
    assert patch.state == "idle"
    assert patch.face is None and patch.props == () and patch.sticker is None
    assert patch.motion is None and patch.motion_token == 0
    assert patch.gaze == "mouse" and patch.lip is False


def test_submit_listens_with_stars_and_splash_then_falls_to_think() -> None:
    dr = _started()
    patch = dr.patch(0.0)
    assert patch.state == "listen"
    assert patch.face == "星星眼"
    assert patch.motion == "splash" and patch.motion_token == 1
    assert patch.gaze == "input"
    # 思考信号不打断 1.2s 的听取瞬态
    dr.handle(PetSignal("agent.step", 0.3))
    assert dr.state == "listen" and dr.patch(0.3).face == "星星眼"
    dr.tick(1.3)
    assert dr.state == "think"
    patch = dr.patch(1.5)
    assert patch.face is None and patch.gaze == "target"
    assert patch.motion is None


def test_work_states_only_move_gaze_props_and_lip_never_face() -> None:
    dr = _started()
    dr.tick(2.0)
    assert dr.state == "think"
    dr.handle(_tool("browser_navigate"))
    patch = dr.patch(2.0)
    assert patch.state == "research" and patch.props == ("圆眼镜",) and patch.face is None
    assert patch.gaze == "target"
    dr.handle(PetSignal("trajectory", 2.5, {"kind": "browser_type", "payload": {}}))
    patch = dr.patch(2.5)
    assert patch.state == "typing" and patch.lip is True and patch.props == ()
    dr.handle(PetSignal("trajectory", 3.0, {"kind": "click", "payload": {"x": 10}}))
    patch = dr.patch(3.0)
    assert patch.state == "desktop" and patch.lip is False
    dr.handle(_tool("app_control", {"action": "type_text"}))
    assert dr.state == "typing" and dr.patch(3.5).lip is True
    dr.handle(_tool("app_control", {"action": "click"}))
    assert dr.state == "desktop"
    dr.handle(_tool("windows_control_mode"))
    assert dr.state == "desktop"
    dr.handle(_tool("custom_tool"))
    assert dr.state == "think"


def test_stuck_think_shows_dizzy_face_and_clears_once_tool_arrives() -> None:
    dr = _started("quiet")
    dr.tick(2.0)
    dr.tick(13.0)
    assert dr.patch(13.0).face is None  # 还没到 12s（think 从 1.2s 起算）
    dr.tick(14.0)
    assert dr.patch(14.0).face == "晕晕"
    dr.handle(_tool("browser_snapshot"))
    patch = dr.patch(14.0)
    assert patch.state == "research" and patch.face is None


# —— 等审批 / 等回答 ——


def test_approval_shows_playful_face_bang_prop_and_only_one_bored_idle() -> None:
    dr = _started(seed=2)
    dr.tick(2.0)
    dr.handle(PetSignal("approval.pending", 2.0, {"call_id": "c1", "tool": "app_control"}))
    patch = dr.patch(2.0)
    assert patch.state == "approval" and patch.face == "调皮"
    assert patch.props == ("感叹号",) and patch.gaze == "bubble"
    # 等待 15s 后卖萌一次
    dr.tick(17.01)
    patch = dr.patch(17.01)
    assert patch.motion == "idle" and patch.motion_token == 2
    dr.tick(60.0)
    assert dr.patch(60.0).motion is None  # 卖萌只有一次，且动作早已结束
    # 点了允许：小确认星星眼，然后回到工作态，挂件摘掉
    dr.handle(approval_decided(True, 61.0))
    patch = dr.patch(61.0)
    assert patch.state == "think" and patch.face == "星星眼"
    assert patch.props == () and patch.gaze == "target"


def test_denied_approval_shows_sad_face_and_sweat() -> None:
    dr = _started(seed=3)
    dr.tick(2.0)
    dr.handle(PetSignal("approval.pending", 2.0, {"call_id": "c1"}))
    dr.handle(approval_decided(False, 2.4))
    patch = dr.patch(2.4)
    assert patch.state == "think" and patch.face == "悲伤"
    assert patch.sticker == "流汗" and patch.props == ()


def test_question_shows_dazed_face_question_prop_and_stars_when_answered() -> None:
    dr = _started(seed=4)
    dr.tick(2.0)
    dr.handle(PetSignal("question.pending", 2.0, {"question_id": "q1", "count": 1}))
    patch = dr.patch(2.0)
    assert patch.state == "question" and patch.face == "呆呆眼"
    assert patch.props == ("问号",) and patch.gaze == "user"
    dr.handle(question_answered(2.5))
    patch = dr.patch(2.5)
    assert patch.state == "think" and patch.face == "星星眼" and patch.props == ()


def test_approval_and_question_are_ignored_when_no_task_is_active() -> None:
    dr = pet.PetDirector(now=0.0, personality="standard", seed=1)
    dr.handle(PetSignal("approval.pending", 1.0, {"call_id": "c"}))
    dr.handle(PetSignal("question.pending", 1.0, {"question_id": "q"}))
    assert dr.state == "idle" and dr.patch(1.0).props == ()


# —— 完成 / 失败 / 被叫停 ——


def test_done_shows_happy_flower_and_stretch_then_returns_to_idle() -> None:
    dr = _started(seed=5)
    dr.tick(6.0)
    dr.handle(PetSignal("task.done", 6.0, {"text": "好了"}))
    patch = dr.patch(6.0)
    assert patch.state == "done" and patch.face == "开心兴奋"
    assert patch.sticker == "情绪花花" and patch.gaze == "user"
    assert patch.motion == "aidale" and patch.motion_token == 2
    dr.tick(8.5)
    patch = dr.patch(8.5)
    assert patch.state == "idle" and patch.face is None and patch.sticker is None
    assert patch.motion == "aidale"  # 伸展 4.77s 还没播完，但状态已回待命
    dr.tick(11.0)
    assert dr.patch(11.0).motion is None
    # 成功一次后，连续失败计数清零
    assert dr.fail_count == 0


def test_failure_escalates_sweat_dizzy_cry_then_soul_without_repeating() -> None:
    dr = _started("quiet", seed=6)
    dr.tick(1.5)
    dr.handle(PetSignal("task.failed", 1.5, {"reason": "boom"}))
    patch = dr.patch(1.5)
    assert patch.state == "failed" and patch.face == "悲伤" and dr.fail_count == 1
    assert patch.sticker is None  # 安静档只变脸
    dr.tick(5.0)  # 瞬态到期 → 待命
    assert dr.state == "idle"
    dr.handle(PetSignal("task.failed", 5.0, {"reason": "boom"}))
    patch = dr.patch(5.0)
    assert patch.face == "晕晕" and dr.fail_count == 2
    dr.tick(8.5)
    dr.handle(PetSignal("task.failed", 8.5, {"reason": "boom"}))
    assert dr.patch(8.5).face == "哭" and dr.fail_count == 3
    dr.tick(12.5)
    dr.handle(PetSignal("task.failed", 12.5, {"reason": "boom", "long_task": True}))
    assert dr.patch(12.5).face == "吐魂" and dr.fail_count == 4
    # 一次成功之后从头开始
    dr.handle(submitted(13.0))
    dr.tick(14.5)
    dr.handle(PetSignal("task.done", 14.5))
    assert dr.fail_count == 0


def test_failure_stickers_progress_from_sweat_to_gloom_in_standard_mode() -> None:
    dr = _started("standard", seed=7)
    dr.tick(1.5)
    dr.handle(PetSignal("task.failed", 1.5, {"reason": "boom"}))
    assert dr.patch(1.5).sticker == "流汗"
    dr.tick(5.0)
    dr.handle(PetSignal("task.failed", 5.0, {"reason": "boom"}))
    assert dr.patch(5.0).sticker == "阴暗"


def test_esc_cancelled_shows_tongue_and_late_turn_end_does_not_replay() -> None:
    dr = _started(seed=8)
    dr.tick(2.0)
    dr.handle(escape_pressed(2.0))
    patch = dr.patch(2.0)
    assert patch.state == "cancelled" and patch.face == "吐舌"
    assert patch.sticker == "流汗" and patch.gaze == "user"
    # turn-end(aborted) 紧随其后：同状态只续时，不把吐舌换成悲伤
    dr.handle(from_agent_event("agent/turn-end", {"reason": "aborted"}, 2.3)[0])
    assert dr.state == "cancelled" and dr.patch(2.3).face == "吐舌"
    dr.tick(4.0)  # 2.3 + 1.6 到期
    assert dr.state == "idle"


# —— 被戳 / 拖拽 ——


def test_poke_gives_short_reaction_then_returns_to_the_underlying_work_state() -> None:
    dr = _started(seed=9)
    dr.tick(2.0)
    dr.handle(PetSignal("trajectory", 2.0, {"kind": "click", "payload": {}}))
    assert dr.state == "desktop"
    dr.handle(poke(2.2))
    patch = dr.patch(2.2)
    assert patch.state == "poke"
    assert patch.face in {"脸红", "爱心眼"}
    assert patch.sticker in {"心跳", "love"}
    dr.tick(3.5)  # 1.2s 到期，回到被打断前的桌面操作
    assert dr.state == "desktop" and dr.patch(3.5).face is None


def test_drag_is_always_blush() -> None:
    dr = pet.PetDirector(now=0.0, personality="standard", seed=10)
    dr.handle(poke(1.0, drag=True))
    patch = dr.patch(1.0)
    assert patch.state == "poke" and patch.face == "脸红"


# —— 节奏规则：最短保持 / 优先级 / 动作间隔 / 冷却 ——


def test_high_priority_face_is_not_replaced_by_lower_poke_inside_min_hold() -> None:
    dr = _started(seed=11)
    dr.tick(2.0)
    dr.handle(PetSignal("task.done", 2.0))
    assert dr.patch(2.0).face == "开心兴奋"
    dr.handle(poke(2.2))
    assert dr.patch(2.2).face == "开心兴奋"  # 脸红/爱心眼优先级 2 < 3，被挡下


def test_persistent_state_face_waits_for_higher_priority_face_to_expire() -> None:
    dr = pet.PetDirector(now=0.0, personality="quiet", seed=12)
    dr.handle(submitted(0.0))
    dr.handle(PetSignal("approval.pending", 0.1, {"call_id": "c"}))
    assert dr.patch(0.1).face == "星星眼"  # 听取的星星眼优先
    dr.tick(1.3)
    assert dr.patch(1.3).face == "调皮"  # 星星眼过期后补上等审批的调皮


def test_motion_gap_drops_a_second_motion_within_five_seconds() -> None:
    dr = _started(seed=13)
    dr.handle(PetSignal("task.done", 2.0))
    patch = dr.patch(2.0)
    assert patch.motion is None and patch.motion_token == 1
    assert patch.face == "开心兴奋"


def test_idle_pool_animates_lively_and_standard_but_never_quiet() -> None:
    def seen(personality: str) -> set[str]:
        dr = pet.PetDirector(now=0.0, personality=personality, seed=21)  # type: ignore[arg-type]
        found: set[str] = set()
        t = 0.0
        while t <= 70.0:
            patch = dr.patch(t)
            if patch.sticker:
                found.add("sticker:" + patch.sticker)
            if patch.motion:
                found.add("motion:" + patch.motion)
            t += 0.25
        return found

    lively = seen("lively")
    assert lively, "活泼档待机池应该会随机表演"
    assert seen("quiet") == set()
    standard = seen("standard")
    assert standard <= {f"sticker:{n}" for n in ("情绪花花", "love")} | {"motion:selfieQuick"}


def test_quiet_only_changes_face_gaze_and_lip() -> None:
    dr = _started("quiet", seed=14)
    patch = dr.patch(0.0)
    assert patch.face == "星星眼" and patch.motion is None and patch.sticker is None
    dr.tick(2.0)
    dr.handle(PetSignal("task.done", 2.0))
    patch = dr.patch(2.0)
    assert patch.face == "开心兴奋" and patch.sticker is None and patch.motion is None


def test_same_sticker_obeys_three_second_cooldown() -> None:
    dr = _started("standard", seed=15)
    dr.tick(1.5)
    dr.handle(PetSignal("task.failed", 1.5))
    assert dr.patch(1.5).sticker == "流汗"
    dr.tick(4.2)  # 1.5 + 2.6 瞬态到期 → 待命
    assert dr.state == "idle"
    dr.handle(PetSignal("task.cancelled", 4.2, {"source": "esc"}))
    assert dr.patch(4.2).sticker is None  # 距离上次流汗 2.7s < 3s 冷却


# —— 打盹与唤醒 ——


def test_dozes_after_75s_idle_mouse_move_does_not_wake_but_poke_does() -> None:
    dr = pet.PetDirector(now=0.0, personality="quiet", seed=16)
    dr.tick(74.0)
    assert dr.state == "idle"
    dr.tick(75.0)
    assert dr.state == "doze"
    patch = dr.patch(75.0)
    assert patch.face == "闭眼口水" and patch.gaze == "none"
    dr.handle(activity(76.0))
    assert dr.state == "doze"  # 打盹不回鼠标
    dr.handle(poke(77.0))
    patch = dr.patch(77.0)
    assert patch.state == "poke" and patch.face != "闭眼口水"


# —— 右键手动表演 ——


def test_manual_perform_overrides_auto_then_hands_back_after_20s() -> None:
    dr = pet.PetDirector(now=0.0, personality="standard", seed=17)
    assert dr.perform("face", "爱心眼", 0.0)
    assert dr.patch(0.0).face == "爱心眼"
    assert dr.patch(19.9).face == "爱心眼"
    assert dr.patch(20.1).face is None
    assert dr.perform("prop", "墨镜", 21.0)
    patch = dr.patch(21.0)
    assert patch.props == ("墨镜",) and patch.face is None
    assert dr.perform("motion", "bubble", 25.0)
    patch = dr.patch(25.0)
    assert patch.motion == "bubble" and patch.face is None and patch.props == ()
    assert not dr.perform("face", "不存在的脸", 26.0)
    assert not dr.perform("prop", "开心兴奋", 26.0)
    assert not dr.perform("motion", "nope", 26.0)


def test_manual_motion_ignores_gap_and_menu_signal_routes_to_perform() -> None:
    dr = _started("standard", seed=18)
    assert dr.patch(0.0).motion == "splash"  # 开工喷水，令牌 1
    dr.handle(menu_perform("motion", "ketchup", 0.5))  # 0.5s 前刚 splash，手动不受间隔限制
    patch = dr.patch(0.5)
    assert patch.motion == "ketchup" and patch.motion_token == 2
    assert patch.face is None  # 手动动作期间表情让位
