# SPEC：core/kernel — 无业务语义的基础设施

> 源码快照 2026-12-11 · 8 个模块文件 · 本规格覆盖 20 项必需内容。
> 依赖方向：**只能依赖自身**（`test_layering.py::ALLOWED["kernel"] = {kernel}`）。

---

## 1. 模块目标
提供不带业务语义、不认识智能体与世界的基础设施：取消、时钟、容器、事件总线、错误族、ID、目标与待办的数据契约。

## 2. 职责范围
- 取消信号的统一语义（含父子级联）
- 可注入时钟（测试确定性）
- 显式服务容器与生命周期
- 三档事件派发（广播 / 串行 / 拦截链）
- 统一错误码闭集与错误包装
- 目标（Goal）与待办（Todo）的**数据契约与纯函数状态转移**（不落盘）

## 3. 非职责范围
- 不 import 任何项目内其他包（原则 1）
- 不写事件日志、不碰 Session（事实层在 core/session）
- 不判定权限、不调模型、不执行副作用

## 4. 当前实现（源码核实）

**文件清单**：
| 文件 | 职责 |
|---|---|
| `cancel.py` | `CancelCause` / `Cancelled(BaseException)` / `CancelToken`（一次性幂等、父子级联、可取消 sleep） |
| `clock.py` | `Clock(Protocol)` / `SystemClock` / `FrozenClock`（测试用）/ `sleep(clock, seconds)` |
| `container.py` | `ServiceContainer`（注册实例/惰性单例、parent、child、aclose 逆序释放）、`ServiceResolutionError`、`ServiceCycleError` |
| `events.py` | `TypedEventBus`（`on`/`on_any`/`emit`/`serial`/`waterfall`）、`DispatchFailure` |
| `errors.py` | `ErrorCode(StrEnum)` 闭集、`AgentError`、`ConfigError`/`LlmError`/`SessionError`、`as_agent_error` |
| `goal.py` | `Goal` / `GoalPhase` / `GoalAction` / `GoalService(Protocol)`、纯函数 `transition` |
| `ids.py` | `new_session_id()` → `s_20261203T044512_a1b2c3` |
| `todo.py` | `TodoStatus` / `TodoItem` / `summarize()` |

**测试**：`tests/test_kernel_cancel.py`（6 项：父子级联、幂等、可中断 sleep）、`test_kernel_container.py`、`test_kernel_events.py`、`test_kernel_types.py`、`test_goal.py`、`test_todo.py`。

## 5. 目标能力
保持现状；`TypedEventBus.waterfall` 已有三档语义，生产 handler 接线属于 agent/tools、agent/runtime 的职责（本模块不改）。

## 6. 现有类清单
`CancelCause`·`Cancelled`·`CancelToken`·`Clock`·`SystemClock`·`FrozenClock`·`_Entry`·`ServiceResolutionError`·`ServiceCycleError`·`ServiceContainer`·`DispatchFailure`·`TypedEventBus`·`ErrorCode`·`AgentError`·`ConfigError`·`LlmError`·`SessionError`·`GoalPhase`·`GoalAction`·`Goal`·`GoalError`·`GoalStaleError`·`GoalService`·`TodoStatus`·`TodoItem`。（均 KEEP）

## 7. 候选新增类
无。原则 9（不为类数量增加复杂度）；本模块已完整。

## 8. 需要调整职责的类
- `TypedEventBus` — **KEEP**（三档语义已正确；"生产 handler 为零"不是它的缺陷，是接线问题，见 G6）
- `CancelToken` — **KEEP**；pause 语义（G2）需要新事件 checkpoint，不需要改取消令牌
- `ErrorCode` — **MODIFY（候选）**：若新增 `external/event` / `agent/paused`，错误码闭集可能需要新值；须评审

## 9. 函数级规格（核心）

| 文件 | 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|---|
| cancel.py | `CancelToken.cancel` | `(cause=CancelCause.USER, *, reason=None) -> None` | 幂等：保留第一个 cause；级联子令牌 | 宿主/api → 子 token.cancel | 无异常；状态 `cancelled=True` | test_kernel_cancel | KEEP |
| cancel.py | `CancelToken.raise_if_cancelled` | `() -> None` | 已取消则抛 `Cancelled` | Agent loop / tool guard → — | 抛 `Cancelled(BaseException)` | test_kernel_cancel | KEEP |
| cancel.py | `CancelToken.sleep` | `async (seconds) -> None` | 可中断 sleep；取消抛 `Cancelled` 而非 TimeoutError | agent/worker → 时钟 | Cancelled | test_kernel_cancel | KEEP |
| events.py | `TypedEventBus.emit` | `async (event, payload=None) -> None` | 隔离监听者异常（副本型广播），记录 DispatchFailure | Agent/各层 → 监听者 | 异常被隔离 | test_kernel_events | KEEP |
| events.py | `TypedEventBus.waterfall` | `async (event, payload=None, *, initial=None) -> Any` | 决策链：handler 返回非 None 即替换值 | executor/agent → handler | handler 异常按调用点策略 | test_kernel_events + test_stages | KEEP |
| events.py | `TypedEventBus.serial` | `async (...) -> None` | 不隔离异常的串行钩子；**当前零生产调用** | （潜在 stage） | 传播异常 | test_kernel_events | KEEP |
| clock.py | `sleep` | `async (clock, seconds) -> None` | 按注入时钟睡眠；FrozenClock 下不真等 | 测试/循环 → clock.monotonic | — | test_kernel_* | KEEP |
| container.py | `ServiceContainer.aclose` | `async () -> None` | 逆序释放本容器注册/创建的实例；父容器实例不归子容器管 | Runtime.close → aclose | — | test_kernel_container | KEEP |
| goal.py | `transition` | `(current, action, *, new_id, now, objective=None, max_rounds=None, blocker=None, revision=None) -> Goal|None` | 纯函数；revision 不匹配抛 GoalStaleError | SessionGoalService.apply → — | GoalError/GoalStaleError | test_goal | KEEP |
| ids.py | `new_session_id` | `(now=None) -> SessionId` | 可读可排序 ID；时间由注入 Clock 给出（可测） | Runtime.new_session → — | — | test_kernel_types | KEEP |

## 10. 数据结构与 Schema
- `Goal`：objective / phase / rounds / blocker / revision / updated_at（`StrictModel` 风格，可 JSONL）
- `TodoItem`：content / status；`summarize` 返回三状态计数（空列表也返回三个 0）
- `SessionEventType` 闭集定义在 core/session，不在本模块
- `ErrorCode(StrEnum)` 闭集：命名 `领域_具体原因`，全大写

## 11. 对外接口
`CancelToken` / `Clock` / `TypedEventBus` / `ErrorCode` / `AgentError` / `Goal` / `GoalService` / `TodoItem` 供 core 其他包与 agent 层使用。

## 12. 依赖关系
依赖：仅 kernel（第三方：pydantic、logging）。被依赖：core/llm、core/session、core/execution、agent/*、app/* 几乎全部。

## 13. 调用链
见 `DEPENDENCY_GRAPH.md` §2：`Cancelled` 贯穿 Agent Loop 与 ToolExecutor；`TypedEventBus.emit` 推 UI，`waterfall` 做拦截链。

## 14. 异常处理
- `Cancelled` 是 `BaseException`，不被 `except Exception` 吞掉（D-015）
- `emit` 隔离监听者异常；`serial`/`waterfall` 不隔离
- `AgentError.to_json()` 可序列化，供 `turn/end{error}` 落盘

## 15. 安全要求
- 容器 `aclose` 逆序释放，防资源泄漏
- 错误 `details` 不得含密钥（`Runtime.settings_view` 掩码是上游保证）
- 无外部副作用出口

## 16. 单元测试
现有：test_kernel_cancel / container / events / types、test_goal、test_todo。缺失：无（本模块稳定性高）。

## 17. 集成测试
`test_stages.py` 验证 `waterfall` 在 executor/agent 的接线（handler 注册点为测试代码）；`test_inbound.py:160` 验证一次性取消令牌不污染下一轮。

## 18. 回归测试
- `test_no_reverse_imports`（本模块不得 import 上层）
- `test_kernel_cancel`：取消语义回归（父取消子、幂等、可中断 sleep）
- `test_kernel_events`：三档派发语义回归

## 19. 验收标准
- 本模块内无任何 `from universal_agent.(agent|app)`（机器守门）
- `Cancelled` 永远不被 `except Exception` 捕获
- `emit` 的单监听者异常不影响其他监听者
- 既有测试全绿，断言不放宽

## 20. 尚未确认的问题
- `ServiceContainer` 在实际装配中是否被 `Runtime.create` 使用？AST 显示 `Runtime` 持有具体对象而非容器——**UNKNOWN**：容器目前可能仅作为可复用零件，未接入主装配路径。
- `ErrorCode` 是否需要为 G1/G2 的新事件扩成员，待架构批准（A8/A9）。
