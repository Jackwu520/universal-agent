# IMPLEMENTATION — TASK-004

> 实际落地的改动。所有行号对应本分支 `HEAD`。

## 1. 文件清单

| 文件 | 动作 | 内容 |
|---|---|---|
| `src/universal_agent/agent/intelligence/contracts/meter.py` | 修改 | 新增 `estimate()` + 常量 `_CHARS_PER_TOKEN`、`_MESSAGE_OVERHEAD_TOKENS` + 私有 `_json_len()`；模块 docstring 补 `estimate` 的定位 |
| `src/universal_agent/agent/runtime/agent_loop/loop.py` | 修改 | `TokenMeter` import；常量 `_PRESEND_COMPACT_RATIO = 0.9`；`AgentConfig.context_window_tokens`；`__init__` 建 `self._meter`；`_drive` 里 `presend_compacted` 开关 + 发前检查块；`folded.usage` 处 `self._meter.record(...)` |
| `tests/unit/test_token_estimate.py` | 新增 | 5 项：单调性 / tools 成本 / 工具调用参数成本 / 锚点 / 纯函数 |
| `tests/integration/test_presend_compaction.py` | 新增 | 4 项：零窗口基线一致 / 零窗口估算零调用 / 小窗口提前压 / 摘要失败不阻塞且只试一次 |
| `docs/development/tasks/TASK-004/*.md` | 新增 | 六份交付物 |

无删除文件；无依赖变化（未改 `pyproject.toml`）；无配置/环境变量变化。

## 2. 关键实现

### 2.1 `meter.py`

- `estimate()` 逐条累加 `len(message.text)`，assistant 额外累加 `len(call.name) + len(json(arguments))`；
  工具按 `name + description + 参数 JSON` 累加。
- `heuristic = ceil(chars / 2.5) + 4 * len(messages)`；返回 `max(heuristic, last_prompt_tokens)`。
- 只读 `self._snapshot`，不写；不写日志；不抛异常（`_json_len` 对不可序列化值回退 `str()`）。

### 2.2 `loop.py`

- `AgentConfig.context_window_tokens: int = 0`（`loop.py:163`），字段上方 6 行注释写清与
  `max_chars` 的职责边界。
- `self._meter = TokenMeter(context_window=self._config.context_window_tokens or None)`
  （`loop.py:257`）。
- `presend_compacted = False`（`loop.py:612`），与 `overflow_retried` 并列但独立。
- 发前检查块（`loop.py:643-680`）：`window > 0 and not presend_compacted` → 先置位 →
  `estimate`（异常 → 0 + warning）→ 超过 `window * 0.9` → `_maybe_compact(..., force=True)`
  → 返回 True 才 `messages = self._messages(spec)` 重建。
- `self._meter.record(folded.usage)`（`loop.py:750`），紧邻 `usage = usage + folded.usage`。

## 3. 与原设计的差异

1. **`estimate` 多算 assistant 的工具调用参数**（设计 §3.1）。任务书公式只提"消息文本"，
   但 `AssistantMessage.text` 不含 `ToolCallBlock.arguments`，不算就是稳定低估。判据仍是
   同一把字符尺子，且方向是"更保守"，符合 `DEC-002` §4.5。已加用例
   `test_tool_call_arguments_are_counted` 守护。
2. **`_json_len()` 私有辅助**：`json.dumps(..., sort_keys=True, default=str)` 包在 try 里，
   保证"估算不得抛异常"。任务书未提，属实现细节。
3. **集成用例 4 项而非 3 项**：把"`estimate` 一次都不被调用"（验收标准）拆成独立用例
   `test_zero_window_never_calls_estimate`，用 `monkeypatch` 计 spy 调用次数。
4. **`estimate` 不单独处理图片**：`ImageBlock` 不计入字符数。理由：`context/builder` 的
   `IMAGE_CHARS` 在 `agent/context/**`，`intelligence/contracts` 反向 import 会破坏分层；
   且锚点校正会兜住"上一轮真实 prompt tokens"。已登记为剩余风险（HANDOFF §5）。

## 4. 未完成 / 明确不做

- `context_window_tokens` **未接 `Settings` / 生产装配**（任务书非目标，另开任务）。
- 未在 `rebind()` 中重建 meter：`snapshot().context_pressure` 的除数据此可能在 rebind 后过期。
  当前 `context_pressure` 无消费者，登记为剩余风险。
- 未做真实 token 计数、未引入 tokenizer。
- 未改 `_maybe_compact` / `Compactor` / `_messages` / 事件格式 / `TurnEndReason` / 错误码。

## 5. 配置依赖变化

无。`context_window_tokens` 只有默认值 `0`，无环境变量、无 `Settings` 字段、无默认值变更。
