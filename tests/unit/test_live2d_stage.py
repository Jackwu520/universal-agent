"""Live2dStage 的纯单测：参数表、帧格式转换、视线落点选择（不启动 helper）。"""

from __future__ import annotations

import pytest

from universal_agent.interfaces.desktop.pet.live2d_stage import (
    GazeAnchors,
    Live2dStage,
    bgra_to_image,
    load_param_index,
)


def test_param_index_comes_from_model_order() -> None:
    index = load_param_index()
    assert len(index) == 247
    # 下标顺序必须与 helper `--meta-out` 的参数表一致（0 号是 cdi3 里的首个参数）
    assert index["ParamAngleX"] == 12
    assert index["ParamCheek70"] > 0
    assert len(set(index.values())) == len(index)


def test_bgra_to_image_swaps_channels_and_keeps_alpha() -> None:
    data = bytes([10, 20, 30, 255, 40, 50, 60, 0])
    img = bgra_to_image(data, 2, 1)
    assert img.size == (2, 1)
    assert img.mode == "RGBA"
    assert img.getpixel((0, 0)) == (30, 20, 10, 255)
    assert img.getpixel((1, 0)) == (60, 50, 40, 0)


def test_gaze_target_selection_and_fallback() -> None:
    anchors = GazeAnchors(
        mouse=(1.0, 2.0),
        target=(3.0, 4.0),
        bubble=(5.0, 6.0),
        input=(7.0, 8.0),
        user=(9.0, 10.0),
    )
    assert Live2dStage._gaze_target("none", anchors) is None
    assert Live2dStage._gaze_target("mouse", anchors) == (1.0, 2.0)
    assert Live2dStage._gaze_target("target", anchors) == (3.0, 4.0)
    assert Live2dStage._gaze_target("bubble", anchors) == (5.0, 6.0)
    assert Live2dStage._gaze_target("input", anchors) == (7.0, 8.0)
    assert Live2dStage._gaze_target("user", anchors) == (9.0, 10.0)
    # 具体锚点缺失时用 user 兜底；user 也缺失就不看任何方向
    sparse = GazeAnchors(user=(9.0, 10.0))
    assert Live2dStage._gaze_target("mouse", sparse) == (9.0, 10.0)
    assert Live2dStage._gaze_target("user", GazeAnchors()) is None


@pytest.mark.parametrize("kind", ["face", "prop", "motion"])
def test_perform_rejects_when_not_ready(kind: str) -> None:
    stage = Live2dStage(now=0.0)
    assert not stage.ready
    assert stage.perform(kind, "星星眼", 1.0) is False  # type: ignore[arg-type]
