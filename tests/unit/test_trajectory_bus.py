"""轨迹总线契约：序号单调、按 `since` 补齐、会话过滤、环形上限、清空不回退序号。"""

from __future__ import annotations

import pytest

from universal_agent.kernel.trajectory import TrajectoryBus, publish_trajectory, recent_trajectory


def test_publish_assigns_increasing_seq_and_recent_returns_dicts() -> None:
    bus = TrajectoryBus()
    assert bus.last_seq == 0 and bus.recent() == []

    first = bus.publish(
        "click", {"x": 10, "y": 20}, session_id="s1", turn=2, step=3, source="desktop"
    )
    second = bus.publish("type", {"text": "hi"}, session_id="s1", source="desktop")

    assert (first.seq, second.seq) == (1, 2)
    assert bus.last_seq == 2
    rows = bus.recent()
    assert [row["seq"] for row in rows] == [1, 2]
    first_row = dict(rows[0])
    timestamp = first_row.pop("ts")
    assert timestamp > 0
    assert first_row == {
        "seq": 1,
        "kind": "click",
        "session_id": "s1",
        "turn": 2,
        "step": 3,
        "source": "desktop",
        "payload": {"x": 10, "y": 20},
    }
    assert rows[1]["payload"] == {"text": "hi"}


def test_recent_since_skips_already_delivered_events() -> None:
    bus = TrajectoryBus()
    for index in range(4):
        bus.publish("click", {"n": index})
    assert [row["payload"]["n"] for row in bus.recent(2)] == [2, 3]
    assert bus.recent(4) == []
    assert len(bus.recent(0, limit=2)) == 2


def test_session_filter_distinguishes_none_from_empty() -> None:
    bus = TrajectoryBus()
    bus.publish("click", {}, session_id="")
    bus.publish("click", {}, session_id="a")
    bus.publish("click", {}, session_id="b")

    assert [row["session_id"] for row in bus.recent(session_id=None)] == ["", "a", "b"]
    assert [row["session_id"] for row in bus.recent(session_id="")] == [""]
    assert [row["session_id"] for row in bus.recent(session_id="a")] == ["a"]


def test_ring_buffer_drops_oldest_but_seq_keeps_growing() -> None:
    bus = TrajectoryBus(maxlen=2)
    for index in range(5):
        bus.publish("click", {"n": index})
    rows = bus.recent()
    assert [row["seq"] for row in rows] == [4, 5]
    assert bus.last_seq == 5


def test_clear_drops_events_without_rewinding_seq() -> None:
    bus = TrajectoryBus()
    bus.publish("click", {})
    bus.clear()
    assert bus.recent() == []
    assert bus.last_seq == 1
    assert bus.publish("click", {}).seq == 2
    with pytest.raises(ValueError):
        TrajectoryBus(maxlen=0)


def test_module_level_helpers_share_default_bus() -> None:
    event = publish_trajectory("press_key", {"combo": "Ctrl+S"}, session_id="s-default")
    rows = recent_trajectory(event.seq - 1, session_id="s-default", limit=10)
    assert any(row["seq"] == event.seq and row["kind"] == "press_key" for row in rows)
