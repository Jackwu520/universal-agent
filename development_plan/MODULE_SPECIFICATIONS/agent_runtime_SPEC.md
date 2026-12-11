# SPEC：agent/runtime — 控制层（loop、输入、prompt、context、压缩、漂移、任务）

> 源码快照 2026-12-11 · 9 个模块文件 · 依赖：kernel/llm/session/policy/execution/tools/runtime。
> 不得依赖 extensions / memory / product（原则 2，test_layering 强制）。

---

## 1. 模块目标
把"折上下文 → 调模型 → 跑工具 → 落事实"固定成不可绕过的循环，并提供人在环里的输入队列、prompt 组装、上下文预算、压缩与漂移提醒。

## 2. 职责范围
- `Agent`（agent.py）：turn/step 双层循环、取消、rebind、状态、子代理收尾
- `inbox.py`：next-turn / next-step 两类输入队列（steer/inject）
- `prompt.py` / `agents_md.py`：System Prompt 确定性组装 + AGENTS.md 层级加载
- `context.py`：上下文裁剪（纯函数）+ 预算
- `compact.py`：跨 turn 压缩
- `drift.py`：原地打转检测（提醒进下一步 prompt，不落盘）
- `jobs.py`：会话内后台任务
- `events.py`：运行时广播事件载荷 + StepGate

## 3. 非职责范围
- 不 import extensions / memory（它们反向依赖本层只为 `ContextSource` 协议）
- 不 import product / 世界（不知道产品在哪个壳里）
- Planner 由模型承担，本层不做意图分类

## 4. 当前实现（源码核实）
核心方法：`Agent.run_turn:312` / `_run_turn:331` / `_drive:514` / `_run_tools:700` / `_messages:832` / `_admit_system:878` / `inject:251` / `rebind:264` / `status:239` / `_enter_step:475` / `_maybe_compact:401`。

测试：`test_agent_loop.py`(16)、`test_inbound.py`(7)、`test_context_budget.py`(15)、`test_compaction.py`(11)、`test_drift.py`(10)、`test_agents_md.py`(10)、`test_stages.py`、`test_turn_budget.py`、`test_runtime_extras.py`、`test_subagent.py`。

## 5. 目标能力
保持 loop 主体不变；补 G1（外部事件落盘）、G2（pause/checkpoint）、G10（turn/LLM 超时）、G8（完成判定 stage）。**不新增 Planner 类。**

## 6. 现有类清单
`TurnResult`·`_StepBlocked`·`AgentConfig`·`AgentStatus`·`Agent`·`InboxKind`·`InboxItem`·`SteeringInbox`·`SourceBlock`·`ContextSource`·`PromptContext`·`PromptBuilder`·`AgentsMdSource`·`BuiltContext`·`ContextBuilder`·`CompactionError`·`CompactionPlan`·`CompactionResult`·`Compactor`·`Drift`·`DriftDetector`·`JobState`·`JobInfo`·`JobManager` + events.py 11 个载荷类。

## 7. 候选新增类
- `PauseController` — **候选（P5）**：管理 pause/resume 与 checkpoint 重建；放 `agent/runtime/pause.py`
- `TurnStoppingPolicy(Protocol)` — **候选（P1）**：完成判定策略，挂 `agent/turn-stopping` stage
均为候选设计，未实现。

## 8. 需要调整职责的类
- `Agent` — **MODIFY（候选）**：加 `pause`/`resume` 方法、`turn_timeout_s`/`llm_timeout_s` 配置消费、完成判定 stage 调用；loop 主体不动
- `SteeringInbox` — **MODIFY（候选）**：`InboxItem` 加结构化 payload + `external/event` 落盘（G1）
- `AgentConfig` — **MODIFY（候选）**：加超时字段
- `ContextBuilder` — **KEEP**（纯函数）；`PromptBuilder`/`Compactor`/`DriftDetector` — **KEEP**
- `JobManager` — **KEEP**（进程内 asyncio，不上消息队列，D-022）

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `Agent.run_turn` | `async () -> TurnResult|None` | claim → 一次性令牌处理 → _running=True → _run_turn → finally 复位 | api/CLI/子代理 → _run_turn | Cancelled 包 ABORTED | test_agent_loop:301 | KEEP |
| `Agent._run_turn` | `async (items) -> TurnResult` | 逐条 user_message（失败放回队列）→ 重置 drift → begin_turn → turn_start+flush → sources.observe → prepare → compact → drive → turn_end | run_turn → 上述 | 任何路径落 turn/end | test_agent_loop | KEEP |
| `Agent._drive` | `async (turn, spec, texts) -> TurnResult` | while steps<max_steps：enter_step→step_start→插话落盘→messages→build_request→stream_retry→fold→落盘→判完成/跑工具；溢出 force 压缩重发 | _run_turn → 各方法 | 完成判定靠 tool_calls（G8） | test_agent_loop:200 | MODIFY（候选 stage） |
| `Agent._enter_step` | `async (turn, step, texts) -> StepGate` | waterfall("agent/pre-step")；拒绝则 BLOCKED steps=0 LLM 不调 | _drive → bus.waterfall | _StepBlocked | test_stages | KEEP |
| `Agent._messages` | `(spec) -> list[Message]` | admit_system→fold_nodes→build→有裁剪记 context_trimmed 再折 | _drive → 上述 | — | test_compaction/test_runtime_extras | KEEP |
| `Agent._admit_system` | `(spec) -> None` | 文本变了才写 system/message（前缀缓存） | _messages → log.system_message | — | test_agent_loop:171 | KEEP |
| `Agent._run_tools` | `async (calls, turn, step) -> None` | 先落 tool_call+tool_start+flush → run_batch → 落 tool_result → drift | _drive → ToolExecutor.run_batch | — | test_tools/test_drift | KEEP |
| `Agent.inject` | `(text, *, source='user') -> InboxItem` | 入 next-step 但**不唤醒**；不落盘（G1） | api /inject → inbox.push | — | test_inbound:65/88 | MODIFY（候选落盘） |
| `Agent.rebind` | `(*, executor, bus, config, services) -> None` | 常驻 Agent 两 turn 间换每轮参数；_running 为真时拒绝 | api._resident → — | running 时拒绝 | test_inbound | KEEP |
| `ContextBuilder.build` | `(nodes) -> BuiltContext` | 纯函数：分 system→分组→收窄图片→按字符预算丢整组；报 dropped_seqs | Agent._messages | 不切工具对、不丢最后 user | test_context_budget | KEEP |
| `Compactor.plan/summarize` | `(nodes, *, force=False) / (plan, *, llm, spec...)` | turn 开头压缩；force 用于 400；失败抛 CompactionError 由调用方放弃 | Agent._maybe_compact | 失败放弃不遮蔽 | test_compaction | KEEP |
| `DriftDetector.detect/after_step` | `(step)` | 同一错误三次 / 计划六步没推进；提醒进 step_notes 不落盘 | Agent._raise_drift | — | test_drift(10) | KEEP |
| `Agent.pause/resume` | **候选** `async () / async () -> TurnResult|None` | 写 checkpoint 事件、从 checkpoint 重建 | api /pause /resume | 幂等、cancel 优先 | 新增 A2 | ADD（候选） |

## 10. 数据结构与 Schema
- `TurnResult(turn, reason, steps, text, usage, error, cancel_cause, interrupted)`（StrictModel，直接给 API/CLI）
- `AgentStatus`（running/idle/PAUSED 候选）；`StepGate(notes)`；`BuiltContext(messages, dropped_seqs/units/chars)`
- `InboxItem(text, kind, source)` → 候选加 `payload`

## 11. 对外接口
`Agent`（run_turn/send/steer/inject/cancel/rebind/status/run_until_idle/pause 候选）；`AgentConfig`；各 Source / Builder / Detector。

## 12. 依赖关系
依赖 kernel/llm/session/policy/execution/tools；被 app/product（api/cli/desktop/runtime）使用。禁止 import extensions/memory/product。

## 13. 调用链
见 `DEPENDENCY_GRAPH.md` §2.4 完整链路。常驻路径：HTTP `residents` → `_resident(rebind=True)` → `Agent.rebind` → `run_turn`。

## 14. 异常处理
- 写日志失败 → `return_items` 放回队列
- Cancelled 两条路径都落 turn/end（不变量 3）
- 一次性令牌：用过的换新，避免"取消一次会话就废"
- 压缩失败放弃；post-execute 崩溃按原样返回

## 15. 安全要求
- rebind 在 `_running` 为真时拒绝（否则同一轮看到两套策略）
- 授权记忆按 turn 清（begin_turn）
- tier：写入日志的档位从 `executor.policy.mode` 读，不从调用方传
- 漂移提醒不落盘（避免污染事实层）

## 16. 单元测试
现有充分：test_agent_loop / inbound / context_budget / compaction / drift / agents_md / stages / turn_budget / runtime_extras。

## 17. 集成测试
`test_mock_world.py:240`（三步闭环）、`test_product.py`（端到端审批）、`test_inbound.py:118`（同进程两轮共享 resident log）。

## 18. 回归测试
- system 每会话入院一次、模型看到与日志逐字相等（test_agent_loop:171）
- 取消中途落半截消息（:301）
- 溢出重发只降级一次
- 常驻 rebind 不污染在跑的 turn

## 19. 验收标准
- A2-4：pause→重启→resume 只执行剩余步骤，已完成的 tool_call 不重复（P5）
- A6-3/A6-4：卡住的假 adapter 与超总时限的 turn 被收尾，resident 释放
- loop 主体（_drive 的 while）未被替换成第二套实现

## 20. 尚未确认的问题
- 桌面端完整装配 UNKNOWN（`test_desktop.py` 多为启动器行为）
- `residents` 是进程内 OrderedDict，多进程部署会双跑同一会话（G9，P5）
- 完成判定策略与 MAX_TOKENS 粘性的交互需读 agent.py 完整分支确认
