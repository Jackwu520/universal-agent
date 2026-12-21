"""Agent 运行配置（CLEAN-04 归位：原定义于 agent/loop.py，脱离循环依赖）。

AgentConfig 是纯数据装配契约：loop / loop_support / bootstrap 装配层与 API
都要读它，但它不依赖任何一方的运行时——独立成模块后 loop_support 的类型
声明不再与 loop.py 形成 mypy 循环解析。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from universal_agent.model.retry import RetryPolicy


@dataclass(slots=True)
class AgentConfig:
    max_steps: int = 24
    max_chars: int = 160_000
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # 压缩阈值用比例而不是绝对值：这样调 max_chars 时压缩会跟着走，
    # 不会出现"预算调大了但压缩还按旧数字触发"的错配。
    compaction: bool = True
    compact_at: float = 0.6
    compact_keep: float = 0.35
    # 工具结果压力阈值（字符）。**默认 0 = 关闭**，行为与引入前逐字一致。
    # >0 时，单 turn 内可见历史里的工具结果累积字符一旦超过它，就在 step 边界
    # 集中压一次（复用现有 Compactor，不新建压缩器）。它比 `compact_at × max_chars`
    # 小得多：后者对 300k 预算是 210k，而联网调研 30 步就能堆到 66k——等到 210k
    # 早已把窗口吃满。压完写 compaction 事件、建立新稳定前缀；每 turn 最多因压力
    # 压一次，避免反复改写同一批旧结果。
    tool_result_compact_chars: int = 0
    # 模型上下文窗口（token）。**默认 0 = 关闭**，压缩仍只由 `compact_at × max_chars`
    # 的字符口径触发——与引入本字段之前逐字一致（见 DEC-002 口径 A）。
    # 只有 > 0（或 `CallSpec.capability` 显式声明了窗口）时才在发请求前按 token
    # 估算提前压一次；它**不替代** `max_chars` 的字符裁剪，两套度量职责不重叠：
    # 字符预算决定"平时留多少历史"，token 窗口只决定"这一次会不会装不下"。
    # 生产装配见 `platform/bootstrap` 的 `_turn_deps`。
    context_window_tokens: int = 0
    # 输出预留（token）。`0` = 沿用现有 `max_tokens`（`CallSpec.params`，缺省 2048）。
    # 有效输入预算 = 窗口 − 输出预留 − 安全余量（见 `effective_input_budget`）。
    max_output_tokens: int = 0
    # 安全余量（token）。`0` = 自动 `max(256, 5% × 窗口)`；显式值按 `margin / 窗口`
    # 折算成比例传入纯函数，仍受 `effective_input_budget` 的 256 下限约束。
    safety_margin_tokens: int = 0
    # 整轮总时长上限（秒）。**默认 None = 关闭**：不记 deadline、循环顶不检查，
    # 与引入本字段之前逐字一致（DEC-003 §6.3）。它与 `max_steps` 是**两个独立闸门**，
    # 谁先到谁结束——步数上限回答"还能试几次"，时间上限回答"这一轮已经花了多久"。
    # 生产装配见 `platform/bootstrap` 的 `_turn_deps`（唯一接线方向 Settings → AgentConfig）。
    turn_timeout_s: float | None = None
    # —— Context 2.0（任务工作记忆 / 任务状态 / 混合回查 / 压缩保护）——
    # **默认 False**：关闭时事件流、system 文本与压缩/裁剪行为与引入前逐字一致，
    # 旧会话与既有断言不受影响；开启后才写任务记忆/生命周期/诊断事件并注入任务状态块。
    context_2_0: bool = False
    # 动态任务信息块（有效决策/失败记录/待确认/产物引用）是否随核心块注入 system；
    # 关闭时只保留核心任务状态，回查工具仍可手动取回动态信息。
    context_dynamic: bool = True
    # 任务回查/笔记工具（task_recall / task_note）是否可用。关闭时装配层不注册这两个
    # 工具，服务端入口也返回 TOOL_BLOCKED；核心任务状态与约束抽取不受此开关影响。
    context_recall: bool = True
    # 任务状态核心块 / 动态块的字符上限（起点配额；实际按可用预算打包，超出明说条数）。
    task_state_core_chars: int = 800
    task_state_dynamic_chars: int = 1_200
    # 未知窗口时的保守 token 窗口（**独立 opt-in，0 = 关闭**）。开启后即使模型未声明
    # 上下文窗口，也按该保守值执行发前预算判定，并在判定原因里标注 `conservative`——
    # 任务书要求不能因为窗口未知就直接跳过保护。
    conservative_window_tokens: int = 0
    # 无 Goal 的静默轻量任务在连续 N 轮没有新消息后自动过期清理（0 = 不过期）。
    lightweight_task_ttl_turns: int = 0
    # 轻量工具发现与按需加载（Context 2.0）。`tool_discovery=False` 回到"全量工具定义
    # 直接提供 + 紧预算按优先级精简"的兼容路径；`tool_discovery_threshold` 是直接提供
    # 全量定义的注册工具数上限（常用小工具集直接全给；超过后只常驻必要工具 + 发现入口，
    # 其余按需 search/load）。
    tool_discovery: bool = True
    tool_discovery_threshold: int = 32
    # 段级增量：把"只活一步"的瞬时节（drift / steps）从 system 移到 user 快照，
    # 让 system 前缀在多数步骤间字节稳定（前缀缓存命中）。system 仍是单例，
    # 折叠 / 压缩 / 预算体系不变。默认关闭：瞬时节进 system 与日志是既有契约
    # （见 test_stages/test_turn_stopping/test_drift），开启前需同步这些断言；
    # 且收益依赖网关前缀缓存，100 万窗口下收益有限。设 True 开启。
    split_dynamic_sections: bool = False
    # 摘要 warm prefix：把上一轮真实入院的 system 逐字放在摘要请求最前，命中 KV 缓存。
    # 默认关闭——它改变摘要请求的消息结构（首条从 UserMessage 变 SystemMessage），
    # 且收益依赖网关真的按前缀缓存计费。网关支持缓存时设 True 开启。
    summary_warm_prefix: bool = False
