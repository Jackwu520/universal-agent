# 07 · `__init__.py` —— 包入口：门面模式与公开 API 的边界

> 文件：`agent/__init__.py`（约 48 行，纯导出，无逻辑）

## 一句话定位

包的门面：把散落在各模块的类和函数**统一导出**，让外界只写 `from agent import Agent, Session, ...`，不需要知道（也不该依赖）内部文件结构。

## 为什么需要这个文件？

没有它，使用者要这样写：

```python
from agent.session import Session, SessionEvent
from agent.request import canonical_header, header_equals
from agent.core import Agent
...
```

问题：

1. **内部结构泄漏**——调用方硬编码了每个文件路径，重构内部布局会破坏所有调用方；
2. **使用门槛高**——你得知道哪个东西在哪个文件里；
3. **没有边界声明**——哪些是"给大家用的"，哪些是"内部实现"，无从谈起。

`__init__.py` 用一份显式清单解决：它就是本包的**公开 API 目录**。

## 核心概念逐个讲

### 1. 导入即组装依赖

```python
from .context import Context, ContextBuilder
from .core import Agent
from .llm import LLM, LLMResponse, Message, MockLLM, ToolCall
from .request import (...)
from .session import ReplaceOp, Session, SessionEvent
from .tools import ToolDefinition, ToolExecutor, ToolRegistry, ToolResult
```

这份 import 列表本身就是依赖图的镜像：六个内部模块被一个入口收拢。使用者视角里，`agent` 是一个整体；维护者视角里，内部依然按职责分文件——**门面模式（Facade）的最小实现**。

### 2. `__all__` —— 显式的公开边界

```python
__all__ = ["Agent", "CallConfig", "Context", ...]   # 21 个名字
```

`__all__` 的三个作用：

1. **文档作用**：`from agent import *` 只导入清单内的名字；
2. **意图声明**：清单内的名字承诺相对稳定，清单外的（如各模块的下划线内部函数）随时可能变；
3. **重构安全网**：想移动某个类到另一个文件？只要 `__init__.py` 的 re-export 不变，所有调用方零感知。

注意清单里**刻意不导出**的东西：

- `Session._append`、`Agent._record_request_header` 等下划线方法（内部实现）；
- `request.py` 里的 `message_prefix_keys` 等诊断函数**反而导出了**——因为 `main.py` 和测试要用它们做前缀验证。它们是"面向诊断的公开工具"，不是内部残留。

### 3. 按角色读一遍清单

| 类别 | 导出的名字 |
|---|---|
| 循环 | `Agent` |
| 模型层 | `LLM`（Protocol）、`MockLLM`、`LLMResponse`、`Message`、`ToolCall` |
| 工具层 | `ToolRegistry`、`ToolExecutor`、`ToolDefinition`、`ToolResult` |
| 日志层 | `Session`、`SessionEvent`、`ReplaceOp` |
| 请求层 | `RequestHeader`、`RequestContext`、`CallConfig`、`canonical_header`、`header_equals`、`fold_request_header`、`series_boundaries` |
| 诊断层 | `message_prefix_keys`、`prefix_fingerprint`、`shared_prefix_len` |
| 视图层 | `Context`、`ContextBuilder` |

这张表也是学习地图：读完各模块文档后，回到这里自查——每个名字能否说清"它是什么、谁生产它、谁消费它"。

## 使用姿势（与 main.py 对照）

```python
from agent import Agent, MockLLM, ToolDefinition, ToolRegistry

registry = ToolRegistry()
registry.register(ToolDefinition(name=..., description=..., parameters=..., handler=...))
agent = Agent(llm=MockLLM(), registry=registry)
answer = agent.run("北京天气怎么样？")
print(agent.session.events)        # 审计：全量事实日志
print(agent.session.derive_messages())  # 视图：模型看到的
```

五行的"标准装配流程"：注册表 → 注册工具 → 组装 Agent → run → 检查日志。`main.py` 的 `build_agent()` 就是这个模板。

## 关联模块

| 模块 | 关系 |
|---|---|
| 全部六个内部模块 | 被 re-export；各文件详见 [01](01-llm.md)–[06](06-core.md) |
| `main.py` | 只 `from agent import ...`，从不 import 子模块——门面边界的示范用法 |
| `tests/*` | 同样通过包入口导入（保持测试与调用方视角一致） |
