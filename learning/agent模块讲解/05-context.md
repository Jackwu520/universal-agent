# 05 · context.py —— 视图组装：每一步"模型看什么"的显式快照

> 文件：`agent/context.py`（约 65 行，全包最小文件，只依赖 `llm.py` 的 `Message`）

## 一句话定位

把"模型这一步看到什么"变成显式对象：**系统指令 + 运行时提示 + 会话投影 + 工具清单 → 一个 `Context` 快照**。它是"记录 ≠ 视图"分离的后半段。

> 相关阅读：[03-session.md](03-session.md)（记录侧）；测试规格见 `tests/test_context.py`。

## 为什么需要这个文件？

Session 是事实记录，但**记录不能直接发给模型**——模型每次调用还需要：

- 一份 system 指令（它是固定规则，不是"发生过的事实"）；
- 一些"此刻才知道"的运行时信息（当前时间、权限状态等，写进日志反而是污染——下次回放时时间已经不对了）；
- 当前可用的工具清单。

`ContextBuilder.build()` 把这三样东西和 Session 的投影结果组装成一次请求的完整输入。**它不存储任何东西，是纯函数式的组装动作**——每次 build 生成新快照，Session 纹丝不动。

## 核心概念逐个讲

### 1. `Context` —— 快照，不是容器

```python
@dataclass
class Context:
    messages: list[Message]
    tools: list[dict] = field(default_factory=list)
```

就两个字段：本次请求的消息全貌 + 工具描述。生命周期只有一次 LLM 调用那么长。它的"临时性"正是设计意图：**视图可以随时丢弃重算，因为真相在日志里**。

### 2. `ContextBuilder` —— system 的唯一住所

```python
class ContextBuilder:
    def __init__(self, system_prompt: str) -> None:
        self.system_prompt = system_prompt
```

system_prompt 放在 builder 里而不是 Session 里，对应 Harness 把 `system/message` 与 `user/message` 分开管理的原因：**system 是规则，不是事实**。改 system 不产生新事件，但会产生新视图——而且（配合 `request.py` 的 `system_prompt_hash`）会触发 series 重置。

Agent 的 `__post_init__` 里：如果没传 context_builder，就用 `self.system_prompt` 构造一个。注意 `core.py` 的注释提醒：`Agent.system_prompt` 只是构造 builder 的初值，真正生效的是 `builder.system_prompt`——前缀稳定性判断必须取"真正发给模型的那份"。

### 3. `build()` —— 组装顺序有讲究

```python
messages = [Message(role="system", content=self.system_prompt)]      # ① system 打头
for note in runtime_notes or []:
    messages.append(Message(role="user", content=f"[运行时上下文] {note}"))  # ② 运行时提示
messages.extend(session)                                              # ③ 会话投影结果
return Context(messages=messages, tools=list(tool_specs))
```

**运行时提示插在 system 之后、历史之前**——这个位置是刻意的：`MockLLM`（和真实模型一样）靠检查"最后一条消息"判断当前状态。如果运行时提示插在末尾，"最后一条是 tool 结果"的判断就被破坏了，循环逻辑会错乱。

另外两点：

- **不修改 session**：`extend` 是复制引用，Message 本身不再被改动（配合 Session 的 append-only 保证前缀稳定）；
- `runtime_notes` 对应 Harness 的 runtime-context 投影：注入视图、不写记录。

### 4. 刻意的"简单"

Harness 里 Context 不是单一模块，散落在 system-prompt / runtime-context / agent.inject() / packages/context/* 中，有 section 排序、变量插值、token 预算。我们收拢成一个最小的 `build()`，**故意没有**这些——第一阶段只要一个清楚的组装动作。等理解了"视图是投影"这个本质，再加预算和排序不迟。

## 数据流中的位置

```
Session（记录）──derive_messages()──▶ 投影消息 ──┐
                                                 ├─ build() ──▶ Context ──▶ LLM.chat()
system_prompt（规则）──────────────────────────┤
runtime_notes（此刻才知道）─────────────────────┘
registry.specs()（工具菜单）─────────▶ Context.tools
```

**记录 → 投影 → 视图 → 请求**，四级流水线，每级职责单一。

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `ContextBuilder.build()` | `packages/core/system-prompt` 的 `SystemPrompt.assemble()` + `agent-loop` 的 runtime-context 注入 |
| `runtime_notes` | runtime-context 投影（注入视图不写记录） |
| system 与事实分离 | system/message 与 user/message 分开管理 |

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | 组装的原材料就是 `Message` |
| [03-session.md](03-session.md) | 输入是 `session.derive_messages()` 的投影结果 |
| [06-core.md](06-core.md) | Agent 持有 builder，每次 step 前调用 `build()`；`_system_prompt_hash()` 直接读 `builder.system_prompt` |
| [04-request.md](04-request.md) | system 变化通过 `RequestContext.system_prompt_hash` 被检测 → 触发 series 重置 |
| `tests/test_context.py` | 组装顺序、不修改 session、runtime_notes 位置的规格 |
