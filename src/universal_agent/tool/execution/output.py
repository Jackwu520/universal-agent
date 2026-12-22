"""输出截断与解码的小工具。

单独一个文件是为了让 `local.py`（一次性 run）与 `handles.py`（可观察句柄）
共用同一份规则：**截断必须报出被砍掉多少**，否则模型看到的是"不完整的输出
但以为完整"——它会把没说完的报错当成说完了。

解码还有一个同样致命的口径问题（2026-12-21 真实故障）：cmd 内建命令与控制台
程序往**管道**里写的是系统 ANSI 代码页（中文 Windows = GBK/cp936），而
git/node/Python 等写 UTF-8。固定按一种解码必然弄坏另一种——旧的固定 UTF-8
把 GBK 中文全解成 `�`，模型读到乱码就判失败、换命令重试。所以 `StreamDecoder`
默认**探测**：先按 UTF-8 严格校验，出现非法字节立即整段切到系统代码页重解；
`encoding=` 参数或环境变量 `UA_SHELL_ENCODING` 可以跳过探测强制指定。
"""

from __future__ import annotations

import codecs
import os
from collections.abc import Callable

# 探测期缓冲上限：纯 ASCII 前缀在两种编码下等价，攒够这么多字节还没有出现
# 非 ASCII 就按 UTF-8 提交（再等下去只拖延迟，不会更准）。
_PROBE_COMMIT_BYTES = 65_536

# 可信字符区间：ASCII、CJK 统一表意/扩展 A、日文假名、韩文谚文、CJK 标点与全角。
# GBK 字节被硬按 UTF-8 解出的典型产物是希腊/西里尔字母——正好不在这些区间里。
_TRUSTED_RANGES: tuple[tuple[int, int], ...] = (
    (0x0000, 0x007F),
    (0x3000, 0x303F),
    (0x3040, 0x30FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xAC00, 0xD7AF),
    (0xFF00, 0xFFEF),
)


def _plausibility(text: str) -> float:
    """可信字符占比：GBK 碰撞解出的希腊/西里尔文得分趋近 0，真中文/日文接近 1。"""
    if not text:
        return 0.0
    good = sum(1 for ch in text if any(lo <= ord(ch) <= hi for lo, hi in _TRUSTED_RANGES))
    return good / len(text)


def truncate_middle(text: str, limit: int) -> tuple[str, bool]:
    """保留头尾、切掉中间：报错信息通常在尾部，进度信息通常在中部。"""
    if len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n…[{omitted} chars omitted]…\n{text[-tail:]}", True


def fallback_encoding() -> str:
    """探测失败时的兜底编码。

    cmd 内建与控制台程序写管道用的是系统 ANSI 代码页（`GetACP`，中文 Windows
    = 936/GBK）。不能用 `locale.getpreferredencoding`：Python 开 UTF-8 模式时
    它返回 `utf-8`，会退化回老的乱码行为。cmd 只认系统代码页。
    """
    if os.name != "nt":
        return "utf-8"
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:  # pragma: no cover - 仅 Windows 存在
            return "cp936"
        codepage = int(windll.kernel32.GetACP())
    except Exception:  # pragma: no cover - 拿不到代码页时按最常见中文环境兜底
        return "cp936"
    try:
        return codecs.lookup(f"cp{codepage}").name
    except LookupError:  # pragma: no cover - 未知代码页
        return "cp936"


def _pick_encoding(raw: bytes, utf8_text: str) -> str:
    """合法 UTF-8 的非 ASCII 文本仍可能是 GBK 碰撞：`系统` 的 GBK 字节
    （`cfb5 cdb3`）恰好是希腊字母 `ϵͳ` 的合法 UTF-8，严格校验探不出来。
    两种编码各解一遍，按可信字符占比择优；打平偏向 UTF-8（现代工具默认）。"""
    other = fallback_encoding()
    if other == "utf-8":
        return "utf-8"
    other_text = raw.decode(other, errors="replace")
    return other if _plausibility(other_text) > _plausibility(utf8_text) else "utf-8"


class StreamDecoder:
    """把字节流增量解成文本，自动适配 GBK / UTF-8 混杂的 Windows 管道世界。

    必须用增量解码器而不是 `chunk.decode()`：UTF-8 的一个汉字跨两个 4KB 读边界时，
    每块单独解码会得到两个 `�`，日志里看起来像设备返回了乱码。

    自动模式（默认）分两个阶段：

    - **探测**：UTF-8 严格增量解码器只当"合法性探测器"，期间不向 sink 交付任何
      文本，原始字节全部攒在 `_held`。出现非法字节序列（GBK 双字节的典型形态）
      → 直接切兜底编码；出现合法非 ASCII → 还要过一次**碰撞裁决**（`_pick_encoding`，
      因为部分 GBK 字节恰好是合法 UTF-8 的希腊/西里尔字母，如 `系统` → `ϵͳ`）；
      纯 ASCII 攒到 `_PROBE_COMMIT_BYTES` → 按 UTF-8 提交。提交时用胜出编码的
      `errors="replace"` 增量解码器从 `_held` 整段重解——探测期没交付过任何文本，
      所以重解不重不漏，跨 chunk 的多字节序列也不会在提交边界丢状态。
    - **提交后**：固定一种编码，非法字节按 `replace` 容错（与旧行为一致）。

    已知边界：纯 ASCII 超过探测上限后才出现的 GBK 文本会按 UTF-8 出替换符
    （MSBuild 这类"大量 ASCII 进度 + 中文报错"的极端情况）；真正的希腊/西里尔
    文本 UTF-8 输出会被误判成 GBK（中文环境里两者都远少于 GBK 命令输出）；
    遇到这类情况请设 `UA_SHELL_ENCODING` 强制指定。
    """

    def __init__(self, sink: Callable[[str], None], *, encoding: str | None = None) -> None:
        self._sink = sink
        override = (encoding or os.environ.get("UA_SHELL_ENCODING", "")).strip()
        self._probing = not override
        if override:
            self._decoder = codecs.getincrementaldecoder(override)(errors="replace")
        else:
            self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._held = bytearray()

    def feed(self, chunk: bytes) -> None:
        if not self._probing:
            text = self._decoder.decode(chunk)
            if text:
                self._sink(text)
            return
        self._held += chunk
        try:
            text = self._decoder.decode(chunk)
        except UnicodeDecodeError:
            self._commit(fallback_encoding())
            return
        if text and not text.isascii():
            self._commit(_pick_encoding(bytes(self._held), text))
        elif len(self._held) >= _PROBE_COMMIT_BYTES:
            self._commit("utf-8")

    def _commit(self, encoding: str) -> None:
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self._probing = False
        text = self._decoder.decode(bytes(self._held))
        self._held.clear()
        if text:
            self._sink(text)

    def close(self) -> None:
        if self._probing:  # 全程没出现非 ASCII：按 UTF-8 收尾（与 ASCII 等价）
            self._commit("utf-8")
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._sink(tail)


__all__ = ["StreamDecoder", "fallback_encoding", "truncate_middle"]
