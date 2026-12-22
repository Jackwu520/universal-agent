"""输出截断与解码的小工具。

单独一个文件是为了让 `local.py`（一次性 run）与 `handles.py`（可观察句柄）
共用同一份规则：**截断必须报出被砍掉多少**，否则模型看到的是"不完整的输出
但以为完整"——它会把没说完的报错当成说完了。

解码还有一个同样致命的口径问题：cmd 内建命令与控制台程序往**管道**里写的
字节取决于控制台输出代码页（中文 Windows 默认 GBK/936；start.bat 显式
`chcp 936`；系统级 UTF-8 时 65001），而 git/node/Python 等写 UTF-8。固定按
一种解码必然弄坏另一种——固定 UTF-8 时 GBK 中文全变 `�`，模型读到乱码就
判失败、换命令重试。所以 `StreamDecoder` 默认**探测**：先按 UTF-8 严格校验，
出现非法字节立即整段切到控制台代码页重解；`encoding=` 参数或环境变量
`UA_SHELL_ENCODING` 可以跳过探测强制指定。
"""

from __future__ import annotations

import codecs
import os
from collections.abc import Callable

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

    cmd 内建与控制台程序往管道里写的是**控制台输出代码页**：有控制台时由 `chcp`
    决定（start.bat 显式 `chcp 936` → 936/GBK），无控制台（pythonw 后端）的子进程
    回落 OEM 代码页。所以数据源用 `GetConsoleOutputCP`，无控制台再用 `GetOEMCP`。
    不能用 `GetACP`/`locale.getpreferredencoding`：系统级 UTF-8（ACP=65001）机器
    上它们返回 utf-8，GBK 兜底会失效——本机实测如此。65001 本身就是 UTF-8，
    无需兜底，直接返回 utf-8。
    """
    if os.name != "nt":
        return "utf-8"
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:  # pragma: no cover - 仅 Windows 存在
            return "cp936"
        kernel32 = windll.kernel32
        codepage = int(kernel32.GetConsoleOutputCP())
        if codepage <= 0:  # 无控制台：子进程回落 OEM 代码页
            codepage = int(kernel32.GetOEMCP())
    except Exception:  # pragma: no cover - 拿不到代码页时按最常见中文环境兜底
        return "cp936"
    if codepage <= 0:  # pragma: no cover - 两个 API 都失败
        return "cp936"
    if codepage == 65001:
        return "utf-8"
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

    自动模式（默认）分两个阶段，**流式契约优先**（后台命令靠增量 cursor 读输出，
    探测不得扣留 ASCII——这正是 L2 抓出来的第一版缺陷）：

    - **探测**：ASCII 快车道 + 小 pending 区。ASCII 字节在所有候选编码里都是完整
      单字节字符，且纯 ASCII 前缀不可能是 GBK 双字节的尾字节——所以**立即交付**，
      不等提交。遇到第一个高位字节（≥0x80）进入 pending：它可能是 UTF-8 多字节
      序列的头，也可能是 GBK 双字节的头。用 UTF-8 严格增量解码器裁决 pending：
      非法续字节（GBK 的 ASCII 尾字节是典型形态）→ 切系统代码页；合法完成非
      ASCII 序列 → 过**碰撞裁决**（部分 GBK 字节恰好是合法 UTF-8 的希腊/西里尔
      字母，如 `系统` → `ϵͳ`，按可信字符占比择优）。pending 区最多几字节就能
      裁决，流式延迟可忽略。提交时用胜出编码的 `errors="replace"` 增量解码器从
      pending 原始字节整段重解——ASCII 已交付且在两种编码下等价，重解不重不漏。
    - **提交后**：固定一种编码，非法字节按 `replace` 容错（与旧行为一致）。

    已知边界：真正的希腊/西里尔/拉丁扩展文本 UTF-8 输出会被碰撞裁决误判成 GBK
    （中文环境里这类输出远少于 GBK 命令输出，且裁决打平偏向 UTF-8）；遇到请设
    `UA_SHELL_ENCODING` 强制指定。
    """

    def __init__(self, sink: Callable[[str], None], *, encoding: str | None = None) -> None:
        self._sink = sink
        override = (encoding or os.environ.get("UA_SHELL_ENCODING", "")).strip()
        self._probing = not override
        if override:
            self._decoder = codecs.getincrementaldecoder(override)(errors="replace")
        else:
            self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._pending = bytearray()
        self._seen_high = False

    def feed(self, chunk: bytes) -> None:
        if not self._probing:
            text = self._decoder.decode(chunk)
            if text:
                self._sink(text)
            return
        if not self._seen_high:
            # ASCII 快车道：本 chunk 里第一个高位字节之前的部分立即交付（见类文档）。
            split = len(chunk)
            for i, byte in enumerate(chunk):
                if byte >= 0x80:
                    split = i
                    break
            if split:
                self._sink(chunk[:split].decode("ascii"))
            rest = chunk[split:]
            if not rest:
                return
            self._seen_high = True
        else:
            rest = chunk
        # 探测解码器有状态：只喂新增字节（pending 只存原始字节，供提交时整段重解）。
        self._pending += rest
        try:
            text = self._decoder.decode(rest)
        except UnicodeDecodeError:
            self._commit(fallback_encoding())
            return
        if text and not text.isascii():
            self._commit(_pick_encoding(bytes(self._pending), text))

    def _commit(self, encoding: str) -> None:
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self._probing = False
        text = self._decoder.decode(bytes(self._pending))
        self._pending.clear()
        if text:
            self._sink(text)

    def close(self) -> None:
        if self._probing:  # pending 里至多半截多字节序列：按 UTF-8 收尾出替换符
            self._commit("utf-8")
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._sink(tail)


__all__ = ["StreamDecoder", "fallback_encoding", "truncate_middle"]
