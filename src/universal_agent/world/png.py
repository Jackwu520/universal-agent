"""RGB PNG 编码：桌面截图与移动端测试替身共用同一块格式与 CRC 口径。"""

from __future__ import annotations

import struct
import zlib


def encode_png_rgb(width: int, height: int, raw_rows: bytes | bytearray) -> bytes:
    """把带每行过滤器字节的 RGB 扫描行编码成标准 RGB PNG（压缩级别 6）。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + chunk(b"IEND", b"")
    )


__all__ = ["encode_png_rgb"]
