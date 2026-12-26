"""大输出落盘（spill）：把超长的工具结果写到上下文之外，回一个定位符。

为什么必须有它。现在的 `truncate_middle` 是诚实的截断——明确写出省略了多少字节——
但**内容真的丢了**。`grep` 扫全仓、`cat` 一个日志、未来的截图与 UI 树，都会撞上这堵墙。
模型看到"中间省略 128000 字符"之后唯一的补救办法是换个命令再跑一遍，然后再次被截断。

为什么落工作区内。写在 `.ua/spill/` 而不是用户数据目录，因为**模型已经有 `read_file`**，
能直接读回来。放到数据目录就得多一个读取工具，等于让模型多学一条命令，而收益为零。
代价是它占工作区磁盘——`.ua` 已在 `.gitignore` 与搜索隐藏列表里，不会被 `grep` 扫到。

为什么失败要保留原结果。落盘失败（磁盘满、权限、路径过长）时必须退回"原始长文本"，
而不是"落盘失败"四个字：模型宁可看到被上下文截断的内容，也不能什么都看不到。
这是照 DSH `spill-policy` 的取舍：storage 出错不改变工具结论。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from universal_agent.kernel.fs import atomic_write_text

_LOGGER = logging.getLogger(__name__)

# 文件名里的工具名只保留安全字符：MCP 工具名可能带 `:` 或空格，直接拼路径在
# Windows 上会静默变成一个奇怪的文件，或者直接失败。
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class SpillRef:
    """落盘结果。`path` 是相对工作区根的路径，模型可以直接 `read_file`。"""

    path: str
    chars: int
    bytes: int


class SpillStore:
    def __init__(
        self,
        root: Path,
        *,
        workspace_root: Path | None = None,
        max_inline_chars: int = 6_000,
        preview_lines: int = 40,
    ) -> None:
        self._root = root
        self._workspace = (workspace_root or root).resolve()
        self._max_inline = max_inline_chars
        self._preview_lines = preview_lines

    @property
    def max_inline_chars(self) -> int:
        return self._max_inline

    def should_spill(self, content: str) -> bool:
        return len(content) > self._max_inline

    def is_spill_path(self, path: str) -> bool:
        """判断 read_file 的目标是否为本治理层写出的 spill 文件。

        读 spill 文件的结果如果再次落盘，会形成"读文件→落盘→再读"的嵌套链，
        模型永远拿不到原始内容。这里只认本 store 根目录下的路径。
        """
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self._workspace / candidate
        try:
            candidate.resolve().relative_to(self._root.resolve())
        except (ValueError, OSError):
            return False
        return True

    async def write(
        self, content: str, *, session_id: str, call_id: str, tool: str
    ) -> SpillRef | None:
        """写盘并返回引用。返回 None 表示没写成——调用方必须保留原始文本。"""
        safe_tool = _UNSAFE.sub("_", tool)[:40] or "tool"
        folder = self._root / _UNSAFE.sub("_", session_id)
        name = f"{_UNSAFE.sub('_', call_id)}__{safe_tool}.txt"
        target = folder / name
        try:
            await asyncio.to_thread(_write, target, content)
        except OSError as exc:
            _LOGGER.warning("spill failed for %s: %s", target, exc)
            return None
        return SpillRef(
            path=_display(target, self._workspace),
            chars=len(content),
            bytes=len(content.encode("utf-8")),
        )

    def preview(self, content: str) -> str:
        lines = content.splitlines()
        head = lines[: self._preview_lines]
        text = "\n".join(head)
        if len(lines) > self._preview_lines:
            text += f"\n…（共 {len(lines)} 行，仅显示前 {self._preview_lines} 行）"
        return text

    def render(self, ref: SpillRef, preview: str) -> str:
        """回给模型的文本：先说清去哪儿拿，再给能立刻用的那部分。

        指引必须**只承诺真实存在的能力**。这里不写"用 grep 搜这个文件"——`grep` 工具会跳过
        `.ua` 目录（那是运行数据，不该污染项目搜索），所以那句话是假的。模型照着做会得到
        "0 处命中"，然后开始怀疑是不是路径写错了，白白烧掉几个 step。
        """
        return (
            f"[结果过长（{ref.chars} 字符 / {ref.bytes} 字节），全文已落盘]\n"
            f"路径：{ref.path}（工作区内的相对路径，可直接 read_file）\n\n"
            f"前 {self._preview_lines} 行预览：\n{preview}\n\n"
            f"（需要后面的内容就 read_file 同一个路径，用 offset/limit 分段读）"
        )


def _write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, content)


def _display(target: Path, workspace: Path) -> str:
    """统一用 `/`：Windows 的反斜杠进模型上下文后，它拼回路径时会多一次转义。"""
    try:
        return target.resolve().relative_to(workspace).as_posix()
    except ValueError:
        return target.as_posix()


__all__ = ["SpillRef", "SpillStore"]
