"""输出截断与解码的小工具。

单独一个文件是为了让 `local.py`（一次性 run）与 `handles.py`（可观察句柄）
共用同一份规则：**截断必须报出被砍掉多少**，否则模型看到的是"不完整的输出
但以为完整"——它会把没说完的报错当成说完了。
"""

from __future__ import annotations

import codecs
from collections.abc import Callable


def truncate_middle(text: str, limit: int) -> tuple[str, bool]:
    """保留头尾、切掉中间：报错信息通常在尾部，进度信息通常在中部。"""
    if len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n…[{omitted} chars omitted]…\n{text[-tail:]}", True


class StreamDecoder:
    """把字节流增量解成文本。

    必须用增量解码器而不是 `chunk.decode()`：UTF-8 的一个汉字跨两个 4KB 读边界时，
    每块单独解码会得到两个 `�`，日志里看起来像设备返回了乱码。
    """

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, chunk: bytes) -> None:
        text = self._decoder.decode(chunk)
        if text:
            self._sink(text)

    def close(self) -> None:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._sink(tail)


__all__ = ["StreamDecoder", "truncate_middle"]
