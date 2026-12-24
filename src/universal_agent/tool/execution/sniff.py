"""读文件前的类型探测：不让二进制以乱码形态混进文本协议。

背景（A02）：``LocalExecution.read_text`` 过去直接 ``read_bytes().decode('utf-8',
errors='replace')``。PNG 被替换解码成乱码，``splitlines()`` 再把它切成大量伪"行"，
于是模型看到"共 601 行、可用 offset 续读"却拿不到任何可用信息。

本模块只回答一个问题：**这批字节能不能当文本读？** 三条原则：

1. **签名优先。** PNG/JPEG/GIF/WebP/BMP/PDF/ZIP(OOXML) 与常见视频容器
   （MP4/MOV 的 `ftyp`、WebM/MKV 的 EBML、AVI、FLV）都有稳定的 magic bytes；
   文件改名也骗不过签名——这是"不得仅凭后缀判断"的落地方式。
2. **UTF-8 探测先于扩展名。** 签名未命中时先做严格 UTF-8 探测（用增量解码器
   容忍 64 字节边界截断的多字节字符）：合法中文文本即使叫 `.png` 也按文本读。
   扩展名/MIME 只在字节已确定不是文本后才做旁证——绝不单凭后缀判二进制。
3. **不改协议、不解码图片。** 返回的 ``BinaryInfo`` 只描述类型/尺寸/引用，
   由调用方拼成一段可读文字。图片仍走既有的图片链路（ImageBlock），这里不碰。

放在 ``tool/execution`` 内部：``tool``(rank 3) 不能 import ``attachment``(rank 9)，
所以签名表与图片头解析在这里自成一份轻量实现，不反向依赖高层域。
"""

from __future__ import annotations

import codecs
import struct
from dataclasses import dataclass

# 探测只读头部这么多字节——足够覆盖所有签名与图片尺寸字段，避免大文件整读。
PROBE_BYTES = 64

# 签名 → (规范类型, 说明)。顺序无关（各自前缀互不重叠）。
_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image", "PNG 图片"),
    (b"\xff\xd8\xff", "image", "JPEG 图片"),
    (b"GIF87a", "image", "GIF 图片"),
    (b"GIF89a", "image", "GIF 图片"),
    (b"BM", "image", "BMP 图片"),
    (b"RIFF", "image", "WebP 图片"),  # 需再核对偏移 8 的 WEBP 标记
    (b"%PDF-", "document", "PDF 文档"),
    (b"PK\x03\x04", "archive", "ZIP/Office 文档（docx/xlsx 等）"),
    (b"\x1f\x8b", "archive", "GZIP 压缩包"),
    (b"BZh", "archive", "BZIP2 压缩包"),
    (b"7z\xbc\xaf\x27\x1c", "archive", "7-Zip 压缩包"),
    (b"Rar!\x1a\x07", "archive", "RAR 压缩包"),
)

# 扩展名旁证：签名没命中时，仅凭扩展名也能识别二进制（如截断的 PNG）。
_EXT_KIND: dict[str, tuple[str, str]] = {
    ".png": ("image", "PNG 图片"),
    ".jpg": ("image", "JPEG 图片"),
    ".jpeg": ("image", "JPEG 图片"),
    ".gif": ("image", "GIF 图片"),
    ".webp": ("image", "WebP 图片"),
    ".bmp": ("image", "BMP 图片"),
    ".mp4": ("video", "MP4 视频"),
    ".m4v": ("video", "MP4 视频"),
    ".mov": ("video", "MOV 视频"),
    ".webm": ("video", "WebM 视频"),
    ".mkv": ("video", "MKV 视频"),
    ".avi": ("video", "AVI 视频"),
    ".flv": ("video", "FLV 视频"),
    ".wmv": ("video", "WMV 视频"),
    ".mpg": ("video", "MPEG 视频"),
    ".mpeg": ("video", "MPEG 视频"),
    ".3gp": ("video", "3GP 视频"),
    ".ts": ("video", "MPEG-TS 视频"),
    ".pdf": ("document", "PDF 文档"),
    ".docx": ("document", "Word 文档（docx）"),
    ".xlsx": ("document", "Excel 文档（xlsx）"),
    ".xls": ("document", "Excel 文档（xls）"),
    ".zip": ("archive", "ZIP 压缩包"),
    ".gz": ("archive", "GZIP 压缩包"),
    ".7z": ("archive", "7-Zip 压缩包"),
    ".rar": ("archive", "RAR 压缩包"),
}

# `read_video` 用来初筛"这是不是可能为视频"的扩展名旁证（最终由 ffprobe 判定）。
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    ext for ext, (kind, _label) in _EXT_KIND.items() if kind == "video"
)


def video_container_label(head: bytes) -> str | None:
    """按文件头识别常见视频容器；看不懂返回 None（不替代 ffprobe 的解码判定）。

    MP4/MOV 的 `ftyp` 在偏移 4（前面是 4 字节 box 长度），所以不能走前缀式
    `_SIGNATURES` 循环；AVI 与 WebP 共享 `RIFF` 前缀，靠偏移 8 的 `AVI ` 区分。
    """
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "MP4/MOV 视频"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "WebM/MKV 视频"
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return "AVI 视频"
    if head.startswith(b"FLV\x01"):
        return "FLV 视频"
    return None


@dataclass(frozen=True, slots=True)
class BinaryInfo:
    """探测结果：``kind`` 为 text 时没有 ``note``，调用方照常解码。"""

    kind: str  # text | image | video | document | archive
    label: str = ""
    width: int | None = None
    height: int | None = None

    def describe(self, path: str) -> str:
        """给模型的一段可读说明——明确"这不是文本"以及能怎么办。"""
        size = f"，尺寸 {self.width}×{self.height}" if self.width and self.height else ""
        head = f"{self.label}（{path}）{size}"
        if self.kind == "image":
            return (
                f"{head}。这是图片文件，不是文本；read_file 不返回二进制乱码。"
                "请改用 read_image 工具查看（需要模型支持图片输入；"
                "聊天窗口直接附图也可以）。"
            )
        if self.kind == "video":
            return (
                f"{head}。这是视频文件，不是文本；read_file 不解析视频画面。"
                "请改用 read_video 工具查看（用本机 ffmpeg 均匀抽帧成图片交给模型，"
                "需要模型支持图片输入）。"
            )
        if self.kind == "document":
            return (
                f"{head}。这是文档，不是纯文本；read_file 不解析其二进制格式。"
                "请走附件解析或相应的文档工具读取内容。"
            )
        return (
            f"{head}。这是压缩包，不是纯文本；read_file 不解析其二进制格式。"
            "请先用解压工具展开，再读取其中的文本文件。"
        )


def _image_size(head: bytes, kind: str) -> tuple[int | None, int | None]:
    """从头部读像素尺寸；读不到就返回 (None, None)，绝不让探测本身失败。"""
    try:
        if kind == "image" and head.startswith(b"\x89PNG\r\n\x1a\n"):
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
        if kind == "image" and head.startswith(b"\xff\xd8\xff"):
            # JPEG：扫描 SOFn 段取宽高。
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                marker = head[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
                    h, w = struct.unpack(">HH", head[i + 5 : i + 9])
                    return int(w), int(h)
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seglen = struct.unpack(">H", head[i + 2 : i + 4])[0]
                i += 2 + seglen
        if kind == "image" and head.startswith((b"GIF87a", b"GIF89a")):
            w, h = struct.unpack("<HH", head[6:10])
            return int(w), int(h)
        if kind == "image" and head.startswith(b"BM") and len(head) >= 26:
            w, h = struct.unpack("<ii", head[18:26])
            return int(abs(w)), int(abs(h))
        if kind == "image" and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            if head[12:16] == b"VP8X" and len(head) >= 30:
                w = int.from_bytes(head[24:27], "little") + 1
                h = int.from_bytes(head[27:30], "little") + 1
                return w, h
            if head[12:16] == b"VP8 " and len(head) >= 30:
                w, h = struct.unpack("<HH", head[26:30])
                return int(w & 0x3FFF), int(h & 0x3FFF)
    except (struct.error, IndexError, ValueError):
        pass
    return None, None


def sniff_bytes(head: bytes, *, ext: str = "") -> BinaryInfo:
    """按 签名 → 扩展名旁证 → 严格 UTF-8 的顺序判定。

    ``head`` 只需文件前 ``PROBE_BYTES`` 字节；空文件按文本处理（解码结果为空串）。
    """
    if not head:
        return BinaryInfo("text")

    # 1) 签名命中即判二进制。短签名要二次校验，避免普通文本误伤：
    #    RIFF 也可能是 WAV/AVI；"BM" 开头的 "BMW..." 不是 BMP。
    for magic, kind, label in _SIGNATURES:
        if not head.startswith(magic):
            continue
        if magic == b"RIFF" and head[8:12] != b"WEBP":
            continue
        if magic == b"BM":
            # BMP 头部 14:18 是 DIB 头长度，规范值 40/108/124；文本里不会碰巧是这些值。
            if len(head) < 18 or struct.unpack_from("<I", head, 14)[0] not in (40, 108, 124):
                continue
        w, h = _image_size(head, kind)
        return BinaryInfo(kind, label, w, h)

    # 1b) 视频容器：magic 不在文件开头（MP4 的 ftyp 在偏移 4），单独判定。
    #     必须放在 UTF-8 探测之前——"ftyp" + 零字节是合法 UTF-8，会被误判成文本。
    video_label = video_container_label(head)
    if video_label is not None:
        return BinaryInfo("video", video_label)

    # 2) 严格 UTF-8 探测，优先于扩展名旁证——"不得仅凭后缀判断"。
    #    边界处理：head 只有 64 字节，可能把一个多字节汉字截断在末尾；
    #    用增量解码器（final=False），被截断的尾字节先缓存而不是报错。
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        decoder.decode(head, final=False)
    except UnicodeDecodeError:
        pass  # 真二进制：落到下面的扩展名旁证 / 兜底
    else:
        return BinaryInfo("text")

    # 3) 字节确定不是文本后，扩展名/MIME 旁证才有意义（如被截断的 PNG 头）。
    hint = _EXT_KIND.get(ext.lower())
    if hint is not None:
        kind, label = hint
        w, h = _image_size(head, kind)
        return BinaryInfo(kind, label, w, h)
    return BinaryInfo("archive", "无法识别的二进制文件")


__all__ = [
    "PROBE_BYTES",
    "VIDEO_EXTENSIONS",
    "BinaryInfo",
    "sniff_bytes",
    "video_container_label",
]
