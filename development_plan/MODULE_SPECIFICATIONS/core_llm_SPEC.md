# SPEC：core/llm — 模型无关的流式契约与适配器

> 源码快照 2026-12-11 · 7 个模块文件 · 依赖：kernel（+自身）；不得依赖 session/tool/agent。
> 本模块与 agent/tools 并列为"最经得起审的两层"（agent_readiness §3.2）。

---

## 1. 模块目标
定义模型无关的请求/流契约，提供 OpenAI 兼容适配器、流折叠、重试与 Token 记账，让 Agent 不认识具体 provider。

## 2. 职责范围
- 7 种 `StreamChunk` 的闭集与折叠（`fold_chunks`）
- provider 注册与模型路由（`LlmRegistry` / `CallSpec` / `ModelSelection`）
- HTTP/SSE 解析、错误分类（`openai_compat.py`）
- 流式重试（只在首 chunk 前）
- Token 事后记账（`TokenMeter`）

## 3. 非职责范围
- 不知道 session / tool / agent 存在（原则 1）
- 不做压缩决策（在 agent/runtime/compact.py）
- 不做工具选择（在 Agent）
- ReasoningBlock 只在流与日志存在，**不回传 provider**

## 4. 当前实现（源码核实）
文件：`types.py`（StrictModel 家族 + 7 chunk）、`adapter.py`（`LlmAdapter(Protocol)::stream`）、`openai_compat.py`（适配器 + SSE 解析 + usage 映射 + 图片注入）、`registry.py`（`LlmRegistry`：`register`/`set_default`/`prepare`/`build_request`/`from_env`）、`fold.py`（`fold_chunks`）、`retry.py`（`stream_with_retry`）、`meter.py`（`TokenMeter.record/_pressure/snapshot`）。

测试：`test_llm_fold.py`(13) · `test_openai_compat.py`(26) · `test_llm_registry.py`(4) · `test_llm_retry.py`(5) · `test_llm_meter.py`(3) · `test_context_budget.py`(15) · `test_live_provider.py`(live, 默认跳过)。

## 5. 目标能力
保留协议层；补**事前 token 估算**（G7，P1）与**LLM 请求级超时**（G10，P1）。不新增第二套适配器协议。

## 6. 现有类清单
`StrictModel`·`TextBlock`·`ReasoningBlock`·`ToolCallBlock`·`ImageBlock`·`WidgetBlock`·`FinishReason`·`Usage`·`SystemMessage`·`DeveloperMessage`·`UserMessage`·`AssistantMessage`·`ToolResultMessage`·`LlmErrorInfo`·`BlockStart`·`TextDelta`·`ReasoningDelta`·`ToolCallDelta`·`BlockEnd`·`UsageChunk`·`FinishChunk`·`ToolSchema`·`LlmRequest`·`LlmAdapter`·`FoldedStream`·`_Builder`·`MeterSnapshot`·`TokenMeter`·`OpenAiCompatConfig`·`OpenAiCompatAdapter`·`_Picture`·`ModelSelection`·`CallSpec`·`LlmRegistry`·`RetryPolicy`·`RetryRecord`。

## 7. 候选新增类
无。Token 估算作为 `TokenMeter.estimate()` 方法加入（候选），不新增类。

## 8. 需要调整职责的类
- `TokenMeter` — **MODIFY（候选）**：加 `estimate(messages, tools) -> int` 事前启发式估算（字符启发 + usage 锚点校正）；不改 `record` 语义。
- `RetryPolicy` — **MODIFY（候选）**：加 `request_timeout_s` 字段（G10）；`stream_with_retry` 打开流时套超时。
- `OpenAiCompatAdapter` — **KEEP**；`LlmRegistry` — **KEEP**；`fold_chunks` — **KEEP**。

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `fold_chunks` | `(chunks: Iterable[StreamChunk]) -> FoldedStream` | 7 chunk → AssistantMessage+FinishReason+Usage；usage 必先于 finish；max_tokens 且无 tool_calls → MAX_TOKENS；截断的 tool-call 丢弃 | `Agent._drive` → _builder_for/_fold_tool_call | 协议违规 → AgentError | test_llm_fold | KEEP |
| `stream_with_retry` | `async (open_stream, policy, *, cancel=None, on_retry=None) -> AsyncIterator[StreamChunk]` | 首 chunk 前可重试；之后不重试；`Cancelled` 不被吞；重试调 on_retry → log.llm_retry | `Agent._drive` → adapter.stream | 可重试错误按 RetryPolicy | test_llm_retry | KEEP |
| `LlmRegistry.prepare` | `(selection=None) -> CallSpec` | 冻结本次调用配置代 | `Agent._drive`/`Compactor.summarize` | — | test_llm_registry | KEEP |
| `LlmRegistry.build_request` | `(spec, messages, tools=None, *, session_id=None) -> LlmRequest` | session_id 必带（网关路由） | `Agent._drive` | — | test_llm_registry | KEEP |
| `LlmRegistry.from_env` | `classmethod(env, *, transport=None) -> LlmRegistry` | env 装配 OpenAI 兼容 provider | `Runtime.create` | 缺 key → 配置失败 | test_llm_registry | KEEP |
| `OpenAiCompatAdapter.stream` | `async (request, *, cancel=None) -> AsyncIterator[StreamChunk]` | HTTP 生命周期 + SSE 解析 + 错误分类 + 取消检查 | stream_with_retry → _parse/_iter_sse | 400 overflow → ErrorCode.CONTEXT_OVERFLOW | test_openai_compat | KEEP |
| `is_overflow` | `(status: int, body: str) -> bool` | 区分"装不下"与"写错了" | _parse → — | — | test_openai_compat | KEEP |
| `to_usage` | `(raw, schema) -> Usage` | usage 多 schema 兼容 | _parse | — | test_openai_compat | KEEP |
| `TokenMeter.record` | `(usage: Usage) -> None` | 累加 input/cacheRead/cacheWrite（互斥） | `Agent._drive` → — | — | test_llm_meter | KEEP |
| `TokenMeter._pressure` | `(usage) -> float|None` | 仅 context_window 配置时算压力，默认 None | metrics/投影 | — | test_llm_meter | MODIFY（候选估算） |
| `TokenMeter.estimate` | **候选** `(messages, tools=None) -> int` | 发请求前启发式估算，usage 锚点校正 | `Agent._messages` 后、build_request 前 | — | 新增 A6-1 | ADD（候选） |

## 10. 数据结构与 Schema
- `LlmRequest`（StrictModel，但**非 frozen**，见 ENGINE_GAP §4.3——候选改进：深冻结，只有 cancel 是活的）
- `Usage` total / `__add__`；`FinishReason` 闭集；7 chunk 类型闭集
- `OpenAiCompatConfig`；`ModelSelection`（deployment name / protocol name 分离，D-016）

## 11. 对外接口
`LlmAdapter.stream` 协议；`LlmRegistry` 的 register/prepare/build_request/from_env；`fold_chunks`；`stream_with_retry`；`TokenMeter`。

## 12. 依赖关系
依赖 kernel（CancelToken/ErrorCode/AgentError）；被 agent/runtime（agent.py、compact.py）、app/product/runtime.py 使用。禁止 import session/tool。

## 13. 调用链
`Agent._drive → LlmRegistry.prepare → _messages → build_request → stream_with_retry → OpenAiCompatAdapter.stream → fold_chunks → log.assistant_message`；`Compactor.summarize → LlmRegistry.prepare/build_request → stream_with_retry`。

## 14. 异常处理
- `LlmError`（ErrorCode 闭集）；`is_overflow` 400 判为 CONTEXT_OVERFLOW → Agent 强制压缩重发一次
- 流协议违规 → `AgentError`，`_drive` 落 `turn/end{error}` 不崩循环
- 重试只包流，**Cancelled 是 BaseException 不被吞**

## 15. 安全要求
- `_is_loopback`：环回地址不交给代理转发
- `validate`（web provider 在 app 层）挡私网；本层 `file://` 图片路径转换 `_file_url_to_path` 只读本地
- 密钥不进日志（`_headers` 只在请求内）

## 16. 单元测试
现有充分（fold 13 / compat 26 / registry 4 / retry 5 / meter 3）。缺失：`400 → force 压缩 → 重发`专门集成测试（A6-2）；事前估算单测（A6-1）。

## 17. 集成测试
`test_agent_loop.py:355` 模型错误收尾；`test_context_budget.py` 字符预算；`test_live_provider.py` 真 provider（默认 skip，不算 VERIFIED）。

## 18. 回归测试
- 七种 chunk 折叠顺序约束（usage 先于 finish）
- 首 chunk 后不重试（防止重复副作用式输出）
- `stream_with_retry` 中取消不被吞

## 19. 验收标准
- `TokenMeter.estimate` 存在且在发请求前被调用，长历史不再等 400（A6-1）
- LLM 请求级超时生效，卡住的假 adapter 被收尾并写 `turn/end{error}`（A6-3）
- 所有既有 LLM 测试全绿，断言不放宽

## 20. 尚未确认的问题
- **命名澄清**：源码中已有 `agent/runtime/context.py::estimate_chars`（字符估算），它**不是**本规格的候选 `TokenMeter.estimate`（token 启发式 + usage 锚点）。前者是纯函数、已被 `ContextBuilder` 使用；后者尚未实现（grep `class TokenMeter` 内无 `estimate` 方法）。接手者勿将两者混淆。
- 非 OpenAI 兼容 provider 线路 UNKNOWN（只有 `test_live_provider.py` 默认跳过覆盖）
- `contextPressure` 投影需 context_window 配置，默认 None（成本/压力看不见）
- `LlmRequest` 深冻结（ENGINE_GAP §4.3）是否纳入本轮——候选，待批准
