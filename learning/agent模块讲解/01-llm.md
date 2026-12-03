# 01 · llm.py —— 模型接口层：能力 seam 的最底层

> 文件：`agent/llm.py`（约 100 行，全包最底层，无任何内部依赖）

## 一句话定位

定义"模型能做什么"的最小接口（`chat()`），并提供一个规则驱动的 `MockLLM`，让整个 Agent Loop 在没有 API、没有网络的情况下就能跑通。

## 为什么需要这个文件？

Agent 核心逻辑（循环、工具、日志）不应该绑定在任何具体模型厂商上。`llm.py` 用一个 `Protocol` 划出一条**能力 seam（接缝）**：

> Agent 只依赖 `LLM` 这个接口，不知道背后是 MockLLM、Ollama 还是 OpenAI。

想换真模型？写一个实现了 `chat()` 的类传进 `Agent(llm=...)` 即可，核心代码一行不改。这就是依赖倒置：核心不依赖细节，细节依赖核心。

## 核心概念逐个讲

### 1. `Message` —— 会话的通用货币

```python
@dataclass
class Message:
    role: str                 # system | user | assistant | tool
    content: str
    tool_calls: list[ToolCall]   # assistant 专用：模型请求了哪些工具
    tool_call_id: str | None     # tool 专用：这条结果对应哪次调用
```

全包所有模块（session、context、request、core）传递的都是它。四种 role 各有用途：

| role | 谁产生 | 含义 |
|---|---|---|
| `system` | ContextBuilder | 固定规则，每次 build 注入 |
| `user` | 用户/运行时提示 | 输入 |
| `assistant` | 模型 | 输出，可能带 `tool_calls` |
| `tool` | Session 记录工具结果 | 必须带 `tool_call_id` 与某次调用配对 |

### 2. `ToolCall` 与 `LLMResponse`

- `ToolCall(id, name, arguments)`：模型提出的一次工具调用。`id` 是关键——API 协议要求每个 `tool` 消息通过 `tool_call_id` 回指调用，这样模型才知道"这个结果是我要的哪个"。
- `LLMResponse(content, tool_calls)`：模型一次返回。**文本和工具调用不是二选一**，字段都允许为空/非空，协议上允许两者同时出现。

### 3. `LLM(Protocol)` —— 接缝本身

```python
class LLM(Protocol):
    def chat(self, messages: list[Message], tools: list[dict]) -> LLMResponse: ...
```

用 `Protocol`（结构化类型）而不是抽象基类：任何"长得像"的类都自动合规，不需要显式继承。`tools` 参数传的是**纯描述**（name/description/parameters），不含 Python 函数——模型只能看描述，不能执行代码。

### 4. `MockLLM` —— 用规则模拟智能

Mock 的行为逻辑值得细看，因为它演示了 Agent Loop 的本质：

```python
if last.role == "tool":        # 工具结果已回 → 基于结果给最终答案
    return LLMResponse(content=f"已完成，结果是：{last.content}")
if "天气" in text and "get_weather" in available:   # 需要工具 → 发起 tool call
    return LLMResponse(tool_calls=[ToolCall(...)])
return LLMResponse(content=f"(mock) 收到：{text}")   # 其他 → 直接回答
```

它检查的是 `messages[-1]`（最后一条消息）：
- 最后一条是 `tool` → 说明上一轮的调用已结算，给出最终回答（终止循环）；
- 最后一条是 `user` 且命中关键词 → 发起 tool call（驱动循环继续）。

**这揭示了一个本质：Agent 循环的推进力不是"重复请求"，而是每次继续时模型看到的信息变了。** 工具结果作为新消息进入视图，下一轮 LLM 调用是基于结果的继续推理。

另外 `self.calls` 计数器用来生成自增的 `call_{n}` id，保证同一会话内 id 不重复（`tool_call_id` 配对依赖这个）。

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `LLM` Protocol | `packages/llm/llm` 的 `LlmAdapter`（含 `stream()`） |
| `ToolCall` | `ToolCallBlock` |
| `MockLLM` | Harness 测试里也有类似的 mock provider |

刻意简化：Harness 支持**流式输出**（stream），我们第一阶段只要同步 `chat()`；Harness 有 provider 路由/重试，我们没有。

## 关联模块

| 模块 | 关系 |
|---|---|
| [02-tools.md](02-tools.md) | `tools.py` 只 import 本文件的 `ToolCall`，把 `ToolCall` 变成 `ToolResult` |
| [03-session.md](03-session.md) | `session.py` 用 `Message`/`ToolCall`/`LLMResponse` 存事实 |
| [04-request.md](04-request.md) | `request.py` 对 `Message` 序列做前缀指纹 |
| [05-context.md](05-context.md) | `context.py` 组装 `Message` 列表 |
| [06-core.md](06-core.md) | `core.py` 依赖 `LLM` 接口调模型 |
| `main.py` 的 `RecordingMock` | 继承 `MockLLM` 只重写 `chat()` 记录请求——Protocol seam 价值的现场演示 |
