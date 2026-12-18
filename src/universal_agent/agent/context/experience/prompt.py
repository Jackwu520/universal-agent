"""提炼子会话的提示词。**只有这一段**，不含任何装配逻辑。

## 为什么单独一个文件

它是这个子系统里唯一"对模型说话"的地方。写成常量放在 `watch.py` 里，会让那个文件
同时负责调度与措辞，而措辞是要反复改的那一半（改一次要不要重跑全部用例？不是）。
分出来之后：调度可以离线测，措辞可以单独读。

## 三条硬约束，都写进提示词里

1. **只写"该怎么做"，不写"发生过什么"。** 事件的经过已经在 `experience_write` 的
   出处里了，正文再复述一遍，等于把一条可检索的结论写成了流水账。
2. **只能引用材料里出现过的 seq。** 材料（`ExperienceDigest.render()`）逐条给出了
   调用与结果的 seq；把可引用的 seq 直接列在指令里，比让它从正文里自己找可靠得多。
   服务端还会逐条核对，所以这里多给一层是省一次白跑，不是安全边界。
3. **没得写就不写。** 一个信号只说明"这一段值得看一眼"，不说明"这一段一定有经验"。
   逼它产出只会得到编出来的经验——而候选是要人一条条读的，噪声的代价落在人身上。

## 不写什么

不提"你可以确认/拒绝"：那两个工具根本没给它（子会话的工具集只有 `experience_write`
一条）。写进提示词里描述一个它没有的能力，只会让它去试、失败、然后把失败写进正文。
"""

from __future__ import annotations

from collections.abc import Sequence

from universal_agent.agent.context.experience.digest import ExperienceDigest
from universal_agent.agent.context.experience.origin import origin_seqs_from_digest

# 指令正文。措辞刻意短：它每跑一次就是一次完整的模型调用，而材料本身才是主体。
INSTRUCTIONS = """\
你在后台读一段刚结束的会话，判断里面有没有值得留下来的经验。用户看不到你的回复，
所以不要写给人看的开场白、总结或提问——你的产出只有工具调用。

判断标准：这段材料里有没有一条**可复用**的结论。三类都可以：
- solution：某个问题在什么条件下怎么解决；
- procedure：一组真的跑通了的操作步骤；
- pitfall：这么做的后果是什么，别这么做。

写的时候：
- text 写"该怎么做 / 别怎么做"，不写"我先试了 A 又试了 B"——经过在出处里，正文只放结论。
- **observed 必须是材料里的原文，逐字复制**：从某一段工具结果、报错或用户原话里原样
  摘 6~300 个字，不要改写、不要概括、不要把两处拼起来。服务端会拿它做子串核对，
  核不到就整条拒绝（连候选都不会生成）。行首的 `| ` 前缀会先被剥掉，其余一个字都不能变。
- 摘录**不要跨过"输出已截断"的边界**：那之后的内容你并没有真正看到。
- 推断出来的原因放 inference，不要写进 text 当定论。没有原文支撑的原因是猜测，
  审核者要在"这是推断"的前提下读它；写成结论就是在骗人，而被骗的是最后要点头的人。
- conditions 写适用条件（需要什么权限、什么环境、什么前提），写不清就别写这条。
- seqs 只填下面列出的可引用 seq。填别的会被服务端整条拒绝，那条经验就白写了。
- 最多写两条。没有值得留的就不调用任何工具——**空手而归是正常结果**，编一条不是。

注意：子串核对只能证明"这句话确实在材料里出现过"，证明不了"由它推出的结论是对的"。
所以不要为了让核对通过，挑一句无关的原文来凑——那正是最坏的一种候选：它有出处，
但出处与结论无关，而审核者会以为它被机器核过。

只调用 experience_write。你不能确认、修改或删除已有经验，那些要等用户裁决。
"""


TASK_END_INSTRUCTIONS = """\
一个任务刚刚结束或释放。你在后台读这个任务留存的事实记录，判断里面有没有值得留下的可复用经验。
用户看不到你的回复，所以不要写开场白、总结或提问——你的产出只有工具调用。

判断标准：有没有一条**可复用**的结论（solution / procedure / pitfall 都可以）。
- text 写"该怎么做 / 别怎么做"，不写流水账。
- observed 必须是材料里的原文，逐字复制，6~300 个字，不要改写、概括或拼接；服务端会做子串核对。
- seqs 只填下面列出的可引用 seq；填别的会被服务端整条拒绝。
- conditions 写适用条件；推断出来的原因放 inference，不要写成定论。
- 最多写两条。没有值得留的就不调用任何工具——空手而归是正常结果。
- 只调用 experience_write。你不能确认、修改或删除已有经验，那些要等用户裁决。
"""


def render_task_end_prompt(
    *,
    headline: str,
    lines: Sequence[str],
    seqs: Sequence[int],
) -> str:
    """任务终态经验提炼的提示词：任务事实材料 + 可引用 seq 清单。"""
    citable = ", ".join(str(seq) for seq in seqs) if seqs else "（无）"
    body = "\n".join(lines) if lines else "（没有可提炼的记录）"
    return (
        f"{TASK_END_INSTRUCTIONS}\n"
        "---\n\n"
        f"任务：{headline}\n\n"
        f"{body}\n\n"
        "---\n\n"
        f"可引用的 seq（只能填这些，逗号分隔）：{citable}\n"
    )


def render_extract_prompt(digest: ExperienceDigest) -> str:
    """指令 + 证据材料 + 可引用 seq 清单。

    seq 清单放在最后：模型读到最后一条指令时，手上正好是它能填的那串数字。放在
    材料之前，它得先记住一串数再读几十行材料，读到后面早就丢了。

    分隔符用**逗号**，与 `ExperienceWriteArgs.seqs` 的解析口径一致。用中文顿号更
    好读，但模型会照抄过去，而工具只认逗号——那是一次白跑的调用，失败信息还是
    "seqs must be comma separated integers"。
    """
    seqs = origin_seqs_from_digest(digest)
    citable = ", ".join(str(seq) for seq in seqs) if seqs else "（无）"
    return (
        f"{INSTRUCTIONS}\n"
        "---\n\n"
        f"{digest.render()}\n\n"
        "---\n\n"
        f"可引用的 seq（只能填这些，逗号分隔）：{citable}\n"
    )


__all__ = [
    "INSTRUCTIONS",
    "TASK_END_INSTRUCTIONS",
    "render_extract_prompt",
    "render_task_end_prompt",
]
