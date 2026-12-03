# 06 · core.py —— Agent Loop：把所有模块串成循环

> 文件：`agent/core.py`（约 155 行，依赖全部其他模块——它是组装者）

## 一句话定位

最小 Agent Loop：`run()` 驱动"投影 → 请求 → 记录 → 执行工具 → 再投影"的循环，直到模型给出不含工具调用的最终答案；并在每次请求前维护 request/header 与 series 边界。

> 相关阅读：[00-总览.md](00-总览.md)；测试规格见 `tests/test_agent.py`。

## 为什么需要这个文件？

前面四个地基模块（session/request/context/tools/llm）各自正确，但没有任何一个会"动"。`core.py` 是唯一知道**执行顺序**的地方：

```
run(用户输入):
    ① append_user()                     ← 用户输入成为事实
    ② 每个 step:
        记录 request/header（必要时）     ← 前缀缓存的前提
        build Context（投影 + 组装）      ← 记录 → 投影 → 视图
        llm.chat()                       ← 调模型
        append_assistant()               ← 模型输出成为事实
        若无 tool_calls → 返回最终答案     ← Turn 结束
        若有 tool_calls:
            每个 call:
                append_tool_call()        ← 记录"请求执行"事实
                executor.execute()        ← 统一入口执行
                append_tool_result()      ← 记录"结算"事实
            continue → 进入下一个 step     ← 模型现在能看到工具结果了
    ③ 超过 max_steps → 强制停止（防死循环）
```

对应 Harness 的 `kick() → turn() → step()` 三层循环，我们压平成一个 `run()`。

## 核心概念逐个讲

### 1. `Agent` —— 组装根，不知道任何业务

```python
@dataclass
class Agent:
    llm: LLM
    registry: ToolRegistry
    max_steps: int = 6
    system_prompt: str = "你是一个有帮助的助手。"
    session: Session = field(default_factory=Session)
    context_builder: ContextBuilder | None = None
    call_config: CallConfig = field(default_factory=CallConfig)
```

**Core 里没有任何 Home / Mobile / 设备概念**——它只知道 LLM 和 Tool。业务工具（天气、计算器、未来家的设备）都是通过 `registry.register()` 注入的。这就是它叫 "Universal Agent Core" 的原因：领域知识全部外置。

两个运行时状态字段（`_header_logged`、`_last_surface_generation`）不进构造参数（`init=False`）——它们是循环内部簿记，不是配置。

### 2. `run()` 的顺序哲学：先记录，再行动

注意每个动作都是**先 append 事实，再投影视图**：

- 用户输入先写日志，投影时模型才看得到；
- 模型输出先写日志，下一步投影时模型才"记得"自己说过什么；
- 工具调用先记 `tool/call`（执行前的事实），执行完记 `tool/result`（执行后的事实）。

这保证了任何时刻中断进程，日志都处于一致状态——这就是"模型可见即已记录"的运行时含义，也是 resume 能力的基础。

**循环的本质**（docstring 里点题的话）：循环的价值不是"重复请求"，而是每次继续时模型看到的信息变了——工具结果成为新的消息进入视图，下一轮 LLM 调用是基于结果的继续推理。

### 3. `_record_request_header()` —— 本文件的技术含金量所在

每次 LLM 调用前执行，实现 Harness `buildRequest()` 的 header 部分。判定逻辑（优先级从上到下）：

```python
if not self._header_logged:
    reason = "initial"（或 resume）          # ① 首次记录
elif baseline is None or not header_equals(baseline, header):
    reason = "change"                        # ② config/tools 变了 → 字节必变
elif surface_changed or context_changed:
    reason = "series"                        # ③ header 没变，但视图历史被压缩改写
                                             #    或 system prompt 变了
```

三类 series 重置的直觉解释——**series 是"字节前缀可复用的域"**，重置条件就是"前缀必然失效"的条件：

1. header 变了（配置或工具 schema 变了）→ 请求字节变了；
2. system prompt 变了 → 消息头部变了；
3. surface 变了（压缩遮蔽过历史）→ 历史被改写。

其余情况（同一 Turn 内多 step）前缀天然稳定，不写任何事件——**header 不变时不写日志**，这是 Harness request-freeze 测试守住的行为：避免日志噪音，也避免"看起来每次都在变"的假象。

配套动作：context 变了才追加 `request/context` 事件；每次都同步 `_last_surface_generation`。

### 4. `_system_prompt_hash()` —— 判断依据必须是"真发出去的那份"

```python
return hashlib.sha256(self.context_builder.system_prompt.encode(...)).hexdigest()[:12]
```

注释里的教训值得记住：**不能 hash `Agent.system_prompt`**——它只是构造 builder 的初值，两者可能被分别修改。前缀是否稳定的判断依据是"真正发给模型的那份"。这是典型的"单一事实源"问题。

### 5. `max_steps` —— 防死循环的安全阀

模型可能永远在调工具（比如工具总返回错误，模型不停重试）。超过上限就返回固定文案停止。Harness 里对应的机制更复杂（预算/中断/降级），我们先用最粗暴但有效的版本。

## 走一遍完整例子

`run("北京天气怎么样？")` 的日志事件序列：

```
[seq 0] user/message:  北京天气怎么样？
[seq 1] request/header: reason=initial starts_series=True     ← 第一次请求
[seq 2] assistant/message: (含 tool_calls=[get_weather 北京])
[seq 3] tool/call: get_weather({"city":"北京"})                ← 执行前事实
[seq 4] tool/result: 北京今天晴，24 摄氏度                      ← 结算事实（进视图）
[seq 5] assistant/message: 已完成，结果是：北京今天晴，24 摄氏度  ← 无 tool_calls → 返回
```

而 `derive_messages()` 投影出的视图里，seq 1（header）和 seq 3（tool/call）**不出现**——对照 `main.py` 演示 ②。

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `Agent.run()` | `agent-loop/src/agent.ts` 的 `kick() → turn() → step()`（我们压平成一层） |
| `_record_request_header()` | `ReactLoopAgent.buildRequest()` 的 header 部分 |
| reason 四分类 initial/resume/change/series | 与 Harness 完全一致 |
| `max_steps` | Harness 的预算/中断机制的简化版 |

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | 通过 `LLM` Protocol 调模型（seam 消费者） |
| [02-tools.md](02-tools.md) | 持有 `ToolRegistry`，每 Turn 建 `ToolExecutor`；`registry.specs()` 参与 header 计算 |
| [03-session.md](03-session.md) | **唯一写入者**：所有 append_* 调用都在这里；读 `surface_generation` 判断 series |
| [04-request.md](04-request.md) | `canonical_header`/`header_equals`/`RequestContext` 的消费方，series 判定逻辑的实现处 |
| [05-context.md](05-context.md) | 每 step 用 builder 组装视图；`_system_prompt_hash` 读 builder 的 system_prompt |
| `main.py` | 整个演示脚本就是围绕这个 Agent 转的：事实链、前缀实测、series 边界、压缩遮蔽 |
| `tests/test_agent.py` | 循环行为与 header 记录规则的可执行规格 |
