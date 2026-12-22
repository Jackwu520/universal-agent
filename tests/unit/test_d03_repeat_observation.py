"""D03：只读观察索引——反复读同一内容时给出上次观察与来源。"""

from __future__ import annotations

from universal_agent.agent.drift import DriftDetector


def _read(
    detector: DriftDetector,
    *,
    args: dict[str, object],
    content: str,
    step: int,
    seq: int,
    is_error: bool = False,
) -> None:
    detector.record_call(
        "read_file",
        args,
        is_error=is_error,
        code="TOOL_FAILED" if is_error else None,
        content=content,
        step=step,
        seq=seq,
    )


def test_repeated_read_with_same_content_shows_previous_observation() -> None:
    detector = DriftDetector()
    args = {"path": "hello.txt", "offset": 1, "limit": 50}

    _read(detector, args=args, content="1| hello world", step=1, seq=10)
    assert detector.after_step(1) is None

    _read(detector, args=args, content="1| hello world", step=2, seq=15)
    drifts = detector.detect(2)
    assert [d.code for d in drifts] == ["repeat_observation"]
    note = drifts[0].text
    assert "重复读取" in note
    assert "seq=10" in note
    assert "内容指纹" in note


def test_externally_changed_content_is_new_observation_not_repeat() -> None:
    detector = DriftDetector()
    args = {"path": "note.md"}

    _read(detector, args=args, content="v1", step=1, seq=10)
    _read(detector, args=args, content="v2", step=2, seq=20)
    assert detector.after_step(2) is None

    # 再读 v2：重复的是新观察，来源指向 seq=20。
    _read(detector, args=args, content="v2", step=3, seq=25)
    note = detector.after_step(3)
    assert note is not None
    assert "seq=20" in note


def test_different_arguments_are_not_a_repeat() -> None:
    detector = DriftDetector()

    _read(detector, args={"path": "a.txt", "offset": 1}, content="1| a", step=1, seq=10)
    _read(detector, args={"path": "a.txt", "offset": 100}, content="100| a", step=2, seq=11)

    assert detector.after_step(2) is None


def test_error_reads_do_not_enter_observation_index() -> None:
    detector = DriftDetector()
    args = {"path": "missing.txt"}

    _read(detector, args=args, content="not found", step=1, seq=10, is_error=True)
    _read(detector, args=args, content="not found", step=2, seq=11, is_error=True)
    assert detector.after_step(2) is None  # 只有重复失败，没有重复读取提示

    _read(detector, args=args, content="not found", step=3, seq=12, is_error=True)
    codes = [d.code for d in detector.detect(3)]
    assert codes == ["repeat_failure"]


def test_same_step_batch_duplicate_read_is_not_a_repeat() -> None:
    """同一批并发读同一内容：模型还没看到结果，不该说"上次已观察"。"""
    detector = DriftDetector()
    args = {"path": "x.txt"}

    _read(detector, args=args, content="same", step=1, seq=10)
    _read(detector, args=args, content="same", step=1, seq=11)

    assert detector.after_step(1) is None


def test_governed_wrapper_with_volatile_header_uses_content_sha() -> None:
    """治理头每次带递增重复计数/spill 路径，但原文指纹相同 → 仍识别为重复读取。"""
    detector = DriftDetector()
    args = {"path": "big.txt"}
    wrapper = "【结果治理】策略=LOG 原文=9000 显示=3000 …\n"
    raw_sha = "abc123def456"

    detector.record_call(
        "read_file",
        args,
        is_error=False,
        code=None,
        content=wrapper + "repeat=1 body",
        step=1,
        seq=10,
        content_sha=raw_sha,
    )
    detector.record_call(
        "read_file",
        args,
        is_error=False,
        code=None,
        content=wrapper + "repeat=2 body",  # 头不同、原文相同
        step=2,
        seq=15,
        content_sha=raw_sha,
    )

    note = detector.after_step(2)
    assert note is not None
    assert "seq=10" in note
    assert "abc123def456" in note


def test_equivalent_arguments_with_different_key_order_are_the_same_read() -> None:
    detector = DriftDetector()

    _read(detector, args={"path": "a.txt", "offset": 1}, content="same", step=1, seq=10)
    _read(detector, args={"offset": 1, "path": "a.txt"}, content="same", step=2, seq=11)

    assert detector.after_step(2) is not None


def test_without_step_param_behavior_is_unchanged() -> None:
    """旧调用方不传 step/seq，不产生任何重复读取提示。"""
    detector = DriftDetector()
    for _ in range(3):
        detector.record_call(
            "read_file",
            {"path": "x.txt"},
            is_error=False,
            code=None,
            content="same",
        )

    assert detector.after_step(3) is None


def test_new_turn_resets_observation_index() -> None:
    """每个 turn 换检测器：上一轮读过的，这一轮不算重复。"""
    args = {"path": "x.txt"}
    first = DriftDetector()
    _read(first, args=args, content="same", step=1, seq=10)
    _read(first, args=args, content="same", step=2, seq=11)
    assert first.after_step(2) is not None

    second = DriftDetector()
    _read(second, args=args, content="same", step=1, seq=20)
    assert second.after_step(1) is None
