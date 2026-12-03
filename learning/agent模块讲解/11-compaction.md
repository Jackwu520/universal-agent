# 11 · compaction.py —— 上下文压缩

> 文件：`agent/compaction.py`（约 550 行，依赖 `session.py` + `token_meter.py` + `llm.py`）
> Harness 原型：`packages/compaction`（事务内核）+ `compaction-basic`（触发与策略）+ `compaction-tool-result-pruner`（无模型裁剪）

## 全文件功能概括

上下文窗口是有限资源，而 Session 是 append-only 的——历史只增不减，压力必然越过窗口。压缩走第三条路：**不删历史，追加一条"遮蔽指令"把区间从模型视图里拿掉**。本文件把压缩拆成三层独立机制：

| 层 | 配置/函数 | 管什么 |
|---|---|---|
| 触发 | `threshold_tokens`（`should_compact`） | 压力到多少才动手 |
| 选择 | `retain_tokens`（`select_compactable_range`） | 尾部保留多少原文、切在哪 |
| 事务 | `compact()` 四事件 | 怎么在日志里记账 |

docstring 原话：把它们混成一个函数，就没法解释"为什么每次都压不干净"或"为什么切断了工具对"。

核心约束（全文件最反直觉也最重要）：**切点不能拆开 tool_call / tool_result**——模型发出 tool_call 后必须看到对应 tool_result，否则下次请求带着"悬空工具请求"，多数 provider 直接报错。

## 重要函数解析

### 预算换算

| 函数 | 作用 |
|---|---|
| `resolve_spec(config)` | 比例配置 → 绝对 token 预算。`message_budget = window − reserved_completion`；`pressure_budget = message_budget − headroom`；`threshold = min(window×ratio, pressure_budget)`（小窗口模型必须被 headroom 兜住）；`retain < threshold` 是硬校验，否则压完仍超阈值 |
| `CompactionConfigError` | 配置非法（窗口≤0、预算为负、retain≥threshold）时抛出 |

### 工具配对平衡

| 函数 | 作用 |
|---|---|
| `_node_delta(event)` | 一个节点对"未配对工具调用数"的影响：assistant 带 N 个 tool_call → +N（欠 N 个结果）；tool/result → −1（还掉一个）；其他 → 0 |
| `pairing_balance(session, surface_seqs)` | 从头折叠 delta，返回每个切点是否平衡（未配对数 == 0 才安全）；surface 损坏（悬空 result）直接报错 |
| `tool_pairing_balanced_before(...)` | 查询单个切点的便捷封装 |

Harness 用增量缓存（BalanceCache）避免重算；我们每次全量折叠——同样语义、更少代码，规模小时差别可忽略。

### 区间选择

`select_compactable_range(session, measurement, retain_tokens)` → `SurfaceRange | None`，三步：

```
① 从尾部往前累加 token，直到 ≥ retain_tokens → keep_from_idx（保留区起点）
   方向必须从尾部往前：保留的是"最近的对话"；从头部累加会保留早期、压掉近期
② 可能切在工具对中间 → 向前回退到最近一个平衡切点
③ 区间 = [0, keep_from_idx − 1]；回退到头也没有平衡切点 → 返回 None，不能硬压
```

### 摘要生成

| 函数/类型 | 作用 |
|---|---|
| `SummarizeFn` | `Callable[[Sequence[Message]], str]`——注入式 seam，换真实 LLM 只需一行 |
| `simple_summarizer(messages)` | 确定性摘要（mock 用）：故意很笨，验证的是机制不是文笔；按字符截断保证产出必然小于输入 |
| `frame_summary(summary)` | 给摘要套 preamble + `<compacted-summary>` 标签——摘要走 user/message，会和真实用户指令混在同一角色，frame 让模型区分"背景交代"和"现在的指令" |

### 压缩事务（Compactor）

| 方法 | 作用 |
|---|---|
| `should_compact(measurement)` | `total_tokens >= threshold_tokens`，第一道门 |
| `compact_if_needed(session)` | 测压 → 未达阈值返回 None（绝大多数 step）；达标 → 选区间 → 跑事务 → 重测 → 仍超再压（最多 retries+1 次）；压不动就放弃 |
| `compact(session, selected)` | 四事件事务（见流程图）：收缩断言（摘要必须比原文小，否则无收益）+ 失败闭合（except 里写 `end(error)` 再 raise，否则日志留下没配对的 start，下次启动永久卡住） |
| `_validate_range(session, selected)` | 区间存在、非空、两端都是平衡切点——**发生在写任何事件之前**，非法请求不污染日志 |

### 无模型裁剪

| 函数 | 作用 |
|---|---|
| `prune_tool_result(text, config)` | 超 8192 字符 → 头 4096 + 标记 + 尾 1024。**排在摘要之前**：裁剪是微秒级零 token，摘要是完整 LLM 调用——成本差几个数量级。保头保尾砍中间：头部有命令回显/文件开头，尾部有错误/结论，中间常是大段重复 |

## 文件流程图

```
每个 step 开始（core._maybe_compact，必须在 _record_request_header 之前）
   │
   ▼
compact_if_needed(session)
   ├─ meter.measure → should_compact？
   │      └─ 未达阈值 → None（绝大多数 step 走这条路，零开销）
   ▼ 达标
select_compactable_range
   ├─ ① 尾部往前累加 → 保留区起点 keep_from_idx
   ├─ ② 回退到工具配对平衡切点（不能拆开 tool_call/result）
   └─ 无可压区间 → None（放弃，不硬压）
   ▼
compact(session, range) ──── 四事件事务 ────
   │
   ├─ ① append_compaction_start        拿锁（崩溃可检测：未配对的 start = 半途事务）
   │
   ├─ ② summarize(messages)            摘要生成（可注入；真实场景=LLM 调用，可能失败）
   │      └─ frame_summary 包上 preamble + <compacted-summary> 标签
   │
   ├─ 收缩断言：framed_tokens >= shadowed_tokens？
   │      └─ 是 → append_compaction_end(error) + raise（无收益白花钱）
   │
   ├─ ③ append_compaction_summary      审计事实：摘要+区间+shadow price（不进视图）
   │
   ├─ ④ append_compaction_replace      user/message + surface_op = 真遮蔽
   │      └─ surface_generation +1（series 必须重置）
   │
   └─ ⑤ append_compaction_end          释放锁（失败路径也必须闭合！）
   │
   ▼
重测 → 仍超阈值 → 回到"选择"再压一轮（≤ retries+1）
   ▼
返回 CompactionResult → core.compaction_log（审计）
```

## 关联模块

| 模块 | 关系 |
|---|---|
| [03-session.md](03-session.md) | 四事件 append 方法 + `append_summary_with_replace` 便捷封装；`message_event_seqs()` 保证区间按"消息序号"换算不错位 |
| [08-token_meter.md](08-token_meter.md) | meter 供压力测量与节点价格；`estimate_message` 供 shadow price 与收缩断言；Agent 强制测量/压缩共用一个 meter（两份结论可能不一致） |
| [06-core.md](06-core.md) | `_maybe_compact` 每 step 前置（先于 header 记录）；`compaction_log` 留存结果 |
| `real_run.py` | `--compact` 模式：真实 LLM 摘要器 + 6k 小窗口触发自动压缩 |
| `tests/test_compaction.py` | 预算、配对、区间、事务、失败闭合的规格 |
