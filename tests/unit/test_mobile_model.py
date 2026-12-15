"""Mobile 数据模型的纯函数契约：尺寸口径、朝向、以及"看不见"的判定。

这三件事以前散在三个地方（适配器换算法、文案里的猜测、判定层各写一遍），
现在收进模型与 `MobileSnapshot.unseen`，所以单独给它们一组用例。
"""

from __future__ import annotations

import pytest

from universal_agent.extensions.worlds.mobile.resources.model import (
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
)

LANDSCAPE = DeviceInfo(
    serial="TEST",
    model="PAD",
    width=2560,
    height=1600,
    panel_width=1600,
    panel_height=2560,
    rotation=1,
)


def test_landscape_resolution_and_orientation() -> None:
    assert LANDSCAPE.resolution == "2560x1600"
    assert LANDSCAPE.orientation == "横屏"
    assert (LANDSCAPE.panel_width, LANDSCAPE.panel_height) == (1600, 2560)


def test_panel_size_is_derived_from_the_current_size_when_not_given() -> None:
    """只给当前朝向尺寸时，按旋转角反推出面板自然尺寸（横屏要换回来）。"""
    portrait = DeviceInfo(serial="T", width=1080, height=2400, rotation=0)
    landscape = DeviceInfo(serial="T", width=2400, height=1080, rotation=1)

    assert (portrait.panel_width, portrait.panel_height) == (1080, 2400)
    assert (landscape.panel_width, landscape.panel_height) == (1080, 2400)


def test_orientation_is_unknown_without_rotation_not_guessed() -> None:
    info = DeviceInfo(serial="T", width=1080, height=2400)
    assert info.orientation is None


def snapshot(**kwargs: object) -> MobileSnapshot:
    return MobileSnapshot(device=LANDSCAPE, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, None),
        ({"screen": "unknown", "keyguard": None}, None),
        ({"screen": "on", "keyguard": False}, None),
        ({"screen": "on", "keyguard": True}, "锁屏显示中"),
        ({"screen": "off", "keyguard": False}, "屏幕已熄灭"),
        ({"screen": "off", "keyguard": True}, "锁屏显示中，屏幕已熄灭"),
        ({"screen": "dim"}, "屏幕正在变暗，马上要自动熄屏"),
        ({"screen": "dozing"}, "屏幕处于息屏显示状态"),
        ({"screen": "dreaming"}, "屏幕上正在显示屏保"),
    ],
)
def test_unseen_only_when_there_is_evidence(
    kwargs: dict[str, object], expected: str | None
) -> None:
    """`unknown` / `keyguard=None` 一律按"看得见"处理：没证据就不拒绝动作。"""
    assert snapshot(**kwargs).unseen == expected


def test_foreground_does_not_affect_visibility() -> None:
    app = ForegroundApp(package="com.example", activity=".Main")
    assert snapshot(foreground=app).unseen is None
    assert snapshot(foreground=None).unseen is None
