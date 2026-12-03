# 02 · tools.py —— 工具运行时：注册表 + 统一执行入口

> 文件：`agent/tools.py`（约 85 行，只依赖 `llm.py` 的 `ToolCall`）

## 一句话定位

管理"Agent 能做哪些事"：注册工具、把工具描述给模型看、把模型的调用请求变成统一格式的结果——**错误也是一种结果，不炸穿循环**。

## 为什么需要这个文件？

没有它，Agent 会这样调工具：

```python
result = get_weather(**call.arguments)   # 直接调函数
```

问题有三个：

1. **没有统一入口** → 将来想加权限、审批、超时、日志，要改所有调用点；
2. **异常会炸掉整个循环** → 模型调了个不存在的工具、参数填错了，程序直接崩；
3. **描述与实现分离没有约束** → 给模型看的说明和实际执行的函数容易脱节。

`tools.py` 用三个结构解决：`ToolDefinition`（描述+实现绑在一起）、`ToolRegistry`（唯一登记处）、`ToolExecutor`（唯一执行口）。

## 核心概念逐个讲

### 1. `ToolDefinition` —— 一个工具的完整身份证

```python
@dataclass
class ToolDefinition:
    name: str                       # 唯一名
    description: str                # 给模型看的说明（决定模型会不会用、怎么用）
    parameters: dict                # 参数 schema（JSON Schema 风格）
    handler: Callable[..., str]     # 真正执行的 Python 函数
```

注意 `parameters` 是给模型看的**声明**，`handler` 是真正干活的**实现**。注册表保证两者永远绑定出现。`description` 写得好坏直接影响模型是否会正确调用——它是 prompt 的一部分。

### 2. `ToolResult` —— 错误是合法结果，不是异常

```python
@dataclass
class ToolResult:
    content: str
    is_error: bool = False
```

这是本文件最重要的设计决定。工具失败（网络断、参数错、未知工具名）时，`execute()` **不抛异常**，而是返回 `is_error=True` 的结果。结果照样写进 Session、照样进入模型视图——模型看到错误信息后，可以自己纠正重试。这是所有成熟 Agent 框架的共识：**把失败当信息，不当事故。**

### 3. `ToolRegistry` —— 登记处 + 对模型的"菜单"

- `register()`：重名直接抛错（防呆）；
- `specs()`：把工具清单转成纯描述 dict 列表——**只含 name/description/parameters，不含 Python 函数**。这就是发给 LLM 的 tools 数组，模型永远拿不到可执行代码，权限边界在这里天然形成。

### 4. `ToolExecutor` —— 未来所有横切关注点的家

```python
def execute(self, call: ToolCall) -> ToolResult:
    tool = self.registry.get(call.name)
    if tool is None:
        return ToolResult(content=f"未知工具: {call.name}", is_error=True)
    try:
        content = tool.handler(**call.arguments)
        return ToolResult(content=str(content))
    except Exception as exc:
        return ToolResult(content=f"工具执行失败: {exc}", is_error=True)
```

三条失败路径全部收敛成 `ToolResult`：未知工具、参数不匹配、运行时异常。Harness 在这条流水线上还有 pre-execute → guard → execute → result 四段（权限检查、守卫），我们第一阶段只保留"统一入口 + 统一结果"两个骨架点，但**扩展点已经留好**：将来加超时/审批/审计，只改这一个方法。

注意 `executor` 是在 `core.py` 的 `run()` 里每次 Turn 新建的（`ToolExecutor(self.registry)`）——它是无状态的一次性流水线，而 `registry` 是 Agent 的长期资产。

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `ToolDefinition` / `ToolResult` | `packages/core/tools/src/contracts.ts` |
| `ToolRegistry` | `registry.ts` |
| `ToolExecutor` | `pipeline.ts` + `batch.ts` 的极简版 |

刻意简化：Harness 的 pipeline 有 guard（权限/审批）、有批量执行（batch）、结果分块（result blocks）；我们只有一个同步 `execute()`。

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | `execute()` 的输入 `ToolCall` 来自模型输出，经 `llm.py` 定义 |
| [03-session.md](03-session.md) | `core.py` 执行前后分别 `append_tool_call` / `append_tool_result` 写日志 |
| [06-core.md](06-core.md) | Agent 持有 `ToolRegistry`；每 Turn 构造 `ToolExecutor`；`registry.specs()` 进 request/header（工具 schema 变了 = 请求字节变了） |
| `main.py` | `build_agent()` 演示了标准的注册姿势；`④` 部分运行中新增工具触发 series 重置 |
