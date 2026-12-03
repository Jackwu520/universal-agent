"""Compaction：上下文压缩（触发器 + 区间选择 + 事务）。

对应 DeepSeek Harness packages/compaction 下的两个包：

    compaction/                 词表与事务内核（CompactionResult、四事件协议）
    compaction-basic/           策略与触发（阈值、保留尾部、区间选择、摘要调用）
    compaction-tool-result-pruner/  无模型裁剪（见本文件末尾 ToolResultPruner）

为什么 Agent 需要压缩？

    上下文窗口是有限资源，而 Session 是 append-only 的——历史只增不减。
    跑到某个时刻，"下一次请求"的 token 数必然超过模型能吃的量。
    此时只有三条路：
        1. 不压缩 → 请求直接失败（context window exceeded）
        2. 删历史 → 违反 append-only，回放/审计全失效
        3. 追加一条"遮蔽指令" → 历史留在日志里，但从模型视图消失

    Harness 选第 3 条。它不是"删掉对话"，而是"在日志里追加一个替换操作"。
    这就是为什么压缩之后 session 还能 replay：被遮蔽的事件一条都没丢。

三层机制必须分清（最容易混淆的地方）：

    触发  threshold_tokens   压力到多少才动手（窗口 × 0.8，且不越过 headroom）
    选择  retain_tokens      尾部至少保留多少原文（窗口 × 0.16），
                             并回退到 tool-call/result 的平衡切点
    执行  摘要事务            start → summary → user/message(replace) → end

    三者相互独立：阈值管"什么时候"，retain 管"压到哪里"，事务管"怎么记录"。
    把它们混成一个函数，就没法解释"为什么每次都压不干净"或"为什么切断了工具对"。

一个反直觉但极其重要的约束：**不能把 tool_call 和 tool_result 拆开**。

    模型发出 tool_call 后必须看到对应的 tool_result，否则下一次请求里
    会出现"一个悬空的工具请求"，多数 provider 会直接报错。
    所以压缩切点必须落在一个"工具配对平衡"的位置——见
    tool_pairing_balanced_before()。

我们的裁剪（诚实标注）：
- 摘要由可注入的 summarize 函数生成；MockLLM 场景用确定性 simple_summarizer。
  Harness 用真实 LLM 调用，并且**复用会话前缀**以命中 KV cache（见 summarizer.ts），
  我们保留了这个调用形状的说明，但真实 provider 要等 Phase 8。
- 未实现：overflow 错误触发的压缩重试、model switch 压缩、image offload。
- 未实现：shadow price 与 route price 的区分（我们没有视觉内容，两者同价）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from .llm import Message
from .session import Session, SessionEvent
from .token_meter import TokenMeasurement, TokenMeter, estimate_message