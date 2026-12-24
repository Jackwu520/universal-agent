"""A02：read_file 前的二进制探测闸门。

验收口径（任务书）：
- 同一 PNG 改名为 .txt 也不能返回乱码；
- 普通中文文本仍能按行读取；
- 无解析器时明确说明不支持；
- 不得仅凭后缀判断、不跳过工作区校验。
"""

from __future__ import annotations

import asyncio
import struct
import zlib
from pathlib import Path

import pytest

from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
)
from universal_agent.tool.execution.sniff import sniff_bytes


def _png(width: int = 2, height: int = 3) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")


@pytest.fixture
def exe(tmp_path: Path) -> LocalExecution:
    return LocalExecution(Workspace(tmp_path))


def test_png_renamed_txt_is_not_garbage(exe: LocalExecution, tmp_path: Path) -> None:
    """同一 PNG：原名与改名 .txt 都返回可读说明，逐字一致（除文件名）。"""
    (tmp_path / "pic.png").write_bytes(_png(4, 5))
    (tmp_path / "pic.txt").write_bytes(_png(4, 5))

    png_text, png_trunc = asyncio.run(exe.read_text("pic.png"))
    txt_text, txt_trunc = asyncio.run(exe.read_text("pic.txt"))

    assert png_trunc is False and txt_trunc is False
    assert "PNG 图片" in png_text and "4×5" in png_text
    assert "PNG 图片" in txt_text and "4×5" in txt_text
    assert "不是文本" in txt_text
    # 旧行为会出现的替换字符 / 二进制头必须消失。
    assert "\ufffd" not in txt_text and "IHDR" not in txt_text
    # 说明里只差文件名，其余逐字一致。
    assert png_text.replace("pic.png", "X") == txt_text.replace("pic.txt", "X")


def test_plain_chinese_text_still_line_read(exe: LocalExecution, tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("第一行中文\n第二行内容\n第三行", encoding="utf-8")
    text, trunc = asyncio.run(exe.read_text("notes.txt"))
    lines = text.splitlines()
    assert len(lines) == 3
    assert lines[0] == "第一行中文"
    assert lines[2] == "第三行"
    assert trunc is False


def test_empty_file_still_text(exe: LocalExecution, tmp_path: Path) -> None:
    (tmp_path / "empty.md").write_bytes(b"")
    text, trunc = asyncio.run(exe.read_text("empty.md"))
    assert text == "" and trunc is False


def test_signature_beats_extension(exe: LocalExecution, tmp_path: Path) -> None:
    """签名优先：PNG 字节即便叫 .md 也按图片识别，不靠后缀。"""
    (tmp_path / "fake.md").write_bytes(_png())
    text, _ = asyncio.run(exe.read_text("fake.md"))
    assert "PNG 图片" in text
    assert "不是文本" in text


def test_extension_hint_when_signature_truncated(exe: LocalExecution, tmp_path: Path) -> None:
    """签名不完整时扩展名做旁证：截断 PNG 仍不返回乱码。"""
    (tmp_path / "cut.png").write_bytes(b"\x89PNG\r\n\x1a\n"[:6])  # 不足 8 字节签名
    text, _ = asyncio.run(exe.read_text("cut.png"))
    assert "PNG 图片" in text
    assert "\ufffd" not in text


def test_pdf_document_explains_unsupported(exe: LocalExecution, tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    text, _ = asyncio.run(exe.read_text("a.pdf"))
    assert "PDF 文档" in text
    assert "不解析" in text
    assert "附件解析" in text


def test_zip_office_archive_explains_unsupported(exe: LocalExecution, tmp_path: Path) -> None:
    (tmp_path / "book.xlsx").write_bytes(b"PK\x03\x04" + b"\x00" * 20)
    text, _ = asyncio.run(exe.read_text("book.xlsx"))
    assert "ZIP/Office" in text
    assert "不解析" in text


def test_workspace_escape_still_rejected(exe: LocalExecution, tmp_path: Path) -> None:
    """闸门不得绕过工作区校验：越界路径先被拒绝。"""
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(ExecError):
        asyncio.run(exe.read_text(str(outside)))


def test_sniff_bytes_utf8_strict_detects_corruption() -> None:
    assert sniff_bytes("中文文本".encode()).kind == "text"
    assert sniff_bytes(b"\xff\xfe\x81broken").kind == "archive"


def test_long_chinese_text_truncated_at_probe_boundary_is_text() -> None:
    """P0 回归：64 字节头截断在汉字中间，不能误报二进制。"""
    head = ("中文" * 100).encode()[:64]  # 64 是 3 的倍数+1，正好切断一个汉字
    info = sniff_bytes(head)
    assert info.kind == "text", f"got {info}"


def test_bm_prefix_text_is_not_bmp() -> None:
    """P1 回归："BMW..." 这种文本不得因两字节 BM 签名被判成 BMP。"""
    info = sniff_bytes(b"BMW is a car brand, definitely text")
    assert info.kind == "text", f"got {info}"


def test_real_bmp_signature_still_detected() -> None:
    """真 BMP（DIB 头长 40）仍须识别，二次校验不误伤。"""
    head = bytearray(b"BM" + b"\x00" * 40)
    struct.pack_into("<I", head, 14, 40)  # BITMAPINFOHEADER
    struct.pack_into("<ii", head, 18, 3, 7)
    info = sniff_bytes(bytes(head))
    assert info.kind == "image" and "BMP" in info.label
    assert (info.width, info.height) == (3, 7)


def test_utf8_beats_extension_hint() -> None:
    """P1 回归：合法中文文本叫 .png 也按文本读，不单凭后缀。"""
    info = sniff_bytes("这是一段普通中文文本".encode(), ext=".png")
    assert info.kind == "text", f"got {info}"


# ---------------------------------------------------------------------------
# read_video 前置初筛：常见视频容器按文件头识别（不依赖 ffprobe）
# ---------------------------------------------------------------------------
_MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 40
_WEBM_HEAD = b"\x1a\x45\xdf\xa3\x01\x00\x00\x00\x00\x00\x00\x1f" + b"\x00" * 40
_AVI_HEAD = b"RIFF\x00\x00\x00\x00AVI LIST" + b"\x00" * 40
_FLV_HEAD = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00" * 40


@pytest.mark.parametrize(
    ("head", "label"),
    [
        (_MP4_HEAD, "MP4/MOV"),
        (_WEBM_HEAD, "WebM/MKV"),
        (_AVI_HEAD, "AVI"),
        (_FLV_HEAD, "FLV"),
    ],
    ids=["mp4", "webm", "avi", "flv"],
)
def test_video_containers_detected_by_magic(head: bytes, label: str) -> None:
    """视频容器走 magic 判定；MP4 的 ftyp 在偏移 4 且零字节是合法 UTF-8，必须先于文本探测。"""
    info = sniff_bytes(head)
    assert info.kind == "video", f"got {info}"
    assert label in info.label
    assert "read_video" in info.describe("clip")


def test_video_head_describe_points_to_read_video(exe: LocalExecution, tmp_path: Path) -> None:
    """read_file 读到视频：不返回乱码，说明这是视频并指向 read_video。"""
    (tmp_path / "clip.mp4").write_bytes(_MP4_HEAD)

    text, trunc = asyncio.run(exe.read_text("clip.mp4"))

    assert trunc is False
    assert "MP4/MOV 视频" in text
    assert "不是文本" in text and "read_video" in text
    assert "\ufffd" not in text


def test_video_extension_hint_when_signature_truncated() -> None:
    """文件头既不是文本也够不到 ftyp 时，视频扩展名做旁证。"""
    info = sniff_bytes(b"\xff\xfe\x81\x00cut", ext=".mp4")
    assert info.kind == "video", f"got {info}"
    assert info.label == "MP4 视频"


def test_text_renamed_to_mp4_is_still_text() -> None:
    """合法的中文文本叫 .mp4 也按文本读——后缀不能把文本判成视频。"""
    info = sniff_bytes("这其实是一段文字，只是改了后缀。".encode(), ext=".mp4")
    assert info.kind == "text", f"got {info}"
