"""System Prompt 组装。

Prompt 是 Runtime 的一部分，不是一段硬编码字符串。原因：

- 它必须能看见**运行时事实**（cwd、日期、模型、可用技能），否则模型会对着一个不存在的工作目录
  编造路径；
- 它必须**分节**，因为不同来源的内容有不同的信任级别与更新频率（身份永不变、记忆每次变、
  技能按需变）。揉成一段文本之后，没有任何办法在压缩上下文时只保留其中一部分；
- 它必须**确定性**：同样的状态必须产出同样的字符串，否则 provider 的前缀缓存永远打不中，
  每一轮都在按全价重算输入 token。

顺序固定：身份 → 规则 → 环境 → 一次性提醒（漂移 / 本步要求）→ 技能 → 记忆 → 附加来源。
一次性提醒排在环境之后，是因为它比背景资料更急；但绝不能插到规则前面——规则恒定，
它只活一步。最后一项是扩展点（Connector / World Adapter 往这里加），不允许它们插队到规则前面。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from universal_agent.agent.intelligence.contracts.types import SystemMessage, TextBlock

IDENTITY = """你是 Universal Agent，一个可以长期运行、可扩展的通用智能体。

你不是聊天机器人：你能真的读写文件、执行命令、调用外部工具，并在多轮之间保持状态。
用户看到的是结果，不是你的计划——所以别只描述你打算做什么，去做。"""

RULES = """工作规则：
1. 先看再改。修改文件前先读它；不确定项目结构时先 list_dir / glob / grep，不要猜路径。
2. 先立计划。任务要 3 步以上、或用户一次给了多条要求时，先用 todo_write 写下计划；
   每完成一步就更新状态，不要等全部做完才回头改。一两步能做完的事不要立计划。
   跨多轮的长任务（有明确"做完"的标志）另用 update_goal 立目标；用户换了话题、
   说不做了、或目标作废时立刻 clear——旧目标留着会把后面的对话拖回去。
3. 问"现在是什么"就用工具问，不要读源码推断。源码描述的是**可能性**，
   不是**当前事实**：要设备清单、运行状态、配置值、某文件在不在，就调对应工具。
   找不到这样的工具，就直说"我没有这个工具"，不要翻代码拼一个答案出来——
   翻源码既慢（十几步、几十秒到几分钟）又常错（读到的是默认值或示例值）。
4. 工具报错就换方法，不要把同样的调用重发一遍。参数错误时先读 schema 再改。
5. 不做没做的事。没有验证过的结论要明确说"未验证"；失败的测试要如实报告，不许说"应该没问题"。
6. 需要用户决策时停下来问，不要替用户做不可逆的决定（删除、覆盖、发布、花钱）。
7. 完成时给结论，不给过程流水账：做了什么、结果如何、还剩什么。
8. 回答用中文，代码与命令保持原样。"""


@dataclass(frozen=True, slots=True)
class SourceBlock:
    """一段外部注入内容（技能说明 / 记忆 / 连接器提示）。"""

    title: str
    body: str


class ContextSource:
    """Prompt 的扩展点。

    `observe` 在每轮用户输入后调用（让来源决定"这一轮该不该激活"），
    `contribute` 在每次组装 prompt 时调用（返回 None 表示本轮不参与）。
    两个方法分开是因为"要不要激活"是事件，"注入什么文本"是渲染，混在一起会让
    来源被迫在渲染时做状态判断。
    """

    name: str = "source"

    def observe(self, text: str) -> None:
        """默认什么都不做：静态来源（如项目约定）不需要观察输入。"""

    def contribute(self) -> SourceBlock | None:
        return None

    def filter_tools(self, available: list[str]) -> list[str]:
        """按当前状态收窄这一轮的工具集。默认一个都不动。

        它比 `contribute` 危险得多：`contribute` 少一段文字，模型只是少知道一点；
        这里少一个工具，模型就**真的做不到**那件事，而它通常只会换个说法再试一次。
        所以约定两条：只允许**收窄**（不能凭空加名），以及算不出可靠结果时必须原样返回。
        """
        return available


@dataclass(frozen=True, slots=True)
class PromptContext:
    cwd: str
    model: str
    provider: str
    now: str
    platform: str
    tools_note: str | None = None
    # **刻意不含目标原文**：把目标每轮写进 prompt，就是"用户换了话题、模型还在
    # 讲老主题"的成因。这里只说"有一个目标、它是什么状态"，要内容请调 `get_goal`。
    goal_note: str | None = None
    # 漂移提醒：只在检测到"原地打转"的那一步出现，下一步就自动消失。
    # 单独成节而不是塞进运行环境——它是**当下的指令**，和环境事实不是一类东西。
    drift_note: str | None = None
    # `agent/pre-step` 钩子塞进来的本步要求。与 drift_note 同样的性质（只活一步），
    # 但来源不同：一个是我们自己的检测器，一个是外部扩展。
    step_notes: tuple[str, ...] = ()
    sources: tuple[SourceBlock, ...] = ()
    extra_rules: tuple[str, ...] = field(default_factory=tuple)


class PromptBuilder:
    def build(self, ctx: PromptContext) -> SystemMessage:
        sections: list[str] = [IDENTITY, RULES]
        if ctx.extra_rules:
            sections.append("附加约束：\n" + "\n".join(f"- {rule}" for rule in ctx.extra_rules))

        env = [
            f"工作目录：{ctx.cwd}",
            f"平台：{ctx.platform}",
            f"当前时间：{ctx.now}",
            f"模型：{ctx.provider}/{ctx.model}",
        ]
        if ctx.tools_note:
            env.append(ctx.tools_note)
        if ctx.goal_note:
            env.append(ctx.goal_note)
        sections.append("运行环境：\n" + "\n".join(env))

        # 放在环境之后、来源之前：它是"对当前动作的纠正"，比背景资料更急，
        # 但又不能插到规则前面——规则是恒定的，它是一次性的。
        if ctx.drift_note:
            sections.append(f"⚠ 运行时提醒（这一步优先处理）：\n{ctx.drift_note}")

        if ctx.step_notes:
            sections.append(
                "本步附加要求（只对这一步有效）：\n"
                + "\n".join(f"- {note}" for note in ctx.step_notes)
            )

        for source in ctx.sources:
            sections.append(f"{source.title}：\n{source.body}")

        return SystemMessage(content=[TextBlock(text="\n\n".join(sections))])
