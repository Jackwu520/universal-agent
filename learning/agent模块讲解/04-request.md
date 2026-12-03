# 04 · request.py —— 请求头快照与前缀指纹：KV 缓存的地基

> 文件：`agent/request.py`（约 190 行，依赖 `llm.py` 的 `Message`/`ToolCall`）

## 一句话定位

把"这次请求是在什么配置下构造的"变成**可从日志重建的快照**，并提供一整套前缀稳定性诊断工具。它回答的问题是：**KV cache 为什么命中 / 为什么失效？**

> 相关阅读：[00-总览.md](00-总览.md) 的"主线 2"；测试规格见 `tests/test_request.py`。

## 为什么需要这个文件？

前缀缓存（KV cache / prompt cache）能命中的前提是：**相邻两次请求的字节前缀完全相同**。中间任何一处字节变了（system 变了、工具 schema 变了、参数变了），从变化点往后**全部失效**——而失效是隐形的，你不看账单根本不知道。

所以需要一份"请求构造条件"的**可重建快照**：不是让你去猜上次发了什么，而是从日志里翻得出来。这正是"模型可见即已记录"的延伸——不仅消息要能从日志重建，**请求的构造条件**也要能从日志重建。

## 核心概念逐个讲

### 1. `RequestHeader` —— "怎么调模型"的快照

```python
@dataclass(frozen=True)
class RequestHeader:
    config: CallConfig           # provider/model/temperature/max_tokens
    tools: tuple[dict, ...]      # 工具 schema（按顺序！）
```

两个容易被忽略的设计点：

- **system prompt 不在 header 里**。Harness 源码里 `system?: never` 保留了这个字段但禁止使用——因为 system 属于**消息**（model 看到什么），不属于请求**配置**（怎么调模型）。这个区分很重要。
- **tools 是 tuple 且顺序敏感**。工具 schema 在请求里按顺序序列化，调换顺序 = 字节变了 = 缓存失效，所以 `header_equals()` 按顺序逐个比较。

### 2. `CallConfig` —— 影响请求字节的所有采样参数

provider/model 影响路由与分词；temperature/max_tokens 影响采样。这些字段变了同样会导致请求字节变化，所以必须进 header——**判断"前缀是否稳定"必须穷尽所有影响字节的变量**。

### 3. `RequestContext` —— 路由元信息 + system 指纹

```python
@dataclass(frozen=True)
class RequestContext:
    provider: str
    model: str
    context_window: int | None = None
    system_prompt_hash: str = ""     # 非 Harness 原字段，是我们的补充
```

`system_prompt_hash` 是刻意加的：我们的 system 由 ContextBuilder 注入在消息头部（Harness 是写进日志的 system/message），改 system 会改掉请求字节头部 → 必须能被检测到。core.py 用 `RequestContext` 的变化来触发 `reason="series"`。

### 4. `canonical_header()` —— 规范化：消灭伪变更

```python
return RequestHeader(config=config, tools=tuple(tools) if len(tools) > 0 else ())
```

空工具列表时不留 `tools: []` 字段——否则"没有工具"和"空工具列表"会被当成两种不同的请求，造成伪"变更"事件。规范化让"语义相同的东西字节也相同"。

### 5. `fold_request_header()` —— 从日志离线重建当前 header

```python
state = from_header
for ev in events:
    if ev.kind == "request/header" and ev.payload:
        state = ev.payload["header"]
return state
```

纯函数：给它一段日志，它就能告诉你任意时刻请求是在什么配置下构造的。这是**离线 replay 的基础**，也是 session.py 增量折叠缓存的内核。

### 6. `series_boundaries()` —— 缓存失效审计

列出日志里所有 `request/header` 事件（每个都带 reason: initial/resume/change/series 和 starts_series 标记）。用它回答："这段会话里缓存被重置过几次、分别为什么？"——`main.py` 的 `print_series()` 就是它的直接应用。

### 7. 三个诊断工具（我们自己加的，非 Harness 原机制）

| 函数 | 作用 |
|---|---|
| `message_prefix_keys()` | 每条消息序列化成稳定的 canonical JSON key。逐条比较：第 1..k 条 key 全一致 = 前 k 条消息字节没有漂移 |
| `shared_prefix_len()` | 两条消息序列共享多少条完全相同的前缀消息。缓存命中的直接证据 |
| `prefix_fingerprint()` | 整次请求的 sha256 指纹（前 16 位）。同 series 内应保持"前缀一致、尾部增长" |

注意我们**不写 `cache_control`**——和 Harness 一样，靠"字节稳定"去"碰"服务端缓存。这些工具只做诊断，用于肉眼/测试确认前缀确实稳定。

## 一张表总结：什么导致 series 重置？

| 变化 | 检测者 | reason |
|---|---|---|
| 第一次请求 | `_header_logged` 标志 | `initial`（resume 场景用 `resume`） |
| config 或 tools 变了 | `header_equals()` | `change` |
| 压缩遮蔽改写了视图 | `session.surface_generation` | `series` |
| system prompt 变了 | `RequestContext.system_prompt_hash` | `series`（+ `request/context` 事件） |

不变式：**series 内前缀可复用，跨 series 不可。**

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `RequestHeader` | `request-header.ts` 的 `EpochHeader`（含 `system?: never`） |
| `canonical_header()` | `canonicalHeader()` |
| `header_equals()` | `headerEquals()`（同为顺序敏感） |
| `fold_request_header()` | `foldRequestHeader()` |
| series 边界与 reason | `agent-loop/src/agent.ts` 的 `buildRequest()` |

诚实标注的两处差异：① Harness 的 server 端 KV cache 是隐式的，我们同样不写 cache_control，`prefix_fingerprint()` 只是自加的诊断工具；② Harness 的 startsSeries 由调用方传入 + surface 变化触发，我们简化为 header/system/surface 任一变化都开新 series——不变式相同。

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | 对 `Message` 序列做 canonical JSON 与指纹 |
| [03-session.md](03-session.md) | `fold_request_header()` 被 Session 增量调用；`request/header`、`request/context` 两种事件由这里定义语义 |
| [06-core.md](06-core.md) | `_record_request_header()` 是 series 判断逻辑的完整实现，消费本文件的全部函数 |
| `main.py` | `③` 实测共享前缀、`④` 用 `series_boundaries()` 打印 series 起点 |
| `tests/test_request.py` | canonical/equals/fold/boundaries 的可执行规格 |
