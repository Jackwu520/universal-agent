"""桌宠 Live2D 帧源与命令通道：Python 侧与 `live2d_helper.exe` 的共享内存协议。

协议定义在 `live2d_helper/src/ipc.h`（字段顺序、宽度、偏移必须逐字节一致）：

- `UAPetLive2dControl`：2240 字节，Python 写（加算参数 / 动作切换 / 停止），
  helper 每帧轮询；写入走 `seq` 奇偶协议（写前 +1 变奇数、写完 +1 变偶数），
  读侧用「首尾两次读到的 seq 相等且为偶数」防撕裂；
- `UAPetLive2dFrames`：80 字节头（64 对齐到 128）+ 2 帧像素缓冲；helper 逗号
  式发布（写非当前缓冲 → `bufferSeq[bi]` → `bufferIndex` → `frameSeq`），
  Python 读最新完整帧并按 `frameSeq` 去重。

像素是 **BGRA 字节序、直 alpha**（D3D 输出的预乘结果已在 helper 读出时反预乘）。
本模块只负责搬运原始字节，不依赖 Pillow，方便单测；转成 PIL 图像由
`live2d_stage.py` 做。
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any, NamedTuple

# —— 与 ipc.h 保持一致的常量 ——

CTRL_MAGIC = 0x4332444C  # 'L2DC'
FRAME_MAGIC = 0x4632444C  # 'L2DF'
IPC_VERSION = 1

CONTROL_NAME = "UAPetLive2dControl"
FRAMES_NAME = "UAPetLive2dFrames"
INSTANCE_MUTEX_NAME = "UAPetLive2dHelperInstance"

FLAG_STOP_FIRST = 1 << 0

MAX_PARAMS = 256
MAX_RESETS = 64
MOTION_NAME_MAX = 32

CTRL_SIZE = 2240
FRAME_HEADER_SIZE = 80

#: 控制块固定头（不含 resetIndices 与 params）：`<IIIIII32sII` + `64H`。
_CTRL_HEAD = struct.Struct("<IIIIII32sII64H")
_PARAM = struct.Struct("<HHf")

assert _CTRL_HEAD.size == 192, _CTRL_HEAD.size
assert _PARAM.size == 8, _PARAM.size
assert _CTRL_HEAD.size + MAX_PARAMS * _PARAM.size == CTRL_SIZE

_FILE_MAP_READ = 0x0004
_FILE_MAP_WRITE = 0x0002
_PAGE_READWRITE = 0x04


class IpcError(RuntimeError):
    """共享内存打不开 / 协议不匹配 / helper 启动失败。"""


class HelperState(IntEnum):
    LOADING = 0
    RUNNING = 1
    ERROR = 2


class L2dParamEntry(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("index", ctypes.c_uint16),
        ("pad", ctypes.c_uint16),
        ("value", ctypes.c_float),
    ]


class L2dControlBlock(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("magic", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("seq", ctypes.c_uint32),
        ("stop", ctypes.c_uint32),
        ("motion_gen", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("motion", ctypes.c_char * MOTION_NAME_MAX),
        ("param_count", ctypes.c_uint32),
        ("reset_count", ctypes.c_uint32),
        ("reset_indices", ctypes.c_uint16 * MAX_RESETS),
        ("params", L2dParamEntry * MAX_PARAMS),
    ]


class L2dFrameHeader(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("magic", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("header_size", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("buffer_index", ctypes.c_uint32),
        ("frame_seq", ctypes.c_uint32),
        ("state", ctypes.c_uint32),
        ("fps_x10", ctypes.c_uint32),
        ("heartbeat_ms", ctypes.c_uint32),
        ("buffer_seq", ctypes.c_uint32 * 2),
        ("reserved", ctypes.c_uint32 * 8),
    ]


assert ctypes.sizeof(L2dParamEntry) == 8
assert ctypes.sizeof(L2dControlBlock) == CTRL_SIZE, ctypes.sizeof(L2dControlBlock)
assert ctypes.sizeof(L2dFrameHeader) == FRAME_HEADER_SIZE, ctypes.sizeof(L2dFrameHeader)
assert L2dControlBlock.seq.offset == 8
assert L2dControlBlock.motion_gen.offset == 16
assert L2dControlBlock.motion.offset == 24
assert L2dControlBlock.param_count.offset == 56
assert L2dControlBlock.reset_indices.offset == 64
assert L2dControlBlock.params.offset == 192
assert L2dFrameHeader.frame_seq.offset == 24
assert L2dFrameHeader.state.offset == 28
assert L2dFrameHeader.buffer_seq.offset == 40
assert L2dFrameHeader.reserved.offset == 48


# Windows 专属 ctypes 成员：非 Windows 的 typeshed 没有 get_last_error。
_get_last_error: Any = getattr(ctypes, "get_last_error", None)

# ———————————————————————————— Win32 映射 ————————————————————————————

_k32: Any
if sys.platform == "win32":
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.OpenFileMappingW.restype = wintypes.HANDLE
    _k32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    _k32.MapViewOfFile.restype = ctypes.c_void_p
    _k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    _k32.UnmapViewOfFile.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
else:  # pragma: no cover - 桌宠只在 Windows 上运行
    _k32 = None


class _Mapping:
    """一个已打开的页文件映射视图（只读或读写）。"""

    def __init__(self, name: str, *, writable: bool) -> None:
        self.name = name
        self._view = 0
        if _k32 is None:
            raise IpcError("共享内存只在 Windows 上可用")
        access = _FILE_MAP_READ | (_FILE_MAP_WRITE if writable else 0)
        handle = _k32.OpenFileMappingW(access, False, name)
        if not handle:
            raise IpcError(f"打开映射 {name} 失败（helper 未启动？err={_get_last_error()}）")
        try:
            view = _k32.MapViewOfFile(handle, access, 0, 0, 0)
            if not view:
                raise IpcError(f"映射视图 {name} 失败（err={_get_last_error()}）")
            self._view = int(view)
        finally:
            _k32.CloseHandle(handle)

    @property
    def base(self) -> int:
        if not self._view:
            raise IpcError(f"映射 {self.name} 已关闭")
        return self._view

    def close(self) -> None:
        if self._view and _k32 is not None:
            _k32.UnmapViewOfFile(ctypes.c_void_p(self._view))
            self._view = 0


# ———————————————————————————— 控制块（Python 写） ————————————————————————————


def pack_control(
    *,
    seq: int,
    motion_gen: int = 0,
    motion: str = "",
    params: Mapping[int, float] | Iterable[tuple[int, float]] = (),
    resets: Iterable[int] = (),
    flags: int = 0,
    stop: bool = False,
) -> bytes:
    """把一份完整控制块打成 `CTRL_SIZE` 字节，字段顺序与 `ipc.h` 完全一致。"""
    items = list(params.items()) if isinstance(params, Mapping) else list(params)
    if len(items) > MAX_PARAMS:
        raise ValueError(f"params 最多 {MAX_PARAMS} 项（给了 {len(items)}）")
    resets_list = list(resets)
    if len(resets_list) > MAX_RESETS:
        raise ValueError(f"resets 最多 {MAX_RESETS} 项（给了 {len(resets_list)}）")
    encoded = motion.encode("utf-8")[: MOTION_NAME_MAX - 1]
    reset_tail = list(resets_list) + [0] * (MAX_RESETS - len(resets_list))
    head = _CTRL_HEAD.pack(
        CTRL_MAGIC,
        IPC_VERSION,
        seq & 0xFFFFFFFF,
        1 if stop else 0,
        motion_gen & 0xFFFFFFFF,
        flags & 0xFFFFFFFF,
        encoded,
        len(items),
        len(resets_list),
        *reset_tail,
    )
    body = bytearray(head)
    for index, value in items:
        body += _PARAM.pack(int(index) & 0xFFFF, 0, float(value))
    body += b"\x00" * ((MAX_PARAMS - len(items)) * _PARAM.size)
    return bytes(body)


class ControlSnapshot(NamedTuple):
    seq: int
    stop: bool
    motion_gen: int
    flags: int
    motion: str
    params: tuple[tuple[int, float], ...]
    resets: tuple[int, ...]


class SharedControl:
    """`UAPetLive2dControl` 写端：每次 `publish()` 走 seq 奇数→偶数协议。"""

    def __init__(self, name: str = CONTROL_NAME) -> None:
        self._map = _Mapping(name, writable=True)

    def publish(
        self,
        *,
        motion_gen: int = 0,
        motion: str = "",
        params: Mapping[int, float] | Iterable[tuple[int, float]] = (),
        resets: Iterable[int] = (),
        flags: int = 0,
        stop: bool = False,
    ) -> int:
        """整块重写控制块；返回本次写入的稳定 seq（偶数）。"""
        # 当前 seq 由本进程独占维护：从映射里读回现值，奇数=写入中。
        cur = ctypes.c_uint32.from_address(self._map.base + 8).value
        odd = ((cur & ~1) + 1) & 0xFFFFFFFF
        block = bytearray(
            pack_control(
                seq=odd,
                motion_gen=motion_gen,
                motion=motion,
                params=params,
                resets=resets,
                flags=flags,
                stop=stop,
            )
        )
        even = (odd + 1) & 0xFFFFFFFF
        ctypes.memmove(self._map.base, bytes(block), CTRL_SIZE)
        ctypes.memmove(self._map.base + 8, struct.pack("<I", even), 4)
        return even

    def read(self) -> ControlSnapshot:
        """读回当前控制块（自检/测试用；主体校验读两次 seq 一致）。"""
        base = self._map.base
        s1 = ctypes.c_uint32.from_address(base + 8).value
        buf = ctypes.string_at(base, CTRL_SIZE)
        s2 = ctypes.c_uint32.from_address(base + 8).value
        if s1 != s2:
            return self.read()
        block = L2dControlBlock.from_buffer_copy(buf)
        if block.magic != CTRL_MAGIC or block.version != IPC_VERSION:
            raise IpcError("控制块 magic/version 不匹配")
        count = min(block.param_count, MAX_PARAMS)
        params = tuple(
            (int(block.params[i].index), float(block.params[i].value)) for i in range(count)
        )
        resets = tuple(
            int(block.reset_indices[i]) for i in range(min(block.reset_count, MAX_RESETS))
        )
        name = bytes(block.motion).split(b"\x00", 1)[0].decode("utf-8", "replace")
        return ControlSnapshot(
            seq=int(block.seq),
            stop=bool(block.stop),
            motion_gen=int(block.motion_gen),
            flags=int(block.flags),
            motion=name,
            params=params,
            resets=resets,
        )

    def close(self) -> None:
        self._map.close()


# ———————————————————————————— 帧映射（Python 读） ————————————————————————————


@dataclass(frozen=True, slots=True)
class HeaderInfo:
    magic: int
    version: int
    header_size: int
    width: int
    height: int
    buffer_index: int
    frame_seq: int
    state: HelperState
    fps_x10: int
    heartbeat_ms: int
    buffer_seq: tuple[int, int]


class FrameView(NamedTuple):
    """一帧完整像素：直 alpha BGRA，长度 `width*height*4`。"""

    seq: int
    width: int
    height: int
    data: bytes


class SharedFrames:
    """`UAPetLive2dFrames` 读端：只读映射，提供最新完整帧与状态头。"""

    def __init__(self, name: str = FRAMES_NAME) -> None:
        self._map = _Mapping(name, writable=False)

    def header(self) -> HeaderInfo:
        raw = ctypes.string_at(self._map.base, FRAME_HEADER_SIZE)
        hdr = L2dFrameHeader.from_buffer_copy(raw)
        if hdr.magic != FRAME_MAGIC or hdr.version != IPC_VERSION:
            raise IpcError("帧头 magic/version 不匹配")
        return HeaderInfo(
            magic=int(hdr.magic),
            version=int(hdr.version),
            header_size=int(hdr.header_size),
            width=int(hdr.width),
            height=int(hdr.height),
            buffer_index=int(hdr.buffer_index),
            frame_seq=int(hdr.frame_seq),
            state=HelperState(int(hdr.state)),
            fps_x10=int(hdr.fps_x10),
            heartbeat_ms=int(hdr.heartbeat_ms),
            buffer_seq=(int(hdr.buffer_seq[0]), int(hdr.buffer_seq[1])),
        )

    def read_latest(self, last_seq: int | None = None) -> FrameView | None:
        """取最新帧；`last_seq` 给定时只有新帧才返回，否则返回 None。"""
        info = self.header()
        if info.state != HelperState.RUNNING or info.frame_seq == 0:
            return None
        if last_seq is not None and info.frame_seq == last_seq:
            return None
        width, height = info.width, info.height
        stride = width * height * 4
        if width <= 0 or height <= 0 or info.buffer_index not in (0, 1):
            return None
        bi = info.buffer_index
        if info.buffer_seq[bi] != info.frame_seq:
            return None
        # 读像素后复核：期间 bufferIndex / frameSeq 没再前进，说明这一份没被覆盖。
        data = ctypes.string_at(self._map.base + info.header_size + bi * stride, stride)
        again = self.header()
        if (
            again.buffer_index != bi
            or again.frame_seq != info.frame_seq
            or again.buffer_seq[bi] != info.frame_seq
        ):
            return None
        return FrameView(seq=info.frame_seq, width=width, height=height, data=data)

    def close(self) -> None:
        self._map.close()


# ———————————————————————————— helper 进程管理 ————————————————————————————

#: `live2d_helper.exe` 所在目录与默认模型资产位置（模型目录可由调用方覆盖）。
_HELPER_DIR = Path(__file__).resolve().parent / "bin"
_HELPER_EXE = _HELPER_DIR / "live2d_helper.exe"
_DEFAULT_MODEL = (
    Path(__file__).resolve().parents[1] / "assets" / "live2d" / "c_0120" / "c_0120.model3.json"
)

_CREATE_NO_WINDOW = 0x08000000


class Live2dHelper:
    """拉起并驱动 `live2d_helper.exe`：打开两段共享内存、等模型就绪、发命令、读帧。"""

    def __init__(
        self,
        *,
        model: Path | None = None,
        width: int = 420,
        height: int = 460,
        fps: int = 60,
        zoom: float = 1.0,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        log_path: Path | None = None,
        exe: Path | None = None,
    ) -> None:
        self.model = Path(model) if model is not None else _DEFAULT_MODEL
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.zoom = float(zoom)
        self.offset_x = float(offset_x)
        self.offset_y = float(offset_y)
        self.log_path = Path(log_path) if log_path is not None else None
        self.exe = Path(exe) if exe is not None else _HELPER_EXE
        self._proc: subprocess.Popen[bytes] | None = None
        self.frames: SharedFrames | None = None
        self.control: SharedControl | None = None
        self.error = ""
        # 期望控制状态（整块重写，未给的字段沿用上一次）。
        self._motion_gen = 0
        self._motion = ""
        self._params: tuple[tuple[int, float], ...] = ()
        self._resets: tuple[int, ...] = ()
        self._flags = 0

    # —— 生命周期 ——

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, timeout: float = 60.0) -> bool:
        """启动 helper 并等到 `state == RUNNING`；失败返回 False 并把原因写进 `error`。

        Cubism 的 D3D11 渲染器每次启动都要现编译 `FrameworkShaders/*.fx`（实测
        12s 左右），冷机/杀软扫描时更久，所以超时留得宽一些。
        """
        if self.running and self.frames is not None and self.control is not None:
            return True
        self.error = ""
        if sys.platform == "win32":
            if not self.exe.is_file():
                self.error = f"找不到 {self.exe}"
                return False
            if not self.model.is_file():
                self.error = f"找不到模型 {self.model}"
                return False
            args = [
                str(self.exe),
                "--model",
                str(self.model),
                "--width",
                str(self.width),
                "--height",
                str(self.height),
                "--fps",
                str(self.fps),
                "--zoom",
                f"{self.zoom:.4f}",
                "--offset-x",
                f"{self.offset_x:.4f}",
                "--offset-y",
                f"{self.offset_y:.4f}",
                "--parent-pid",
                str(os.getpid()),
            ]
            if self.log_path is not None:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                args += ["--log", str(self.log_path)]
            self._proc = subprocess.Popen(
                args,
                cwd=str(self.exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            deadline = time.monotonic() + timeout
            try:
                while time.monotonic() < deadline:
                    rc = self._proc.poll()
                    if rc is not None:
                        self.error = f"helper 已退出（code={rc}）"
                        self._close_maps()
                        return False
                    if self.frames is None:
                        try:
                            self.frames = SharedFrames()
                        except IpcError:
                            time.sleep(0.05)
                            continue
                    try:
                        info = self.frames.header()
                    except IpcError:
                        time.sleep(0.05)
                        continue
                    if info.state == HelperState.RUNNING:
                        if self.control is None:
                            try:
                                self.control = SharedControl()
                            except IpcError:
                                time.sleep(0.05)
                                continue
                        return True
                    if info.state == HelperState.ERROR:
                        self.error = "helper 加载模型失败（详见日志）"
                        self.kill()
                        return False
                    time.sleep(0.02)
                self.error = f"等待 helper 就绪超时（{timeout:.0f}s）"
                self.kill()
                return False
            except Exception:
                self.kill()
                raise
        else:
            self.error = "Live2D helper 只在 Windows 上可用"
            return False

    def send(
        self,
        *,
        motion_gen: int | None = None,
        motion: str | None = None,
        params: Mapping[int, float] | Iterable[tuple[int, float]] | None = None,
        resets: Iterable[int] | None = None,
        stop_first: bool | None = None,
        stop: bool = False,
    ) -> None:
        """更新期望控制状态并整块发布（未给的字段沿用上一次）。"""
        if self.control is None:
            raise IpcError("控制通道未打开（helper 未就绪）")
        if motion_gen is not None:
            self._motion_gen = int(motion_gen)
        if motion is not None:
            self._motion = motion
        if params is not None:
            items = params.items() if isinstance(params, Mapping) else params
            self._params = tuple((int(i), float(v)) for i, v in items)
        if resets is not None:
            self._resets = tuple(int(i) for i in resets)
        if stop_first is not None:
            self._flags = FLAG_STOP_FIRST if stop_first else 0
        self.control.publish(
            motion_gen=self._motion_gen,
            motion=self._motion,
            params=self._params,
            resets=self._resets,
            flags=self._flags,
            stop=stop,
        )

    def request_stop(self) -> None:
        """友好停机：置 stop 位让 helper 自己走完清理流程。"""
        if self.control is not None and self.running:
            try:
                self.control.publish(
                    motion_gen=self._motion_gen,
                    motion=self._motion,
                    params=self._params,
                    resets=self._resets,
                    flags=self._flags,
                    stop=True,
                )
            except Exception:
                pass

    def stop(self, timeout: float = 3.0) -> None:
        """先请求正常退出，超时再强杀；关闭映射。可重复调用。"""
        proc = self._proc
        if proc is not None:
            if proc.poll() is None:
                self.request_stop()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        self._proc = None
        self._close_maps()

    # 别名：销毁语义与 start 对称
    close = stop
    kill = stop

    def __enter__(self) -> Live2dHelper:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # —— 读帧 ——

    def read_frame(self, last_seq: int | None = None) -> FrameView | None:
        """取最新完整帧（直 alpha BGRA）；`last_seq` 给定时仅新帧返回。"""
        if self.frames is None:
            return None
        try:
            return self.frames.read_latest(last_seq)
        except IpcError:
            return None

    def status(self) -> HeaderInfo | None:
        if self.frames is None:
            return None
        try:
            return self.frames.header()
        except IpcError:
            return None

    def _close_maps(self) -> None:
        if self.control is not None:
            self.control.close()
            self.control = None
        if self.frames is not None:
            self.frames.close()
            self.frames = None
