# DESIGN — TASK-004

> 设计相对任务书的**唯一**扩展：`estimate` 在字符启发式里多算了 assistant 的工具调用参数
> （理由见 §3.1）。其余逐条照任务书执行。

## 1. 结构

```
Agent.__init__
  └─ self._meter = TokenMeter(context_window=config.context_window_tokens or None)

_drive(loop)
  while step:
    _messages(spec)                       # 既有：字符裁剪 + context/trimmed
    window = config.context_window_tokens
    if window > 0 and not presend_compacted:      # 新增：发前检查
        presend_compacted = True                  # 先置位，失败也不重试
        estimated = meter.estimate(messages, tool_specs)   # 异常 → 0（fail-open）
        if estimated > window * 0.9:
            if await _maybe_compact(spec, turn, force=True):
                messages = _messages(spec)        # 重建：压完必须重新装配
    build_request(...) → stream_with_retry(...)
    ...
    if folded.usage is not None:
        usage += folded.usage
        meter.record(folded.usage)                # 新增：锚点
```

## 2. 类与函数

### 2.1 `TokenMeter.estimate(messages, tools=()) -> int`

| 项 | 取值 | 理由 |
|---|---|---|
| 系数 | `_CHARS_PER_TOKEN = 2.5` | 中文/代码实测 1 token≈1~3 字符；取小让估算偏大，代价是早压一次 |
| 消息开销 | `_MESSAGE_OVERHEAD_TOKENS = 4` / 条 | 角色模板 token；几百条短消息时不加会显著低估 |
| 工具成本 | `name + description + 参数 JSON`，同一系数折算 | schema 每步重发，是固定成本而非一次性成本 |
| 锚点 | `max(启发式, snapshot.last_prompt_tokens)` | provider 亲口说的 prompt tokens 才是上界 |

返回值：`int`（`math.ceil` 已是 int；`max` 两侧都是 int）。

### 2.2 `AgentConfig.context_window_tokens`

默认 `0`（关闭）。字段注释写清职责边界：0 时压缩只由 `compact_at × max_chars` 触发，
与引入前逐字一致；`>0` 时**额外**在发前用 token 估算提前压一次，不替代字符裁剪。

### 2.3 `Agent._drive` 的局部开关

`presend_compacted`（新增，每 turn 一个局部变量）与 `overflow_retried`（既有，400 兜底）
**刻意分开**：前者是"我算出来要压"，后者是"上游已经打回了"。共用一个会把 400 兜底路径
在发前压过一次之后废掉。

## 3. 取舍

### 3.1 为什么把工具调用参数也算进字符数

任务书的公式是 `ceil(total_chars / 2.5)` + 每条 4 token + tool schema。`AssistantMessage.text`
**不含** `ToolCallBlock.arguments`（它只拼 `TextBlock`）。一个"写整个文件"的调用参数是几千字符，
不算就等于每次工具调用后都低估。这不是新增度量，只是把同一把尺子量全（DEC-002 §4.5
"估算偏保守"），因此实现里计入了 `name + json(arguments)`。

### 3.2 为什么阈值是 `window × 0.9` 而不是 `× 1.0`

窗口要同时装下"输入 + 本次输出"。按 100% 判断时，估算一偏乐观就直接 400——那正是本任务
要消除的路径。10% 同时覆盖 `max_tokens` 与估算误差。

### 3.3 为什么 `window <= 0` 连 `estimate` 都不调用

DEC-002 要求默认路径"零事件、零额外压缩、零额外模型调用"。估算虽便宜，但它会读消息文本、
在异常时打 warning——默认路径不该有这条路径。实现上用 `window > 0` 短路，且由
`test_zero_window_never_calls_estimate` 用 spy 证明（不是只在注释里承诺）。

### 3.4 为什么估算失败是 fail-open

`estimate` 是纯计算，理论上不抛；真抛了也不该阻断会话。捕获后 `estimated = 0` 并打
warning，照常发请求，退回既有 400 兜底路径。反过来的 fail-closed（拒绝发送）会让一次
估算 bug 变成"整个 agent 永久不可用"。

注意与本文件所在模块的不变量 4 不冲突：那条禁止的是 `except Exception` 包住 **LLM 流或工具执行**，
这里是纯计算。

### 3.5 为什么不在 `rebind` 里重建 meter

`rebind` 换的是"每轮参数"。若它同时重建 meter，累计记账（`calls`/`input_tokens`）会被清零；
而当前**没有任何消费者**读这些累计值（`context_pressure` 也未接线）。保持 `__init__` 单点
创建，改动面最小。代价：`rebind` 换窗口后 `snapshot().context_pressure` 的除数仍是旧窗口。
已登记为剩余风险（IMPLEMENTATION §4 / HANDOFF §5），生产装配接线时一并处理。

### 3.6 为什么不用 tiktoken

各 provider 的 tokenizer 不同，引一个"永远对不齐"的依赖换不来正确性，还违反"不新增依赖"。
精度校准归 P3 真机契约回放（DEC-002 §6.3）。

## 4. 异常与边界

| 场景 | 行为 |
|---|---|
| `window == 0`（默认） | 整段跳过，`estimate` 不调用，无事件 |
| `estimate` 抛异常 | 吞掉 → `estimated = 0` → 照常发请求（fail-open） |
| 估算超阈值但 `plan()` 返回 None（历史太短/系统消息除外后不足 3 组） | 不发压缩事件，照常发请求 |
| 摘要调用失败 | `_maybe_compact` 内部已捕获 → 返回 False → 照常发请求 |
| 摘要收益不足（>60% 原文） | 同上，且设冷却（既有逻辑，未改） |
| 压完仍超窗口 | 不再压（本 turn 只一次），交给 400 兜底（`overflow_retried` 未变） |
| 取消（`Cancelled`） | 不在捕获范围内，照常向上传播 |

## 5. 测试设计

单元（`tests/unit/test_token_estimate.py`）：单调性、tools 成本、工具调用参数成本、锚点校正、
纯函数。集成（`tests/integration/test_presend_compaction.py`）：零窗口回归（含"估算零调用"）、
小窗口提前压、摘要失败不阻塞且只试一次。

集成用例的判据刻意用**调用次数**与**请求内容**（`FakeLlm.requests`），而不是"是否抛异常"：
本模块的失败模式都是"静默变成另一种行为"，断言次数与顺序才有意义。
