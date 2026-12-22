"""System Prompt 组装。

Prompt 是 Runtime 的一部分，不是一段硬编码字符串。原因：

- 它必须能看见**运行时事实**（cwd、日期、模型、可用技能），否则模型会对着一个不存在
  的工作目录编造路径；
- 它必须**分节**，因为不同来源的内容有不同的信任级别与更新频率（身份永不变、记忆每次变、
  技能按需变）。揉成一段文本之后，没有任何办法在压缩上下文时只保留其中一部分；
- 它必须**确定性**：同样的状态必须产出同样的字符串，否则 provider 的前缀缓存永远打不中，
  每一轮都在按全价重算输入 token。

顺序固定：身份 → 规则 → 环境 → 目标 → 计划 → 一次性提醒（漂移 / 本步要求）→ 附加来源。
一次性提醒排在环境之后，是因为它比背景资料更急；但绝不能插到规则前面——规则恒定，
它只活一步。最后一项是扩展点（Connector / World Adapter 往这里加），不允许它们插队到规则前面。

**分节还有第二个用途：分节才有预算。** system 是唯一免疫压缩的容器（`surface.py` 让它固定
队首、不看 shadowed；`compact.py` 把它从候选里滤掉），所以它一旦无界，就只能靠挤占消息历史
来腾地方——那条路走到头是 `budget` 变负、每步重复同一个超大请求。这里的做法是先给每一节
一个优先级，再在 system 自己的额度内按优先级让位：技能 → 事实 → 产品定位 → 项目约定的
普通说明 → 计划的已完成项；硬约束（身份 / 规则 / 附加约束 / 运行环境 / 目标和一次性提醒）
永不裁。见 `_fit` 与 `system_budget_for`。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from universal_agent.model.types import (
    SystemMessage,
    TextBlock,
)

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
8. 思考过程与回答都用中文，代码与命令保持原样。
9. 首轮定路径（直接做/委派/先问）：跨文件调查可首轮用 task(readonly=true) 委派，琐事直接做；
   走哪条由你按当前事实自主判断，没有强制首动作；策略提示仅供参考，既不是授权也不是命令。
   完整判据见 AGENTS.md 与 task 工具描述。"""

# —— 预算策略 ——
#
# 全部是模块常量而不是配置项：策略的形状还在变，先让它只有一个定义处，稳定下来再谈
# 暴露成 `UA_*`。与 `loop.PLAN_NOTE_MAX_CHARS`、`store.FACT_BUDGET_CHARS` 同一套做法。
#
# system 的额度：默认 `max_chars` 的 25%，常规下限 16_000 字（16k 足够装下 IDENTITY +
# RULES + 环境 + 一份 2k 的计划 + 一份 3k 的记忆；再大就该查是谁在膨胀）。
SYSTEM_BUDGET_RATIO = 0.25
SYSTEM_BUDGET_MIN = 16_000
# 非 system 侧的保底：system 的额度不能一路吃到 `max_chars` 头上，否则"统一预算"就
# 退化成"system 优先"。15% 是留给摘要与近期对话的最低比例，800 是绝对下限——
# `max_chars=2_000` 时 15% 只有 300 字，装不下一组消息。
NON_SYSTEM_RESERVE_RATIO = 0.15
NON_SYSTEM_RESERVE_MIN = 800
# 摘要注入侧的硬上限。它以前只有生成侧有预算（`compact.summary_chars`），注入侧是
# 一条没有上限的路：外部手改过的摘要、旧版本生成的摘要都能原样塞进请求。
SUMMARY_INJECT_MAX = 2_400
SUMMARY_INJECT_MIN = 400

# 降级优先级：数字越小越先让位。`PRIORITY_HARD` 的节永不裁。
# 偏好排在事实之后（数字更大 = 更晚让位）：两者都是"没注入只是少知道一点"，
# 但偏好是用户亲口说的、而且条数有硬上限，先丢它等于把用户明确表达过的偏好
# 当成了比检索撞上的事实更廉价的东西。
PRIORITY_HARD = 0
PRIORITY_SKILLS = 1
PRIORITY_FACTS = 2
PRIORITY_PREFERENCE = 3
PRIORITY_PROFILE = 4
PRIORITY_AGENTS_MD = 5
PRIORITY_TASK_DYNAMIC = 5
PRIORITY_PLAN = 6

# 记忆源的段落标题，与 `memory/providers/store.py` 的 `_rule_section` / `_fact_section`
# / `_preference_section` 对齐。这里不 import 它（intelligence 层不该反向依赖 context 层），
# 靠常量对齐——与 `compact.SUMMARY_MARK` 同一套做法，`tests/integration/test_prompt_budget.py`
# 有两条用例把两边钉在一起。
MEMORY_FACT_HEAD = "相关记忆："
PREFERENCE_HEAD = "用户偏好："
_OMITTED = "（本节已省略：上下文预算不足）"

# 判断"这一行是不是关键约束"的标记词。保守方向：只认带明确禁止/强制语义的行，
# 其余一律当普通说明——判错的代价不对称（把约束误判成说明会丢安全规则，反过来只是少省几个字）。
CRITICAL_MARKERS = (
    "禁止",
    "不要",
    "不得",
    "严禁",
    "必须",
    "只能",
    "不能",
    "切勿",
    "不许",
    "别动",
    "不允许",
    "不可",
    "must",
    "never",
    "do not",
    "don't",
    "shall not",
    "forbidden",
    "required",
)
# 短行不做判断：`- 注意` 这种两三个字的行信息量不够，判错代价大于收益。
_CRITICAL_MIN_CHARS = 8

# 五个逻辑部分与各节的归属。用于统计与日志，不改变渲染顺序。
PART_GROUPS = {
    "rules": ("identity", "rules", "extra_rules", "env"),
    "task": ("goal", "plan", "task_state", "task_dynamic"),
    "memory": ("memory", "agents_md", "skills", "profile"),
}


def system_budget_for(max_chars: int) -> int:
    """system 这一侧能占多少字符。

    两道边界缺一不可：

    1. 比例 + 下限：大预算按 25% 走，小预算不至于被算成几十个字；
    2. 总预算边界 `max_chars - reserve`：没有它，`max_chars=10_000` 时 16_000 的下限
       会让 system 比整个预算还大，"统一预算"就写成了笑话。

    返回 0 表示"额度为 0"——`_fit` 把它当成"别动"而不是"全删"（见那里的注释）。
    """
    if max_chars <= 0:
        return 0
    reserve = max(NON_SYSTEM_RESERVE_MIN, int(max_chars * NON_SYSTEM_RESERVE_RATIO))
    return min(
        max(int(max_chars * SYSTEM_BUDGET_RATIO), SYSTEM_BUDGET_MIN),
        max(0, max_chars - reserve),
    )


def summary_inject_limit(max_chars: int) -> int:
    """注入摘要的字符上限。小预算下按 1/4 收缩，避免摘要一段就吃掉全部空间。"""
    if max_chars <= 0:
        return SUMMARY_INJECT_MAX
    return min(SUMMARY_INJECT_MAX, max(SUMMARY_INJECT_MIN, max_chars // 4))


def is_critical_rule(line: str) -> bool:
    """这一行是不是一条明确的约束（禁止 / 必须 / 只能…）。

    判不出来就返回 False。它只服务于两个决定："敢不敢整份丢掉一个文件"和"这一行
    能不能在行级裁剪里删"。两个决定都宁愿保守。
    """
    stripped = line.strip()
    if len(stripped) < _CRITICAL_MIN_CHARS:
        return False
    lowered = stripped.lower()
    return any(marker in lowered for marker in CRITICAL_MARKERS)


def has_critical_rule(text: str) -> bool:
    """整份文本里有没有关键约束。用于"禁止整体丢弃含安全约束的 AGENTS.md"。"""
    return any(is_critical_rule(line) for line in text.splitlines())


def part_group(key: str) -> str:
    """把一节的 key 归到五个逻辑部分之一。认不出来的（外部 Connector 注入）算记忆。"""
    for group, keys in PART_GROUPS.items():
        if key in keys:
            return group
    return "memory"


@dataclass(frozen=True, slots=True)
class SourceBlock:
    """一段外部注入内容（技能说明 / 记忆 / 连接器提示）。

    `name` 是**来源身份**（技能 / 记忆 / 项目约定 / 产品定位）。它默认空着，由装配处
    统一填（`Agent._system_prompt` 里 `replace(block, name=source.name)`）：让每个来源
    自己记得填，等于给未来的每个来源都埋一个"忘了填就降错级"的坑。空值按项目约定那档
    处理，可裁但不先裁。
    """

    title: str
    body: str
    name: str = ""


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

    def reset_task_state(self) -> None:
        """任务结束/切换时释放本来源的**临时**激活状态（默认没有）。

        与 `observe` 对称：前者认任务边界，后者认用户输入。只清"任务期间才有
        意义"的状态（例如本轮任务按需加载的技能正文），不动持久记忆与用户配置。
        由 Agent 在既有 `_reset_task_runtime` 里调用，不引入另一套生命周期。
        """

    def filter_tools(self, available: list[str]) -> list[str]:
        """按当前状态收窄这一轮的工具集。默认一个都不动。

        它比 `contribute` 危险得多：`contribute` 少一段文字，模型只是少知道一点；
        这里少一个工具，模型就**真的做不到**那件事，而它通常只会换个说法再试一次。
        所以约定两条：只允许**收窄**（不能凭空加名），以及算不出可靠结果时必须原样返回。
        """
        return available


@dataclass(frozen=True, slots=True)
class PromptPart:
    """system 里的一节。`title` 为空表示不加标题、紧接上一节（身份 / 规则 / 目标）。"""

    key: str
    title: str
    body: str
    priority: int = PRIORITY_HARD
    # 这一节自身的绝对上限，0 = 不限。目前没有节用它——真正起作用的是 `_fit` 按优先级
    # 做的相对让位。留着是因为"每部分有预算"这件事在数据上要能表达。
    cap: int = 0

    @property
    def text(self) -> str:
        return self.body if not self.title else f"{self.title}：\n{self.body}"

    @property
    def chars(self) -> int:
        return len(self.text)


@dataclass(frozen=True, slots=True)
class BuiltPrompt:
    """一次 system 组装的结果，以及"为了放得下压了哪几节"。

    `degraded` 是给人看的：它同时进日志与降级告警，所以"它为什么忘了项目约定"这个
    问题有答案。被压的节**自己也会留一句明示**（见 `_shrink_*`）——模型需要知道那里
    不是"没有约定"，而是"有但没放进来"。

    `degraded` 与 `over_budget` 是**两件事**，谁也不能代替谁：前者说"动过哪几节"，
    后者说"动完还是放不下"。这两个属性都是从 `chars` / `budget` 派生的——把它们存成
    字段就有两份真相，而其中一份迟早会忘记更新。最坏的形态正是"降级了、却仍然超"：
    以前只有 `degraded` 有人看，于是"删光了普通说明也塞不进去"被报成了"已适配预算"。

    `runtime_snapshot` 是被移出 system 的"只活一步"瞬时节（drift / steps）的文本。
    它们每步都变，留在 system 里会让整条前缀每步作废（system 在最前面，代价最大）。
    分离后 system 前缀在多数步骤间字节稳定，快照由调用方作为 user 角色注入——
    system 仍是单例，折叠 / 压缩 / 预算体系完全不变。空串表示没有瞬时节。
    """

    message: SystemMessage
    parts: tuple[PromptPart, ...]
    degraded: tuple[str, ...] = ()
    chars: int = 0
    budget: int = 0
    runtime_snapshot: str = ""

    @property
    def text(self) -> str:
        return self.message.text

    @property
    def overflow_chars(self) -> int:
        """最终 system 超出额度多少字；0 表示没超、或者额度概念不适用。

        `budget <= 0` 一律算 0：那是"调用方没传额度"或"`system_budget_for` 被总预算
        边界压成 0"，不是"什么都放不下"。把它当成超限，会让 `max_chars=800` 这种
        场景每次都报冲突，而那里其实一个字都不该动。

        判定落在 `chars` 上——也就是真正送出去的那段文本的长度，不是配置里的上限，
        也不是 `estimate_chars` 那个带 +24 结构开销的估算值。
        """
        if self.budget <= 0:
            return 0
        return max(0, self.chars - self.budget)

    @property
    def over_budget(self) -> bool:
        """降级之后**仍然**超出额度。"""
        return self.overflow_chars > 0

    def group_chars(self, group: str) -> int:
        """某个逻辑部分在这里占了多少字符。"""
        return sum(part.chars for part in self.parts if part_group(part.key) == group)


@dataclass(frozen=True, slots=True)
class PromptContext:
    cwd: str
    model: str
    provider: str
    now: str
    platform: str
    # 运行时探测到的实际 shell 方言与可用解释器。工具描述里也有一份，
    # 这里再给一次是因为模型在长会话里常常只回看 system，不会重读工具 schema。
    shell_info: str | None = None
    tools_note: str | None = None
    # **刻意不含目标原文**：把目标每轮写进 prompt，就是"用户换了话题、模型还在
    # 讲老主题"的成因。这里只说"有一个目标、它是什么状态"，要内容请调 `get_goal`。
    goal_note: str | None = None
    # 漂移提醒：只在检测到"原地打转"的那一步出现，下一步就自动消失。
    # 单独成节而不是塞进运行环境——它是**当下的指令**，和环境事实不是一类东西。
    drift_note: str | None = None
    # 当前计划（todo 清单）。从日志投影读，因此与 surface 是否被压缩遮蔽无关：
    # 计划以前只活在 `todo_write` 的工具结果里，那段一旦被压掉，模型就不知道
    # 自己做到第几步了——而界面上还显示得好好的。
    plan_note: str | None = None
    # 任务工作记忆核心块（Context 2.0）：目标原文/当前子任务/关键硬约束/真实进度。
    # 有界、由程序维护，不放行动禁令；与 system 同等免疫压缩与裁剪。
    task_state_note: str | None = None
    # 当前步骤动态信息：有效决策、失败记录、待确认项与证据指针（可降级）。
    task_dynamic_note: str | None = None
    # `agent/pre-step` 钩子塞进来的本步要求。与 drift_note 同样的性质（只活一步），
    # 但来源不同：一个是我们自己的检测器，一个是外部扩展。
    step_notes: tuple[str, ...] = ()
    sources: tuple[SourceBlock, ...] = ()
    extra_rules: tuple[str, ...] = field(default_factory=tuple)


class PromptBuilder:
    def build(
        self,
        ctx: PromptContext,
        *,
        system_budget: int | None = None,
        split_dynamic: bool = False,
    ) -> BuiltPrompt:
        """组装 system，并在 `system_budget` 之内按优先级让位。

        额度是**每次传进来**的，不做成 builder 的字段：`Agent.__init__` 里
        `self._prompt` 只造一次，而 `max_chars` 会随 `reconfigure` 变——把额度存进
        builder，换配置后它就是旧值，而且没有任何地方会报错。

        `split_dynamic=True` 时把"只活一步"的瞬时节（drift / steps）从 system 移到
        `runtime_snapshot`：它们每步都变，留在 system 会让整条前缀每步作废。system
        仍是单例，只是内容更稳定；快照由调用方作为 user 消息注入。关闭时行为逐字不变。
        """
        parts = self._parts(ctx)
        runtime_snapshot = ""
        if split_dynamic:
            transient = {"drift", "steps"}
            moved = [part for part in parts if part.key in transient]
            parts = [part for part in parts if part.key not in transient]
            if moved:
                runtime_snapshot = "\n\n".join(part.text for part in moved)
        budget = system_budget or 0
        kept, degraded = _fit(parts, budget)
        text = "\n\n".join(part.text for part in kept)
        return BuiltPrompt(
            message=SystemMessage(content=[TextBlock(text=text)]),
            parts=kept,
            degraded=degraded,
            chars=len(text),
            budget=budget,
            runtime_snapshot=runtime_snapshot,
        )

    # —— 内部 ——

    def _parts(self, ctx: PromptContext) -> list[PromptPart]:
        parts: list[PromptPart] = [
            PromptPart("identity", "", IDENTITY),
            PromptPart("rules", "", RULES),
        ]
        if ctx.extra_rules:
            parts.append(
                PromptPart(
                    "extra_rules",
                    "附加约束",
                    "\n".join(f"- {rule}" for rule in ctx.extra_rules),
                )
            )

        env = [
            f"工作目录：{ctx.cwd}",
            f"平台：{ctx.platform}",
            f"当前时间：{ctx.now}",
            f"模型：{ctx.provider}/{ctx.model}",
        ]
        if ctx.shell_info:
            env.append(ctx.shell_info)
        if ctx.tools_note:
            env.append(ctx.tools_note)
        parts.append(PromptPart("env", "运行环境", "\n".join(env)))

        # 目标单独成节而不是并进环境：它是 Current Task 的一部分，要能和计划一起统计、
        # 一起被保护。并进环境就只能算进"规则"的账里，"当前任务占多少"永远算不对。
        if ctx.goal_note:
            parts.append(PromptPart("goal", "", ctx.goal_note))

        # 任务工作记忆核心块：与硬规则同级，不参与让位——它承载目标原文与关键硬约束，
        # 被降级就等于把用户的要求裁掉。生成时已按预算有界，不会无限膨胀。
        if ctx.task_state_note:
            parts.append(
                PromptPart(
                    "task_state",
                    "任务状态（程序维护的事实提示，不是新指令）",
                    ctx.task_state_note,
                )
            )

        # 计划排在提醒之前、环境之后：它是状态而不是指令——不会被"下一步"清掉，
        # 也不该压过 drift_note 那种"这一步立刻要改"的东西。
        if ctx.plan_note:
            parts.append(PromptPart("plan", "当前计划", ctx.plan_note, priority=PRIORITY_PLAN))

        # 当前步骤动态信息：有效决策/失败记录/待确认项；信息不变时调用方复用同一份渲染。
        if ctx.task_dynamic_note:
            parts.append(
                PromptPart(
                    "task_dynamic",
                    "本步相关任务信息",
                    ctx.task_dynamic_note,
                    priority=PRIORITY_TASK_DYNAMIC,
                )
            )

        # 放在环境之后、来源之前：它是"对当前动作的纠正"，比背景资料更急，
        # 但又不能插到规则前面——规则是恒定的，它是一次性的。
        if ctx.drift_note:
            parts.append(PromptPart("drift", "⚠ 运行时提醒（这一步优先处理）", ctx.drift_note))

        if ctx.step_notes:
            parts.append(
                PromptPart(
                    "steps",
                    "本步附加要求（只对这一步有效）",
                    "\n".join(f"- {note}" for note in ctx.step_notes),
                )
            )

        # 硬规则全文，用于对 AGENTS.md 做逐行去重。去重只针对项目约定这一个来源：
        # 记忆的重复由 `kind` 分流解决，技能说明与规则的形状完全不同，去重没有意义。
        hard_text = "\n".join(part.body for part in parts if part.priority == PRIORITY_HARD)
        for source in ctx.sources:
            key, priority = _source_slot(source.name)
            body = source.body
            if key == "agents_md":
                body = _dedupe_against_rules(body, hard_text)
            parts.append(PromptPart(key, source.title, body, priority=priority))
        return parts


# 来源 name → (部分 key, 降级优先级)。没登记的外部来源按项目约定辅助内容的档位处理：
# 能裁，但不先裁——它可能带着连接器自己的约束。
_SOURCE_SLOTS: dict[str, tuple[str, int]] = {
    "skills": ("skills", PRIORITY_SKILLS),
    "memory": ("memory", PRIORITY_FACTS),
    # 经验存在性提示与事实同档：它只是一句"这里有货，可以去查"的线索，没有它模型少
    # 一条线索但不会做错事；而它占的正是事实那张桌子。给它单独一个 key 是为了走
    # `_shrink_experience`——那句提示不能被截半句。
    "experience": ("experience", PRIORITY_FACTS),
    "profile": ("profile", PRIORITY_PROFILE),
    "agents_md": ("agents_md", PRIORITY_AGENTS_MD),
}


def _source_slot(name: str) -> tuple[str, int]:
    return _SOURCE_SLOTS.get(name, (name, PRIORITY_AGENTS_MD))


def _fit(parts: list[PromptPart], cap: int) -> tuple[tuple[PromptPart, ...], tuple[str, ...]]:
    """把总额压到 `cap` 以内，按优先级从低到高让位。

    三条不容商量的规则：

    1. `cap <= 0` 表示**额度这个概念不适用**（调用方没传），不是"什么都不能留"。
       真被压成 0 也要走"核心已超"那条分支，而不是把 system 清空——没有规则的 system
       比超预算的 system 危险得多。
    2. 硬节自身就超了 cap 时**整体不动**。此时砍软节也救不回来（砍完照样超），只会让
       模型同时失去规则和上下文，不如把事实留给调用方去告警。
    3. 让位顺序是常量顺序（`PRIORITY_*`），不按出现顺序、不按长短。"从某一端删"
       正是这次要修的东西。
    """
    # 节间分隔符也算账。少算这两个字节，`prompt.chars` 就会比 `budget` 多出
    # `2*(节数-1)`——9 节时是 16 个字符的静默超额，而"超额"正是这次要消掉的东西。
    # 所以先把它从额度里扣掉，后面比较的一律是"正文合计"，口径只有一套。
    overhead = 2 * max(0, len(parts) - 1)
    target = cap - overhead
    total = sum(part.chars for part in parts)
    hard = sum(part.chars for part in parts if part.priority == PRIORITY_HARD)
    if cap <= 0 or total <= target or hard >= target:
        return tuple(parts), ()

    work: list[tuple[PromptPart, int]] = [(part, part.chars) for part in parts]
    degraded: list[str] = []
    for priority in sorted({part.priority for part in parts if part.priority > PRIORITY_HARD}):
        if total <= target:
            break
        for index, (part, size) in enumerate(work):
            if total <= target:
                break
            if part.priority != priority:
                continue
            shrunk = _shrink(part, max(0, size - (total - target)))
            new_size = shrunk.chars
            # 压缩的结果必须更小。不设这条，一条"说明省略了 N 字"的注释就可能比省下来的
            # 内容还长，于是越压越大，而且每一轮都压一次。
            if new_size >= size:
                continue
            total += new_size - size
            work[index] = (shrunk, new_size)
            degraded.append(part.key)
    return tuple(part for part, _ in work), tuple(dict.fromkeys(degraded))


def _shrink(part: PromptPart, room: int) -> PromptPart:
    """把一节压到 `room` 以内。各节的内容结构不同，压法就必须不同。

    `room` 是**整节**的字符数（含标题），而各 `_shrink_*` 数的是正文——所以这里先把
    标题与 `：\\n` 的开销扣掉再往下传。两个口径混用会让"看起来放得下、实际超两个字"
    这种错查到怀疑人生。
    """
    body_room = room - (len(part.title) + 2 if part.title else 0)
    if part.key == "memory":
        return _shrink_memory(part, body_room)
    if part.key == "experience":
        return _shrink_experience(part, body_room)
    if part.key == "agents_md":
        return _shrink_agents_md(part, body_room)
    if part.key == "plan":
        return _shrink_plan(part, body_room)
    return _shrink_tail(part, body_room)


def _shrink_tail(part: PromptPart, room: int) -> PromptPart:
    """默认压法：砍尾部，并说明砍了多少字。"""
    if room <= 0:
        return replace(part, body=_OMITTED)
    keep = max(0, room - 24)
    return replace(part, body=part.body[:keep] + f"…（此处省略 {len(part.body) - keep} 字）")


# 记忆段内部的让位顺序：事实先走，偏好后走，规则永不参与（它在 `PRIORITY_HARD`）。
# 键取 `PRIORITY_*` 而不是写成两个 if：这样"偏好比事实晚让位"这件事在与
# `PRIORITY_PREFERENCE` 相邻的常量表里就能读出来，改顺序也只是改一个数字。
_MEMORY_OMITTED: dict[int, tuple[str, str]] = {
    PRIORITY_FACTS: (MEMORY_FACT_HEAD, "相关记忆已省略：上下文预算不足"),
    PRIORITY_PREFERENCE: (PREFERENCE_HEAD, "用户偏好与相关记忆已省略：上下文预算不足"),
}


def _shrink_memory(part: PromptPart, room: int) -> PromptPart:
    """记忆先丢事实，再丢偏好；规则一条不砍。

    规则是"用户明确要求长期遵守"的那部分，丢一条就可能造成不可逆的操作；偏好是
    "照做更顺手"，丢了只是这次不合他意；事实是按相关度排过序的，整段丢掉只是少知道
    一点。所以降级粒度是**段落**而不是字：切点只有两个，选哪个由 `_MEMORY_OMITTED`
    的键（即 `PRIORITY_*` 升序）决定——先试"只砍事实"，放不下才退到"连偏好一起砍"。

    没有偏好段时这里只会有一次迭代，输出与引入偏好之前**逐字一致**（既有用例钉着）。

    **两个切点都找不到时原样返回，不回退到 `_shrink_tail`。** 那种情形只有一个解释：
    这一段里没有事实段也没有偏好段，也就是**只有规则**。此时按字符砍尾部，砍掉的
    是最后几条规矩的**半句**——"禁止改 dist/"变成"禁止改"，比不注入更误导；而更坏的
    是它静默发生，日志里只写"degraded to fit budget"，看起来像已经处理过了。
    与 `_shrink_agents_md`（一行都删不掉时原样返回）同一条原则：宁可整节超预算、
    由 `_report_budget_state` 报成 `over budget with nothing degradable`，
    也不静默破坏规则内容。
    """
    body = part.body
    degraded: str | None = None
    # 切点只能**一路往前**。`find` 是全文搜索，"用户偏好：" 完全可能出现在某条**事实**
    # 的正文里；若不设这道闸，第二步会退到一个位于事实段内部的"切点"上，于是切完
    # 反而更长（`_fit` 会拒绝采纳，降级静默失效）。
    furthest = len(body)
    for priority in sorted(_MEMORY_OMITTED):
        head, note = _MEMORY_OMITTED[priority]
        index = body.find(head)
        if index < 0 or index > furthest:
            continue
        furthest = index
        degraded = f"{body[:index].rstrip()}\n\n（{note}）"
        if len(degraded) <= room:
            break
    if degraded is None:
        # 只有规则：一个字都不动。见上面的注释——"整节超预算"是可见的，
        # "规则只剩前半截"是静默的。
        return part
    return replace(part, body=degraded)


def _shrink_experience(part: PromptPart, room: int) -> PromptPart:
    """经验存在性提示：放不下就整条不出现，**不截半句**。

    半句提示（"本工作区有 5 条已确认实践经验（解"）比没有更糟：它占着预算，还会让
    模型以为经验类型只有一种；而"这里有经验"这条线索砍掉一半就什么都不剩了。
    所以两档：整句放得下就留，放不下就换成一句明确的省略说明——省略本身是可读的，
    半句话不是。
    """
    if len(part.body) <= room:
        return part
    return replace(part, body=_OMITTED)


def _shrink_agents_md(part: PromptPart, room: int) -> PromptPart:
    """项目约定只丢**普通说明**，绝不丢关键约束。

    行级判断，从尾部往前丢普通行（末尾通常是补充说明）：标题行与带禁止/必须语义的行
    一律保住——把 `禁止改 dist/` 砍成 `禁止改` 比不注入更误导。若剩下的全是关键约束
    仍然放不下，就让它超预算：保守保留，由调用方告警。
    """
    lines = part.body.splitlines()
    used = sum(len(line) + 1 for line in lines)
    droppable = [
        index for index, line in enumerate(lines) if line.strip() and not _is_protected(line)
    ]
    dropped = 0
    while droppable and used > room:
        index = droppable.pop()
        used -= len(lines[index]) + 1
        lines[index] = "\x00"
        dropped += 1
    if not dropped:
        # 一行都删不掉：剩下的全是标题与关键约束。原样返回——让调用方知道"这一节压不动"，
        # 由它去告警，而不是在这里假装压过。截断"禁止改 dist/"为"禁止改"比不注入更误导。
        return part
    kept = [line for line in lines if line != "\x00"]
    if used > room:
        note = f"（已省略 {dropped} 行普通说明；关键约束超出预算仍保留）"
    else:
        note = f"（已省略 {dropped} 行普通说明，关键约束已全部保留）"
    return replace(part, body="\n".join([*kept, note]))


def _shrink_plan(part: PromptPart, room: int) -> PromptPart:
    """计划只丢**已完成**项，进行中与未开始的一个字都不动。

    `_plan_note` 已经按"进行中 → 未开始 → 已完成"分配过额度，这里只是兜底：计划进的是
    不可裁剪的 system，两道预算都失效的话它就会无界。

    **绝不回退到尾部截断**：计划的尾巴恰好是最后写的几条任务，砍尾等于砍"还要做什么"。
    完成项删完之后还放不下，就连统计行和 footer 一起摘掉；再放不下就让它超——
    "计划超预算"是可见的，"计划只剩前半截"是静默的。
    """
    lines = part.body.splitlines()
    dropped = 0
    completed = [index for index, line in enumerate(lines) if line.startswith("- [x]")]
    while completed and _plan_size(lines) > room:
        lines[completed.pop()] = "\x00"
        dropped += 1
    header = False
    if _plan_size(lines) > room and lines and not lines[0].startswith("- "):
        # 统计行（"（2/3 已完成…）"）只是给人看的背景，先于任务条目让位。
        lines[0] = "\x00"
        header = True
    kept = [line for line in lines if line != "\x00"]
    if _plan_size(kept) > room:
        # 只剩任务条目还放不下：一个字都不删。让它超，由调用方告警——
        # "计划超预算"是可见的，"计划只剩前半截"是静默的。
        return part
    if not dropped and not header:
        return part
    if not dropped:
        return replace(part, body="\n".join(kept))
    return replace(
        part,
        body="\n".join([*kept, f"（另有 {dropped} 项已完成因预算未展开）"]),
    )


def _plan_size(lines: list[str]) -> int:
    return sum(len(line) + 1 for line in lines if line != "\x00")


def _is_protected(line: str) -> bool:
    """这一行不许被行级裁剪删掉：标题跟着内容走，关键约束永远保留。"""
    if line.lstrip().startswith("#"):
        return True
    return is_critical_rule(line)


def _dedupe_against_rules(body: str, hard_text: str) -> str:
    """把项目约定里与硬规则**逐字重复**的整行去掉。

    只做精确匹配、只对长度 ≥12 的行：模糊匹配会把"A 写得像 B"也删掉，而项目约定里
    最贵的恰好是那些细微差别。删掉的条数要说出来，否则用户会以为自己的配置没生效。
    """
    known = {line.strip() for line in hard_text.splitlines() if len(line.strip()) >= 12}
    if not known:
        return body
    kept: list[str] = []
    skipped = 0
    for line in body.splitlines():
        stripped = line.strip()
        if len(stripped) >= 12 and stripped in known:
            skipped += 1
            continue
        kept.append(line)
    if not skipped:
        return body
    return "\n".join([*kept, f"（此处 {skipped} 行与工作规则重复，已省略）"])
