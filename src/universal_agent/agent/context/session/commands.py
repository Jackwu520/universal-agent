"""斜杠命令：用户给自己留的开关，不经过模型。

为什么要有这条路：`update_goal` 的 `clear` 只有模型能调，而"换话题"这个判断
**恰恰是用户才知道的**——用户说"先不管这个"，模型可能选择继续做完，于是旧目标
留下来拖住后面十轮对话。这是最初那个"和它说换题了，它还在讲老主题"的成因。
命令让用户能自己把这根线剪断，不必先说服模型。

为什么只认**已知命令**：`/` 开头的东西大多数是用户真在打的字（路径 `/usr/bin`、
除号 `/`），把未知的 `/xxx` 也吃掉会让"我说的话去哪儿了"变成新的谜团。宁可放过，
让模型看到——它至少会回一句。

为什么解析在 session 而不是 product：命令是**会话的动作**（改目标、看计划），
不是 HTTP 的事。产品层只负责把 `Command` 翻译成事件，CLI / 桌面 / 测试共用同一条路径。
"""

from __future__ import annotations

from dataclasses import dataclass

from universal_agent.agent.kernel.types.goal import Goal

# 已知命令。加新命令只改 `_KNOWN` 与 `run`，`parse` 不用动。
GOAL = "goal"
HELP = "help"

_KNOWN = frozenset({GOAL, HELP})

_HELP_TEXT = """可用命令：
/goal         查看当前目标
/goal clear   清除当前目标（用户换了话题、或这件事不做了）
/help         显示这段说明

除命令外的任何文字都照常发给模型。"""


@dataclass(frozen=True, slots=True)
class Command:
    """一条**已识别**的命令。`args` 保留原样（含空格），由处理函数自己决定怎么解释。"""

    name: str
    args: str = ""

    @property
    def text(self) -> str:
        """命令的规范写法，用于回显与日志。"""
        return f"/{self.name} {self.args}".rstrip()


def parse(text: str) -> Command | None:
    """识别命令；不是命令、或不是**已知**命令时返回 None。

    只认整行以 `/` 开头：`看下 /usr/bin 里有什么` 是一句话，不是命令。
    命令名大小写不敏感（`/GOAL` 也认），参数不动——文件名可能大小写敏感。
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped[1:].partition(" ")
    name = head.lower()
    if name not in _KNOWN:
        return None
    return Command(name=name, args=rest.strip())


@dataclass(frozen=True, slots=True)
class CommandResult:
    """执行结果。

    `operation` 非空表示目标真的变了，调用方据此决定要不要落一条 `goal/change`。
    `goal` 是**执行后**的状态；墓碑要用执行前的那个，调用方本来就拿着它。
    """

    text: str
    goal: Goal | None
    operation: str | None = None


def run(command: Command, goal: Goal | None) -> CommandResult:
    """执行命令，返回「给人看的一句话」与「执行后的目标」。

    纯函数：不写日志、不发事件。调用方拿返回值去落盘与广播——这样同一段对话
    逻辑在"有日志"和"没日志"（测试、预览）的场合都成立。
    """
    if command.name == HELP:
        return CommandResult(_HELP_TEXT, goal)
    if command.name == GOAL:
        return _run_goal(command.args, goal)
    return CommandResult(f"未知命令：/{command.name}", goal)  # pragma: no cover - parse 已挡住


def _run_goal(args: str, goal: Goal | None) -> CommandResult:
    sub = args.split(" ")[0].lower() if args else ""
    if not sub:
        return CommandResult(describe(goal), goal)
    if sub == "clear":
        if goal is None:
            # 说"本来就没有"比说"已清除"诚实：后者会让人以为刚才有东西被删掉了。
            return CommandResult("当前没有目标，无需清除。", None)
        return CommandResult(
            f"已清除目标（{goal.id}）：{_clip(goal.objective)}", None, operation="clear"
        )
    return CommandResult(
        f"/goal 只认 clear，或用 /goal 查看当前目标。收到的是：{sub}", goal
    )


def describe(goal: Goal | None) -> str:
    """当前目标的一句话描述。面向人，和工具里那份面向模型的渲染刻意不同。"""
    if goal is None:
        return "当前没有目标。"
    lines = [
        f"目标：{goal.objective}",
        f"状态：{goal.phase}（修订 {goal.revision}）",
        # 这两个数字现在只是记录：没有 Task Driver，就没有"自己往下跑"这回事。
        # 写成"已续跑 X/Y 轮"会让人以为它在后台推，然后等一个不会来的结果。
        f"续跑：已记录 {goal.rounds_started}/{goal.max_rounds} 轮（仅记录，当前不会自动续跑）",
    ]
    if goal.blocker:
        lines.append(f"卡在：{goal.blocker}")
    lines.append("/goal clear 可以清除它。")
    return "\n".join(lines)


def _clip(text: str, limit: int = 60) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


__all__ = ["GOAL", "HELP", "Command", "CommandResult", "describe", "parse", "run"]
