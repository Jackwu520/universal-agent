"""live2d_ipc：共享内存结构布局与协议打包的纯单测（+ 可选的真实 helper 联测）。

布局测试不依赖 Windows/GPU：直接对 `ipc.h` 里逐字节写死的尺寸与偏移做断言，
任何一边改了字段顺序都会在这里先炸。真实联测只在 Windows、helper 可执行文件与
模型都在（或用 `UA_LIVE2D_MODEL` 指定）时运行。
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from pathlib import Path

import pytest

from universal_agent.interfaces.desktop.pet import live2d_ipc as ipc

# —— 与 live2d_helper/src/ipc.h 手工核对过的常量 ——

_EXPECTED_CTRL_OFFSETS = {
    "magic": 0,
    "version": 4,
    "seq": 8,
    "stop": 12,
    "motion_gen": 16,
    "flags": 20,
    "motion": 24,
    "param_count": 56,
    "reset_count": 60,
    "reset_indices": 64,
    "params": 192,
}
_EXPECTED_FRAME_OFFSETS = {
    "magic": 0,
    "version": 4,
    "header_size": 8,
    "width": 12,
    "height": 16,
    "buffer_index": 20,
    "frame_seq": 24,
    "state": 28,
    "fps_x10": 32,
    "heartbeat_ms": 36,
    "buffer_seq": 40,
    "reserved": 48,
}


def test_struct_sizes_match_ipc_header() -> None:
    assert ctypes.sizeof(ipc.L2dParamEntry) == 8
    assert ctypes.sizeof(ipc.L2dControlBlock) == 2240
    assert ctypes.sizeof(ipc.L2dFrameHeader) == 80
    assert ipc.CTRL_SIZE == 2240
    assert ipc.FRAME_HEADER_SIZE == 80


@pytest.mark.parametrize("field, offset", sorted(_EXPECTED_CTRL_OFFSETS.items()))
def test_control_block_offsets(field: str, offset: int) -> None:
    assert getattr(ipc.L2dControlBlock, field).offset == offset


@pytest.mark.parametrize("field, offset", sorted(_EXPECTED_FRAME_OFFSETS.items()))
def test_frame_header_offsets(field: str, offset: int) -> None:
    assert getattr(ipc.L2dFrameHeader, field).offset == offset


def test_pack_control_roundtrip() -> None:
    block = ipc.pack_control(
        seq=12,
        motion_gen=7,
        motion="selfieQuick",
        params=[(3, 1.0), (247, -0.5)],
        resets=[3, 17, 200],
        flags=ipc.FLAG_STOP_FIRST,
    )
    assert len(block) == ipc.CTRL_SIZE
    parsed = ipc.L2dControlBlock.from_buffer_copy(block)
    assert parsed.magic == ipc.CTRL_MAGIC
    assert parsed.version == ipc.IPC_VERSION
    assert parsed.seq == 12
    assert parsed.stop == 0
    assert parsed.motion_gen == 7
    assert parsed.flags == ipc.FLAG_STOP_FIRST
    assert bytes(parsed.motion).split(b"\x00", 1)[0] == b"selfieQuick"
    assert parsed.param_count == 2
    assert parsed.reset_count == 3
    assert [int(parsed.reset_indices[i]) for i in range(3)] == [3, 17, 200]
    assert int(parsed.reset_indices[3]) == 0
    assert parsed.params[0].index == 3
    assert parsed.params[0].pad == 0
    assert parsed.params[0].value == pytest.approx(1.0)
    assert parsed.params[1].index == 247
    assert parsed.params[1].value == pytest.approx(-0.5)


def test_pack_control_motion_name_truncates_to_null_terminated() -> None:
    long_name = "a" * 40
    block = ipc.pack_control(seq=2, motion=long_name)
    parsed = ipc.L2dControlBlock.from_buffer_copy(block)
    name = bytes(parsed.motion).split(b"\x00", 1)[0]
    assert len(name) <= ipc.MOTION_NAME_MAX - 1
    # 结构体第 32 个字节（偏移 24+31）必须是 NUL 终止符
    assert block[24 + ipc.MOTION_NAME_MAX - 1] == 0


def test_pack_control_rejects_overflow() -> None:
    with pytest.raises(ValueError):
        ipc.pack_control(seq=2, params=[(i, 0.0) for i in range(ipc.MAX_PARAMS + 1)])
    with pytest.raises(ValueError):
        ipc.pack_control(seq=2, resets=list(range(ipc.MAX_RESETS + 1)))


def _live_model() -> Path | None:
    if sys.platform != "win32":
        return None
    env = os.environ.get("UA_LIVE2D_MODEL")
    candidates = [Path(env)] if env else []
    candidates += [
        ipc._DEFAULT_MODEL,
        Path("E:/ua-extras/live2d-preview/model/c_0120.model3.json"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


@pytest.mark.skipif(
    _live_model() is None or not ipc._HELPER_EXE.is_file(),
    reason="需要 Windows + live2d_helper.exe + 模型文件（UA_LIVE2D_MODEL）",
)
def test_helper_live_publish_and_control() -> None:
    model = _live_model()
    assert model is not None
    helper = ipc.Live2dHelper(model=model, width=420, height=460, fps=60)
    try:
        assert helper.start(timeout=30.0), helper.error
        info = helper.status()
        assert info is not None
        assert (info.width, info.height) == (420, 460)
        assert info.header_size % 64 == 0
        assert info.state == ipc.HelperState.RUNNING

        # 连续收到新帧、fps 接近 60、像素既非全空也非全不透明。
        first = None
        deadline = time.monotonic() + 3.0
        while first is None and time.monotonic() < deadline:
            first = helper.read_frame()
            if first is None:
                time.sleep(0.01)
        assert first is not None and len(first.data) == 420 * 460 * 4
        time.sleep(1.2)
        latest = helper.read_frame(last_seq=first.seq)
        assert latest is not None and latest.seq > first.seq
        info = helper.status()
        assert info is not None and 45.0 <= info.fps_x10 / 10.0 <= 65.0
        alphas = latest.data[3::4]
        assert max(alphas) > 200
        assert min(alphas) < 16  # 背景是透明的

        # 控制块：加算参数 + 动作切换后画面应发生变化（几帧之后）。
        helper.send(motion_gen=1, motion="aidale", stop_first=True, params=[(0, 0.0)])
        snapshot = helper.control.read() if helper.control is not None else None
        assert snapshot is not None
        assert snapshot.motion_gen == 1
        assert snapshot.motion == "aidale"
        assert snapshot.flags == ipc.FLAG_STOP_FIRST
        time.sleep(0.8)
        changed = helper.read_frame(last_seq=latest.seq)
        assert changed is not None
        assert changed.data != latest.data

        helper.request_stop()
        deadline = time.monotonic() + 3.0
        while helper.running and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not helper.running
    finally:
        helper.stop()
