"""漂移检测：把"它在原地打转"变成一句能读到的提示。

为什么需要它：目标是**说出来的意图**，todo 是**说出来的计划**，两者都可以写得
很漂亮然后完全不遵守。模型跑偏时通常不是突然换题，而是三个具体症状之一：

1. 同一调用、同一报错，一遍遍重发（"我以为再试一次就会过"）；
2. 计划写了但一直不推进（每次都在做新动作，没有一步落到清单上）；
3. 目标已经被否掉了还在按老目标走（由 `goal_note` + 用户 clear 覆盖，不在这里）。

这里只做 1 和 2。选了**检测 + 一句提示**，没选"自动纠正"：Runtime 不知道用户想要
什么，替模型改计划只会让偏离更隐蔽。提示放在 system prompt 的运行时区块里，只出现
一步——它是提醒，不是新规则，常驻就变成了噪音。

**为什么不落盘**：这是运行时观察，不是会话事实。落盘会让"重放日志"复现出一句模型
从没见过的提示，而导出的对话里多出一条谁说的都不算的话。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field

from universal_agent.kernel.fingerprint import (
    canonical_json,
    error_head,
)

# 同一调用同一报错，第 3 次就该说了。第 2 次还可以解释为"换了个写法"，
# 第 3 次已经完全一样。
REPEAT_LIMIT = 3

# 计划写完之后 6 步没有任何状态变化，基本可以确定是空转。
# 6 而不是 3：正常的"读文件→改代码→跑测试"三步里，中间那步很少更新清单，
# 阈值太小会把正常节奏也报成漂移。
STALL_STEPS = 6

# 防止 signature 表在失控的 turn 里无限长。超过就整体丢弃——
# 丢掉的代价只是"这次漂移可能不报"，而留着会一直吃内存。
_MAX_SIGNATURES = 64

# 只读工具：同一调用 + 同一内容版本重复出现时，值得给一句"上次已看过"。
# 不包含写入类工具，也不禁止重读——外部改了文件，内容指纹就会变，提示自然消失。
_READ_TOOLS = frozenset(
    {"read_file", "read_image", "read_video", "list_dir", "glob", "grep", "code_outline"}
)


@dataclass(frozen=True, slots=True)
class Drift:
    """一次检测结果。`code` 是给日志/测试用的稳定标识，`text` 是给模型看的话。"""

    code: str
    text: str


@dataclass(slots=True)
class DriftDetector:
    """按步喂进工具结果，在阈值点上吐出一次提示。

    用 `after_step` 而不是"检测事件"：调用方每步结尾问一次就够了，
    不会出现"忘了订阅"导致永不触发。
    """

    repeat_limit: int = REPEAT_LIMIT
    stall_steps: int = STALL_STEPS
    _fails: dict[tuple[str, str, str, str], int] = field(default_factory=dict, repr=False)
    _plan: tuple[tuple[str, str], ...] = ()
    _plan_step: int = 0
    # 只读观察索引：(工具名, 参数) -> (内容指纹, seq, step)。
    # 记的是"看到了什么"，不是"不许再看"；同一 key 内容变了就更新为新观察。
    _reads: dict[tuple[str, str], tuple[str, int, int]] = field(default_factory=dict, repr=False)
    # 按 step 归集的重复读取提示（每步一次，天然只活一步）。
    _read_notes: dict[int, list[Drift]] = field(default_factory=dict, repr=False)

    # —— 输入 ——

    def record_call(
        self,
        name: str,
        arguments: object,
        *,
        is_error: bool,
        code: str | None,
        content: str,
        step: int | None = None,
        seq: int | None = None,
        content_sha: str | None = None,
    ) -> None:
        """记一次工具调用。成功会**清掉**同签名的计数：修好了就不该再被提醒。"""
        signature = _signature(name, arguments, code=code, content=content)
        if not is_error:
            self._fails.pop(signature, None)
            if step is not None and name in _READ_TOOLS:
                self._observe_read(
                    name, arguments, content, step=step, seq=seq, content_sha=content_sha
                )
            return
        if len(self._fails) >= _MAX_SIGNATURES and signature not in self._fails:
            self._fails.clear()
        self._fails[signature] = self._fails.get(signature, 0) + 1

    def _observe_read(
        self,
        name: str,
        arguments: object,
        content: str,
        *,
        step: int,
        seq: int | None,
        content_sha: str | None,
    ) -> None:
        """只读观察索引：同一调用 + 相同内容才算重复；内容变了就是新观察。

        `content_sha` 是治理前原文的指纹：治理头里带递增的重复计数与落盘路径，
        拿治理后文本算指纹会让大文件重复读取永远不被识别。缺失时回退到正文。
        """
        key = (name, canonical_json(arguments))
        digest = content_sha or hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:12]
        previous = self._reads.get(key)
        # 同一批并发读取同一内容：模型还没看到任何一份结果，不算"重复回读"。
        if previous is not None and previous[0] == digest and previous[2] != step:
            seen_seq, seen_step = previous[1], previous[2]
            where = f"seq={seen_seq}" if seen_seq >= 0 else f"第 {seen_step} 步"
            self._read_notes.setdefault(step, []).append(
                Drift(
                    code="repeat_observation",
                    text=(
                        f"重复读取：`{name}` 同一调用上次已在 {where} 观察到相同内容"
                        f"（内容指纹 {digest}）。已有观察可复用；除非文件被外部改过"
                        "或上次读得不完整，否则不必再读同一范围，换参数看其他部分。"
                    ),
                )
            )
        if len(self._reads) >= _MAX_SIGNATURES and key not in self._reads:
            self._reads.clear()
        self._reads[key] = (digest, seq if seq is not None else -1, step)
        # 只留当前步的提示，跨步的过期提示随手清掉（只活一步）。
        for old in [s for s in self._read_notes if s < step]:
            self._read_notes.pop(old, None)

    def record_plan(self, todos: Sequence[tuple[str, str]], *, step: int) -> None:
        """记一次计划快照。内容或状态变了就重置停滞计时——`completed` 从 1 变 2 也算推进。"""
        snapshot = tuple(todos)
        if snapshot != self._plan:
            self._plan = snapshot
            self._plan_step = step

    # —— 输出 ——

    def after_step(self, step: int) -> str | None:
        """这一步结束时该对模型说什么？没有就返回 None。

        只在**阈值点**上返回：第 3/6/9 次重复，第 6/12 步停滞。每次都返回会让
        同一条提示占满后续所有 step，模型很快学会忽略它。
        """
        drifts = self.detect(step)
        if not drifts:
            return None
        return "\n".join(item.text for item in drifts)

    def detect(self, step: int) -> list[Drift]:
        """和 `after_step` 同一套判断，但保留 `code`——UI 要靠它区分各类漂移。"""
        drifts: list[Drift] = []
        drifts.extend(self._read_notes.get(step, ()))
        repeat = self._repeat(step)
        if repeat is not None:
            drifts.append(repeat)
        stall = self._stall(step)
        if stall is not None:
            drifts.append(stall)
        return drifts

    # —— 两条信号 ——

    def _repeat(self, step: int) -> Drift | None:
        worst: tuple[str, int] | None = None
        for signature, count in self._fails.items():
            if count < self.repeat_limit or count % self.repeat_limit:
                continue
            if worst is None or count > worst[1]:
                worst = (signature[0], count)
        if worst is None:
            return None
        name, count = worst
        return Drift(
            code="repeat_failure",
            text=(
                f"检测到重复失败：`{name}` 的同一调用已经以同样的错误失败 {count} 次。"
                "同一条路再走一遍不会变。换方法（换工具、换参数、先读它的 schema），"
                "或者停下来把卡住的地方告诉用户——重复尝试比坦白卡住更浪费时间。"
            ),
        )

    def _stall(self, step: int) -> Drift | None:
        if not self._plan:
            return None
        if all(status == "completed" for _, status in self._plan):
            return None
        elapsed = step - self._plan_step
        if elapsed <= 0 or elapsed % self.stall_steps:
            return None
        done = sum(1 for _, status in self._plan if status == "completed")
        return Drift(
            code="todo_stall",
            text=(
                f"计划已经 {elapsed} 步没有推进（{done}/{len(self._plan)} 完成）。"
                "回头看一眼清单：是这一步比预想的难，还是目标已经变了？"
                "推不动就如实说明并问用户；继续做不在清单上的事之前，先把清单改成真实的样子。"
            ),
        )


def _signature(
    name: str, arguments: object, *, code: str | None, content: str
) -> tuple[str, str, str, str]:
    """把一次失败压成可比较的指纹。

    归一化规则（canonical JSON / 抹数字 / 折叠空白 / 截断 160）在
    `kernel/fingerprint.py`：经验信号检测用的是同一份实现。
    这里只负责拼成元组——drift 要按分量比较，经验侧要的是整串，形状不同但口径相同。
    """
    return (name, canonical_json(arguments), code or "", error_head(content))


__all__ = ["REPEAT_LIMIT", "STALL_STEPS", "Drift", "DriftDetector"]
