"""Profile：把"这个 Agent 装了什么"写成一份数据，而不是一个子类。

为什么不是 `HomeAgent(Agent)`：两个类的差异 100% 是配置——工具集、prompt 片段、
策略、store 的取值。loop 一样、step 一样、tool call 一样。为纯配置差异造子类，
是把继承当 if-else 用，而且每加一个领域就多一个类。

为什么也不是"Agent + 模块列表"：那会让 `Agent` 持有模块并调用它们的钩子，
Core 迟早要懂"模块是什么、按什么顺序加载、冲突怎么办"。这里的形态是反过来的：

    Profile（数据） ──被读──► product 装配层 ──构造──► Agent（六个老参数）

Agent 从不知道 Profile 存在。判断只发生在装配层这一处，而它本来就在 product——
唯一允许知道全部的层。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock


@dataclass(frozen=True, slots=True)
class Profile:
    """一个 Agent 实例的装配描述。

    `tools` 是**glob 列表**而不是精确名单：名单会在加工具时腐烂（新工具永远进不了
    home_only），而 `home_*` 这样的模式会自然包含新能力——这正是我们想要的语义：
    "这个 Agent 负责哪一族能力"，而不是"它恰好有这几个工具"。

    `None` 表示不裁剪。
    """

    name: str
    tools: tuple[str, ...] | None = None
    prompt: str | None = None
    title: str = "职责范围"


HOME_PROMPT = """你当前只负责住宅设备。

可用的是 home_observe 与 home_* 动作工具。做事之前先 home_observe 看清有哪些实体、
它们现在什么状态，再决定调哪个动作——不要凭印象猜实体 id。
这里没有文件、命令、网络工具，也不需要它们：你面对的是一个具体的家，不是一台电脑。"""


PROFILES: dict[str, Profile] = {
    # 不裁剪：与实验前完全一致，任何调用方不传 profile 时拿到的就是它。
    "default": Profile(name="default"),
    # 只保留 home 一族 + 两个与设备无关的机制工具（计划、子代理）。
    # 保留 task 是有意的：受限 Agent 仍可以派子代理，而子代理会继承这份限制
    # （见 Runtime._make_spawner），所以不会成为绕开限制的后门。
    "home_only": Profile(
        name="home_only",
        # 目标也一起保留：受限 Agent 一样会跑偏（"把客厅调到适合看书的亮度"跨十几轮），
        # 而且它更依赖外部状态——没有文件可翻，忘了目标就真的想不起来了。
        tools=("home_*", "task", "todo_write", "get_goal", "update_goal"),
        prompt=HOME_PROMPT,
        title="住宅设备",
    ),
}


def resolve(name: str) -> Profile:
    profile = PROFILES.get(name)
    if profile is None:
        known = "、".join(sorted(PROFILES))
        raise KeyError(f"unknown profile {name!r}; known: {known}")
    return profile


def select(names: Sequence[str], patterns: Sequence[str] | None) -> tuple[str, ...]:
    """按 glob 筛工具名。`patterns` 为 None 时原样返回。"""
    if patterns is None:
        return tuple(names)
    return tuple(name for name in names if any(fnmatchcase(name, p) for p in patterns))


class StaticSource(ContextSource):
    """一段固定文本的 prompt 片段。

    它放在 product/ 而不是 worlds/home/：`ContextSource` 定义在 `agent/intelligence/prompting/prompt.py`，
    而 `worlds` 层被禁止 import `runtime`（分层测试会红）。这暴露了一个真实的结构问题——
    **World 想提供自己的 prompt 片段，却没有合法的层可以放**。本实验先用装配层兜住，
    等第二个 world 真的需要自己的 prompt 时再决定是下沉 `ContextSource` 还是放开依赖。
    """

    def __init__(self, title: str, body: str) -> None:
        self.name = "profile"
        self._title = title
        self._body = body

    def contribute(self) -> SourceBlock | None:
        return SourceBlock(title=self._title, body=self._body)


__all__ = ["PROFILES", "Profile", "StaticSource", "resolve", "select"]
