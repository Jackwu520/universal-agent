# WALKTHROUGH — TASK-004：发请求前先算"装不装得下"

> 给第一次读这块代码的人：它是干什么的、怎么验证、怎么扩、现在哪里不行。

## 1. 一句话

给 agent 加了一个**可选的**"发请求前先量一下"的动作：声明了模型上下文窗口（token）之后，
每次调用模型之前先估算这次请求有多大，快装满（>90%）就先把最早的一段历史压成摘要再发，
而不是等网关回一个 400 说装不下、再压缩、再重发。

**不声明窗口时，行为与以前一模一样**——一个字节都不变。

## 2. 为什么需要它（G7）

原来的链路是"乐观发送 → 被 400 打回 → 压缩 → 重试"：

```
_messages → build_request → stream ──400 CONTEXT_OVERFLOW──→ force 压缩 → 重来
```

代价是：一次白跑的请求（真实计费/真实延迟）、用户多等一个往返，而且本地"字符预算"
和网关的"token 上限"本来就是两把尺子——字符够用不代表 token 够用（代码类内容 1 token
只有 3~4 个字符，中文更少）。

新增后的链路：

```
_messages → 【估算 → 超过 90% 就 force 压缩 → 重建 messages】→ build_request → stream
```

400 兜底那条路**仍然在**，只是不再是第一道防线。

## 3. 怎么工作的

### 3.1 估算（`meter.py`）

`TokenMeter.estimate(messages, tools)` 是纯函数，两段口径取大者：

1. **字符启发式**：消息文本 + assistant 的工具调用参数 + 每条消息 4 token 固定开销 +
   工具 schema 的 `name + description + 参数 JSON`，统一按 `ceil(chars / 2.5)` 折算。
   系数 2.5 是**故意取小**的（宁可多压不可溢出）。
2. **锚点校正**：`record()` 记下的上一次真实 prompt tokens。启发式对中文/图片/模板偏乐观，
   而 provider 亲口说的用量是硬事实，所以 `max(启发式, 锚点)`。

它**不写状态**：连续调两次结果相同，`snapshot()` 前后不变（有测试守着）。

### 3.2 门槛（`loop.py` 的 `_drive`）

```python
window = self._config.context_window_tokens        # 0 = 关闭
if window > 0 and not presend_compacted:           # 每 turn 一次
    presend_compacted = True                       # 先置位：失败也不重试
    estimated = self._meter.estimate(messages, tool_specs)   # 异常 → 0
    if estimated > window * 0.9:
        if await self._maybe_compact(spec, turn, force=True):
            messages = self._messages(spec)        # 压完必须重新装配
```

三个细节都是有原因的：

- **`window > 0` 才进**：默认路径连估算都不调用（`estimate` 零调用有 spy 测试证明）。
- **`presend_compacted` 在调用前就置位**：摘要调用要钱，失败后每步重试会变成一个
  花钱死循环而上下文一点没短。
- **与 `overflow_retried` 分开**：前者是"我算出来要压"，后者是"上游已经打回了"。
  共用一个开关会让 400 兜底路径在发前压过之后就失效。

### 3.3 记账（顺带把死代码接上）

`TokenMeter` 以前全仓零调用。现在每一步拿到 `folded.usage` 就 `record()` 一次，
既给锚点供数，也让 `snapshot()` 第一次有了真实内容。

## 4. 目录与关键位置

| 位置 | 作用 |
|---|---|
| `agent/intelligence/contracts/meter.py` | `TokenMeter`（`record`/`_pressure`/`snapshot` 既有，`estimate` 新增） |
| `agent/runtime/agent_loop/loop.py:163` | `AgentConfig.context_window_tokens`（0 = 关闭） |
| `loop.py:257` | `self._meter = TokenMeter(context_window=...)` |
| `loop.py:643-680` | 发前检查块 |
| `loop.py:750` | `self._meter.record(folded.usage)` |
| `tests/unit/test_token_estimate.py` | 估算的纯函数契约 |
| `tests/integration/test_presend_compaction.py` | 发前压缩的端到端契约 |

## 5. 怎么跑、怎么验证

```bash
cd E:/ua-wt/task-004
PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest \
  tests/unit/test_token_estimate.py tests/integration/test_presend_compaction.py \
  -o addopts="" -q -p no:cacheprovider
```

想亲眼看"它真的提前压了"，把日志级别调到 WARNING 再跑集成用例，会看到：

```
prompt estimated at 6339 tokens > 90% of window 4000, compacting before send (session=... turn=1 step=1)
```

想验证"默认没变"，把 `context_window_tokens` 留成默认 `0`，对比 `FakeLlm.requests[0]`：
消息条数、system 文本、工具集与不加这个字段时逐条一致（
`test_zero_window_keeps_baseline_behaviour` 就是这么比的）。

## 6. 怎么扩展

- **换 provider 校准系数**：只改 `meter.py` 的 `_CHARS_PER_TOKEN`（和
  `_MESSAGE_OVERHEAD_TOKENS`），别在 `loop.py` 里加第二个系数。
- **接生产配置**：给 `Settings` 加 `UA_LLM_CONTEXT_WINDOW` 一类的字段，装配 `AgentConfig`
  时填进 `context_window_tokens`（本任务明确不做，另开任务）。
- **收紧/放宽触发点**：改 `_PRESEND_COMPACT_RATIO`（模块常量，一处生效）。
- **加图片成本**：需要把图片 token 估到 `estimate` 里；注意 `agent/context/**` 的
  `IMAGE_CHARS` 不能反向 import（分层会红），要么在 `intelligence/contracts` 里另设常量，
  要么把它下移到 contracts。

## 7. 当前限制（诚实清单）

1. **不是真实 token 计数**：字符启发式，没有 tokenizer。精度校准归 P3 真机回放。
2. **图片算 0**：首轮带图请求会被低估（第二轮起锚点会补上）。
3. **每 turn 只压一次**：同一 turn 里第二步又被工具结果撑爆时不再压，交给 400 兜底。
   这是刻意保守（每步一次摘要调用太贵）。
4. **默认不启用**：`context_window_tokens` 默认 0，且尚未接 `Settings`——现在只能在代码/
   测试里显式传。
5. **`rebind()` 不重建 meter**：换窗口后 `context_pressure` 的除数是旧的。
   当前无消费者。
