"""项目约定加载器：把 `AGENTS.md` / `CLAUDE.md` 变成 system 的一部分。

没有它的时候，模型要知道"这个仓库怎么改"，只能靠用户每轮重复，或者它自己
`read_file` 去翻——翻不翻得中全看它猜得准不准。而 `prompt.py` 里的 `RULES`
是通用规则，一个字节都不认识当前项目。

三条设计取舍：

1. **从 cwd 往上逐级找，而不是只看 cwd。** 单仓库里 `AGENTS.md` 往往在根，
   而会话的 cwd 常在子目录；只看一层等于对绝大多数真实布局失效。
2. **越靠近 cwd 的排在越后面。** 模型读到最后看到的是最具体的那一份——
   与"外层是兜底、内层是特例"的直觉一致。预算不够时先丢外层，理由相同。
   唯一的例外是带关键约束的文件：它宁可超预算也不整份丢（见 `_load`）。
3. **每轮开头重读一次，而不是每一步。** 用户改完 `AGENTS.md`，下一轮就该生效；
   但每一步都重读会把一次编辑变成一串相同的 system 变化。`observe()` 是
   "这一轮开始了"的唯一信号，正好是重读的时机。

它是 `ContextSource` 而不是被 `PromptBuilder` 特判的：约定内容的更新频率、
信任级别和技能/记忆一样，都属于"外部注入"，走同一条通路才不会长出第二套规则。
"""

from __future__ import annotations

import os
from pathlib import Path

from universal_agent.agent.intelligence.prompting.prompt import (
    ContextSource,
    SourceBlock,
    has_critical_rule,
)

# `AGENTS.md` 优先：同一层里两份同时存在时，后者是给别的工具看的别名。
DEFAULT_FILENAMES = ("AGENTS.md", "CLAUDE.md")
# 单个文件的上限。一份 200KB 的约定文件塞进每一轮的 system，比没有它更糟：
# 它会把真正重要的那二十行稀释掉，而且每一步都按全价重算。
DEFAULT_MAX_FILE_CHARS = 8_000
DEFAULT_MAX_TOTAL_CHARS = 24_000
# 往上找几层。8 层足够跨过 `src/pkg/module` 这种深度，又不至于一路爬到 `/`
# 把 `~/AGENTS.md` 这类与本项目无关的东西吸进来。
DEFAULT_MAX_LEVELS = 8


class AgentsMdSource(ContextSource):
    name = "agents_md"

    def __init__(
        self,
        root: str | Path,
        *,
        filenames: tuple[str, ...] = DEFAULT_FILENAMES,
        max_file_chars: int = DEFAULT_MAX_FILE_CHARS,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
        max_levels: int = DEFAULT_MAX_LEVELS,
    ) -> None:
        self._root = Path(root)
        self._filenames = filenames
        self._max_file_chars = max_file_chars
        self._max_total = max_total_chars
        self._max_levels = max_levels
        self._cache: SourceBlock | None = None
        self._loaded = False

    # —— ContextSource ——

    def observe(self, text: str) -> None:
        """每轮开头让自己失效，下一次 `contribute()` 重新读盘。"""
        self._loaded = False
        self._cache = None

    def contribute(self) -> SourceBlock | None:
        if not self._loaded:
            self._cache = self._load()
            self._loaded = True
        return self._cache

    # —— 内部 ——

    def _load(self) -> SourceBlock | None:
        files = self._discover()
        if not files:
            return None

        # 近的优先占预算：外层是兜底，内层是本项目的实际约定。
        chosen: list[tuple[Path, str]] = []
        dropped: list[Path] = []
        forced: list[Path] = []
        used = 0
        for path in files:
            text = self._read(path)
            if text is None:
                continue
            room = self._max_total - used
            # 放不下就整份丢掉，**不截半句**：砍到一半的约定比没有更误导
            # （"禁止改 dist/" 被砍成"禁止改"就是这个下场）。单文件的上限
            # 由 `max_file_chars` 管，两件事分开。
            #
            # 但"整份丢"有一个例外：文件里带着关键约束（禁止 / 必须 / 只能…）时不许丢。
            # 这份预算是按字数算的，而约束的价值不按字数算——少一份普通说明，模型只是
            # 多问一句；少一条"别动 dist/"，它会真的去改。判不出有没有约束时按"有"处理，
            # 也就是宁可超预算也不丢：超预算是响亮的，丢约束是静默的。
            if len(text) > room:
                if not has_critical_rule(text):
                    dropped.append(path)
                    continue
                forced.append(path)
            chosen.append((path, text))
            used += len(text)
        if not chosen:
            return None

        # 输出按"远 → 近"排列：越靠后越具体，模型读到最后看到的就是本目录的规矩。
        chosen.reverse()
        parts = [f"### {self._label(path)}\n{text}" for path, text in chosen]
        if dropped:
            names = "、".join(self._label(path) for path in dropped)
            parts.insert(0, f"（因预算省略了：{names}）")
        if forced:
            names = "、".join(self._label(path) for path in forced)
            parts.insert(
                0,
                f"（以下文件因含关键约束而超预算保留：{names}，请勿据此假设预算未超）",
            )
        title = f"项目约定（{chosen[-1][0].name}）"
        return SourceBlock(title=title, body="\n\n".join(parts))

    def _discover(self) -> list[Path]:
        """从 cwd 往上逐层找，返回 **近 → 远** 的顺序。"""
        found: list[Path] = []
        try:
            current = self._root.resolve()
        except OSError:  # pragma: no cover - 盘符消失等极端情况
            return found
        for _ in range(self._max_levels):
            for name in self._filenames:
                candidate = current / name
                if candidate.is_file():
                    found.append(candidate)
                    # 同一层只用一份：两套约定同时注入会互相矛盾，
                    # 而模型没有办法判断哪份优先。
                    break
            parent = current.parent
            if parent == current:
                break
            current = parent
        return found

    def _read(self, path: Path) -> str | None:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # 读不到就当没有：一个坏掉的文件不该让整个会话起不来。
            return None
        text = text.strip()
        if not text:
            return None
        if len(text) > self._max_file_chars:
            cut = text[: self._max_file_chars].rstrip()
            text = f"{cut}\n…（已截断，原文件 {len(text)} 字）"
        return text

    def _label(self, path: Path) -> str:
        """给人看的短路径：`AGENTS.md` / `../AGENTS.md`，而不是一长串绝对路径。"""
        try:
            return os.path.relpath(path, self._root).replace(os.sep, "/")
        except ValueError:  # pragma: no cover - Windows 跨盘符
            return str(path)


__all__ = [
    "DEFAULT_FILENAMES",
    "DEFAULT_MAX_FILE_CHARS",
    "DEFAULT_MAX_LEVELS",
    "DEFAULT_MAX_TOTAL_CHARS",
    "AgentsMdSource",
]
