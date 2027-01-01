"""Inbox：用户输入的收件箱，也是"人在环里插话"的唯一入口。

为什么不是直接 `log.user_message(text)`：Agent 正在跑一个 20 步的 turn 时，用户可能
在中途补充一句"顺便把测试也跑了"。有两种处理方式，语义完全不同：

- **next-turn**：等这一轮跑完再处理。安全，但用户会觉得"我说了它没反应"。
- **next-step**：下一个 step 之前插进上下文。响应快，但会打断模型当前的计划。

把两者做成两条队列而不是一个布尔开关，是因为它们的**正确时机不同**：工具执行到一半时
插话，模型会在"已经改了 3 个文件"的状态上继续决策，这是用户想要的；而在 LLM 流式输出
中途插话，只会让当前这次生成白费。所以：step 边界消费 next-step，turn 边界消费 next-turn。
"""

from __future__ import annotations

import secrets
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from universal_agent.model.types import ImageBlock


class InboxKind(StrEnum):
    NEXT_TURN = "next_turn"
    NEXT_STEP = "next_step"


# 可信的**内部控制指令**来源。这是白名单，不是"非 user 即指令"。
#
# 为什么必须是白名单：`source` 是调用方（HTTP `/inject`、外部事件桥、插件）可以
# 自由填写的字符串。若按"来源不是 user 就写成 developer 指令"分派，任何能触达
# `inject()` 的外部事件都能给自己盖一个 developer 章，从而获得比用户更高的指令
# 地位——权限提升的开关就交到了外部输入手里。只有运行时自己发出的控制指令才在
# 名单里；未知来源、拼错的来源、大小写变体，一律按**数据**处理（写成 user 消息，
# 模型看到的是"有人转述了一件事"，而不是"系统命令你这么做"）。
#
# 名单是模块常量而不是构造参数：可配置的信任名单等于没有信任边界。
INTERNAL_INSTRUCTION_SOURCES: frozenset[str] = frozenset({"driver"})


@dataclass(frozen=True, slots=True)
class InboxItem:
    id: str
    text: str
    kind: InboxKind
    source: str = "user"
    created: datetime = field(default_factory=lambda: datetime.now(UTC))
    # 这条输入是为哪个 task 来的。**可选**：普通对话永远不填，于是 `turn/start`
    # 里也不会有 task_id——"这一轮属于某个任务"因此是一个有信息量的信号，
    # 而不是一个每条记录都有的字段。
    task_id: str | None = None
    # 用户随消息附上的图片（聊天窗口粘贴/上传的截图）。默认空，所以纯文本输入
    # 的行为逐字不变。图片用 `file://` 引用落盘文件，编码推迟到发请求那一刻
    # （见 openai_compat._image_url），日志里只存路径不存 base64。
    images: tuple[ImageBlock, ...] = ()
    # 程序说明（A01）：随附件自动生成的包装文本（附件路径/读取指引），由调用方
    # （API 层 _prepare_attachments）单独传入。**不拼进 text**——text 从此只有用户
    # 原话，约束抽取/回查/展示不会再把包装语当成用户要求。落盘存独立字段，
    # 出口渲染（openai_compat._user_content）才注入模型载荷。
    program_note: str = ""


def is_internal_instruction(item: InboxItem) -> bool:
    """这条输入是不是运行时的内部控制指令。

    判据只有来源身份，不看文本内容。按内容判断（"这句像不像命令"）等于把权限
    判定交给一个能被措辞绕过的启发式：任何人只要把话说得像命令就能提权。
    """
    return item.source in INTERNAL_INSTRUCTION_SOURCES


def turn_task_id(items: Sequence[InboxItem]) -> str | None:
    """这一轮归属哪个 task；判断不了就是 None。

    只在**唯一**时才写。一轮里混了两条不同 task 的输入时硬选一个，等于把执行证据
    挂到错的任务上——那比不挂更糟：不挂至少是诚实的"不知道"，挂错则是一份会
    被后来者当真的假证据。
    """
    ids = {item.task_id for item in items if item.task_id}
    return next(iter(ids)) if len(ids) == 1 else None


def turn_trigger(items: Sequence[InboxItem]) -> str:
    """这一轮是被什么引起的。**只从已核实的身份推导**，不接受调用方直传。

    三档足以回答"这次执行算谁的账"：

    - `user`：有人说了话（包括他打了斜杠命令）。用户在场时一律记 user——这一轮
      确实是他发起的，哪怕同时还有一条内部指令搭车。
    - 可信来源名（当前只有 `driver`）：整轮都是运行时的控制指令。
    - `external`：来源既不是用户也不是运行时。这类输入是**数据**；单列一档是为了
      让"这一轮不是任何人要求的"在日志里查得出来，而不是被混进 user 里。
    """
    sources = {item.source for item in items}
    if "user" in sources:
        return "user"
    if sources and sources <= INTERNAL_INSTRUCTION_SOURCES:
        # 多个可信来源同时出现时取排序后的第一个：同一轮只有一个 trigger 字段，
        # 而定死的取值比 "mixed" 更好查（"mixed" 只说明有多个，说不出是哪些）。
        return sorted(sources)[0]
    return "external"


class SteeringInbox:
    def __init__(self) -> None:
        self._turn: deque[InboxItem] = deque()
        self._step: deque[InboxItem] = deque()

    def push(
        self,
        text: str,
        *,
        kind: InboxKind = InboxKind.NEXT_TURN,
        source: str = "user",
        task_id: str | None = None,
        images: tuple[ImageBlock, ...] = (),
        program_note: str = "",
    ) -> InboxItem:
        item = InboxItem(
            id=f"in_{secrets.token_hex(4)}",
            text=text,
            kind=kind,
            source=source,
            task_id=task_id,
            images=images,
            program_note=program_note,
        )
        (self._step if kind is InboxKind.NEXT_STEP else self._turn).append(item)
        return item

    def claim_turn(self) -> list[InboxItem]:
        return self._drain(self._turn)

    def claim_step(self) -> list[InboxItem]:
        return self._drain(self._step)

    def return_items(self, items: list[InboxItem]) -> None:
        """把未消费的输入放回队首（保持原顺序）。

        只有一种真实场景：claim 之后写 session 日志失败。此时用户的话还没成为事实，
        丢掉等于静默吞掉用户输入——那是比崩溃更糟的失败方式。
        """
        for item in reversed(items):
            target = self._step if item.kind is InboxKind.NEXT_STEP else self._turn
            target.appendleft(item)

    def pending(self, kind: InboxKind | None = None) -> int:
        if kind is InboxKind.NEXT_TURN:
            return len(self._turn)
        if kind is InboxKind.NEXT_STEP:
            return len(self._step)
        return len(self._turn) + len(self._step)

    def discard_scheduled(self, item: InboxItem) -> None:
        """写日志失败可能将本条退回；只移除已认领的外部输入，不能搭下次前台轮。"""
        if item.source == "schedule" and item.kind is InboxKind.NEXT_TURN and item in self._turn:
            self._turn.remove(item)

    def peek(self, kind: InboxKind = InboxKind.NEXT_TURN) -> str | None:
        queue = self._step if kind is InboxKind.NEXT_STEP else self._turn
        return queue[0].text if queue else None

    def empty(self) -> bool:
        return not self._turn and not self._step

    @staticmethod
    def _drain(queue: deque[InboxItem]) -> list[InboxItem]:
        items = list(queue)
        queue.clear()
        return items
