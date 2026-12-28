"""Live2dRig：参数独占仲裁 + 动作起停/复位，纯函数式单测。"""

from __future__ import annotations

import pytest

from universal_agent.interfaces.desktop.pet import director as pet
from universal_agent.interfaces.desktop.pet.director import PerformancePatch
from universal_agent.interfaces.desktop.pet.live2d_catalog import (
    EXPRESSIONS,
    FACES,
    MOTIONS,
    PARAM_IDS,
)
from universal_agent.interfaces.desktop.pet.rig import Live2dRig
from universal_agent.interfaces.desktop.pet.signals import PetSignal, submitted


def _patch(**overrides: object) -> PerformancePatch:
    base: dict[str, object] = {"state": "idle"}
    base.update(overrides)
    return PerformancePatch(**base)  # type: ignore[arg-type]


def test_face_and_prop_are_written_additively_without_conflict() -> None:
    rig = Live2dRig()
    frame = rig.update(_patch(face="哭", props=("圆眼镜",)), gaze=None)
    assert frame.params["ParamCheek20"] == 1
    assert frame.params["ParamBrowLForm"] == -1
    assert frame.params["ParamCheek70"] == 1
    assert frame.face == "哭" and frame.props == ("圆眼镜",)
    assert frame.start_motion is None and not frame.stop_motion and frame.reset == ()


def test_higher_layer_wins_shared_param_so_values_never_double() -> None:
    rig = Live2dRig()
    # 调皮把 ParamEyeROpen 写成 -1（闭右眼），墨镜也想写 -1：只能算一次
    frame = rig.update(_patch(face="调皮", props=("墨镜",)), gaze=None)
    assert frame.params["ParamEyeROpen"] == -1
    assert frame.params["ParamEyeLOpen"] == -1  # 脸没占这个参数，挂件照写
    assert frame.params["ParamCheek71"] == 1
    assert frame.params["ParamCheek21"] == 1


def test_lip_only_when_mouth_is_not_claimed_by_a_face() -> None:
    rig = Live2dRig()
    tongue = dict(EXPRESSIONS["吐舌"])["ParamMouthOpenY"]
    busy = rig.update(_patch(state="typing", face="吐舌", lip=True), gaze=None, lip=0.4)
    assert busy.params["ParamMouthOpenY"] == pytest.approx(tongue)  # 只有吐舌自己的值
    free = rig.update(_patch(state="typing", face=None, lip=True), gaze=None, lip=0.4)
    assert free.params["ParamMouthOpenY"] == pytest.approx(0.4)


def test_gaze_writes_head_body_and_eyes_only_when_free() -> None:
    rig = Live2dRig()
    frame = rig.update(_patch(gaze="target"), gaze=(0.5, -0.25))
    assert frame.params["ParamAngleX"] == pytest.approx(13.0)
    assert frame.params["ParamAngleY"] == pytest.approx(-5.5)
    assert frame.params["ParamBodyAngleX"] == pytest.approx(4.5)
    assert frame.params["ParamEyeBallX"] == pytest.approx(0.45)
    assert frame.params["ParamEyeBallY"] == pytest.approx(-0.225)
    closed = rig.update(_patch(gaze="none"), gaze=(0.5, 0.5))
    assert closed.params == {}


def test_motion_start_claims_its_params_and_light_motion_keeps_face() -> None:
    rig = Live2dRig()
    patch = _patch(
        state="listen",
        face="星星眼",
        motion="splash",
        motion_token=1,
        gaze="input",
    )
    frame = rig.update(patch, gaze=None)
    assert frame.start_motion == "splash" and not frame.stop_motion
    assert frame.motion == "splash" and rig.active_motion == "splash"
    assert frame.params["ParamCheek16"] == 1  # 喷水只占 pengshui，不抢星星眼
    # 同一令牌再喂一帧：不重启动
    again = rig.update(patch, gaze=None)
    assert again.start_motion is None and not again.stop_motion and again.reset == ()
    # 同一动作再演一次（新令牌）：先停再播，并复位旧动作参数
    replay = rig.update(_patch(motion="splash", motion_token=2), gaze=None)
    assert replay.start_motion == "splash" and replay.stop_motion
    assert set(replay.reset) == set(MOTIONS["splash"].params)


def test_solo_motion_mutes_face_sticker_and_props_and_resets_old_motion() -> None:
    rig = Live2dRig()
    rig.update(_patch(motion="splash", motion_token=1), gaze=None)
    frame = rig.update(
        _patch(
            state="done",
            face="开心兴奋",
            props=("情绪花花",),
            sticker="流汗",
            motion="aidale",
            motion_token=2,
        ),
        gaze=None,
        lip=0.3,
    )
    assert frame.start_motion == "aidale" and frame.stop_motion
    assert set(frame.reset) == set(MOTIONS["splash"].params)
    assert frame.params == {}  # 伸展独占表演，表情/贴纸/挂件/口型全部让位
    assert frame.motion == "aidale"


def test_motion_end_stops_resets_then_face_returns_on_next_frame() -> None:
    rig = Live2dRig()
    rig.update(_patch(motion="aidale", motion_token=1), gaze=None)
    done = rig.update(_patch(state="done", face="开心兴奋"), gaze=None)
    assert done.stop_motion and done.motion is None and done.start_motion is None
    assert set(done.reset) == set(MOTIONS["aidale"].params)
    assert done.params == {}  # 复位帧先不叠加同参数的脸
    back = rig.update(_patch(state="done", face="开心兴奋"), gaze=None)
    assert not back.stop_motion and back.reset == ()
    assert back.params["ParamCheek76"] == 1
    assert back.params["ParamMouthForm"] == pytest.approx(1.5)
    calm = rig.update(_patch(), gaze=None)
    assert not calm.stop_motion and calm.params == {}


def test_reset_never_mentions_params_the_model_does_not_own() -> None:
    rig = Live2dRig()
    frame = rig.update(_patch(motion="ketchup", motion_token=1), gaze=None)
    assert frame.start_motion == "ketchup"
    # manifest 里的 keyboard / xbox 在模型参数表中不存在，已被目录过滤
    assert "keyboard" not in MOTIONS["ketchup"].params
    assert "xbox" not in MOTIONS["ketchup"].params
    end = rig.update(_patch(), gaze=None)
    assert set(end.reset) == set(MOTIONS["ketchup"].params)
    assert all(pid in PARAM_IDS for pid in end.reset)


def test_all_assets_are_dispatchable_through_the_rig() -> None:
    rig = Live2dRig()
    for name in EXPRESSIONS:
        frame = rig.update(_patch(face=name) if name in FACES else _patch(props=(name,)))
        assert frame.params, name
    for name in MOTIONS:
        frame = rig.update(_patch(motion=name, motion_token=99))
        assert frame.start_motion == name
        rig.update(_patch())  # 收尾复位
    assert rig.active_motion is None


def test_director_and_rig_work_together_end_to_end() -> None:
    dr = pet.PetDirector(now=0.0, personality="standard", seed=3)
    rig = Live2dRig()
    dr.handle(submitted(0.0))
    first = rig.update(dr.patch(0.0), gaze=(0.0, 0.0), lip=0.0)
    assert first.start_motion == "splash"  # 开工喷水
    assert first.params["ParamCheek16"] == 1  # 星星眼
    started: list[str] = ["splash"]
    stopped = 0
    t = 0.25
    while t <= 12.0:
        patch = dr.patch(t)
        frame = rig.update(patch, gaze=(0.2, 0.1), lip=0.3 if patch.lip else 0.0)
        if frame.start_motion:
            started.append(frame.start_motion)
        if frame.stop_motion and frame.reset:
            stopped += 1
            assert all(pid in PARAM_IDS for pid in frame.reset)
        if t == 2.0:
            dr.handle(PetSignal("agent.tool", 2.0, {"name": "browser_click"}))
        if t == 6.0:
            dr.handle(PetSignal("task.done", 6.0))
        t += 0.25
    assert started == ["splash", "aidale"]
    assert stopped >= 2  # 喷水收尾 + 伸展收尾
    assert rig.active_motion is None
