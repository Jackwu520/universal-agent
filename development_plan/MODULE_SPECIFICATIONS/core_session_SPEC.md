# SPEC：core/session — 事实层（事件流、投影、修复、持久化）

> 源码快照 2026-12-11 · 9 个模块文件 · 依赖：kernel/llm/session；**不得依赖 runtime / tools / policy**。
> 原则 8：SessionLog 是 Agent 自身事实层，不迁移到 Control Plane。

---

## 1. 模块目标
维护 append-only 的会话事件流作为唯一事实来源；模型看到的永远是 `surface` 投影，不是被改过的历史。

## 2. 职责范围
- 事件类型闭集与载荷模型（`events.py`）
- 唯一写入口 `SessionLog.append()`（`log.py`）
- 事件流 → 消息序列（`surface.py`）、→ 只读视图（`projection.py`）
- 持久化（`store.py`：JsonlStore + BlobStore）
- 半开 turn 修复（`repair.py`）
- 目标服务（`goal.py`）与斜杠命令（`commands.py`，不经过模型）

## 3. 非职责范围
- 不调模型、不跑工具、不判权限
- 不做"让模型少看东西"的就地删除——只追加遮蔽事件
- 不依赖 Agent Runtime（事实层独立于控制层）

## 4. 当前实现（源码核实）
文件：`events.py`（`SessionEventType` 闭集、`SurfaceReplace`、`SessionEvent.message()`、各 `*Data`）、`log.py`（`SessionLog`：create/load/append/flush + 20+ 便捷方法）、`surface.py`（fold_surface/nodes/detailed）、`projection.py`（`ProjectionRegistry` + 10 投影 + `default_registry`）、`store.py`（`SessionStore` Protocol / `JsonlStore` / `BlobStore`）、`repair.py`（`plan_repair` / `repair`）、`goal.py`（`SessionGoalService` / `fold_goal`）、`commands.py`（parse/run/describe）。

测试：`test_session.py`、`test_recovery.py`(7)、`test_compaction.py`(11)、`test_runtime_extras.py`、`test_commands.py`、`test_export.py`、`test_llm_meter.py:192`、`test_agent_loop.py`。

## 5. 目标能力
保持事实层不变量；扩展 `external/event`（G1/P5）、`agent/paused` checkpoint（G2/P5）两类事件。跨 World 状态增加只读投影（P4，不建第二份可变状态）。

## 6. 现有类清单
`SessionEventType`·`SurfaceAppend`·`SurfaceReplace`·`SessionEvent`·`SessionCreatedData`·`TurnStartData`·`TurnEndReason`(7元闭集)·`TurnEndData`·`StepStartData`·`StepEndData`·`ToolCallData`·`ToolStartData`·`ToolResultData`·`ApprovalAskedData`·`ApprovalDecidedData`·`LlmRetryData`·`TodoUpdateData`·`GoalChangeData`·`CompactionData`·`ContextTrimmedData`·`SessionLog`·`SurfaceFold`·`ProjectionRegistry`·`SessionMeta`·`SessionStore`·`JsonlStore`·`BlobStore`·`RepairAction`·`SessionGoalService`·`Command`·`CommandResult`。

## 7. 候选新增类
- `ExternalEventData` — **候选（P5）**：world / type / payload / consumed 状态，作为 `external/event` 载荷
- `PauseCheckpointData` — **候选（P5）**：step / 边界 seq / 在途工具三分类（未启动 / 无结果 / 有结果）
均为**候选设计**，未实现。

## 8. 需要调整职责的类
- `SessionEventType` — **MODIFY（候选）**：加 `EXTERNAL_EVENT` / `AGENT_PAUSED`（须评审，同步 repair/surface）
- `TurnEndReason` — **KEEP**（7 元闭集，恢复逻辑靠它穷举；pause 不用污染它，单独事件）
- `SessionLog` — **MODIFY（候选）**：加 `external_event()` / `agent_paused()` 构造方法
- `JsonlStore` / `BlobStore` / `ProjectionRegistry` — **KEEP**

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 业务规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `SessionLog.append` | `(event_type, data=None, *, surface=None, source_event_seqs=None) -> SessionEvent` | **唯一写入口**；seq 连续；未知事件 fail-closed | Agent/各便捷方法 → SessionStore.append | seq 断裂/未知类型 → AgentError | test_session | KEEP |
| `SessionLog.flush` | `async (*, durable=False) -> None` | 刷到 store；durable=True 要求 fsync | turn 边界/工具执行前/压缩后 → JsonlStore.flush | — | test_session | KEEP |
| `SessionLog.load` | `async (store, clock, session_id) -> SessionLog` | 从 JSONL 重载；供崩溃恢复 | Runtime.open_session / api._resident | 文件损坏 → SessionError | test_session:60 | KEEP |
| `fold_surface_nodes` | `(events) -> list[tuple[int, Message]]` | 应用遮蔽；system 单例固定队首不看 shadowed；代替者输出在起点 seq | Agent._messages / Compactor / repair | 区间校验失败 → 拒绝 | test_compaction | KEEP |
| `SessionEvent.message` | `() -> Message` | 只对 5 类消息事件有效；控制面事件调用是代码错误 | surface/projection | 控制事件 → 错误 | test_session | KEEP |
| `ProjectionRegistry.default_registry` | `() -> ProjectionRegistry` | 注册 10 key（title/status/message_count/last_turn/tool_call_count/usage/model/preview/todos/goal） | api 会话列表/UI | — | test_api_ui | KEEP |
| `plan_repair` | `(events) -> list[RepairAction]` | 识别半开 turn / 在途工具三分类 | repair() → — | — | test_recovery | KEEP |
| `repair` | `async (log) -> list[SessionEvent]` | 就地修复并落盘；幂等（修好的再跑不产生事件） | SessionLog.load 后 / 启动 | — | test_recovery:62/95/116 | KEEP |
| `SessionGoalService.apply` | `(action, *, objective=None, max_rounds=None, ..., revision=None, turn=None, step=None) -> Goal|None` | 校验→落事件→返回；校验失败抛 GoalError，日志一字不写 | builtin/goal 工具 → log.goal_change | GoalError/GoalStaleError | test_goal | KEEP |
| `event_to_json` / `event_from_json` | `(event)/ (line)` | JSONL 序列化，时间带时区校验 | JsonlStore | 无 tz → 校验失败 | test_session | KEEP |
| `SessionLog.external_event` | **候选** `(*, world, type, payload, consumed=False) -> SessionEvent` | 外部事件落盘（G1） | Agent.inject 之前 | — | 新增 A1-1/A1-2 | ADD（候选） |
| `SessionLog.agent_paused` | **候选** `(*, checkpoint: dict) -> SessionEvent` | 暂停点与 checkpoint 落盘（G2） | Agent.pause | — | 新增 A2-1/A2-2 | ADD（候选） |

## 10. 数据结构与 Schema
- `SessionEvent` = seq + `SessionEventType` + data + `SurfaceOp`（append/replace）+ source_event_seqs
- `TurnEndReason` 7 元闭集：COMPLETED / MAX_TOKENS / BLOCKED / ABORTED / ERROR / INTERRUPTED / （第7值以源码为准）
- `SurfaceReplace(start_seq, end_seq, source_event_seqs)` — 压缩/裁剪遮蔽区间
- `JsonlStore`：一个 session 一个目录（events.jsonl + meta.json + blobs/）；删除移进 `_trash/`

## 11. 对外接口
`SessionLog`（create/load/append/flush + 便捷方法）；`fold_surface` 家族；`ProjectionRegistry`；`SessionStore` Protocol；`plan_repair`/`repair`；`commands.parse/run/describe`。

## 12. 依赖关系
依赖 kernel（Clock/ids/errors/goal/todo）、llm.types（Message）；被 agent/runtime（agent/compact/context）、app/product（api/export）、app/worlds 间接使用。禁止 import runtime/tools/policy。

## 13. 调用链
见 `DATA_FLOW.md` §2：写入 `Agent → SessionLog.append → JsonlStore`；读取 `events.jsonl → fold_surface → ContextBuilder → 模型`；修复 `load → plan_repair → repair`。

## 14. 异常处理
- seq 不连续 / 未知事件 → fail-closed（中间损坏拒绝，撕裂尾部截断）
- `int_field` 排除 bool（bool 是 int 子类，防 True 被当 turn=1）
- 写日志失败 → `Agent._run_turn` 把输入 `return_items` 放回队列
- repair 幂等；压缩失败放弃（不遮蔽无摘要的原文）

## 15. 安全要求
- 事实不可篡改：只有 append；遮蔽用追加事件，不删原文
- 会话删除进 `_trash/`，不 `rmtree`（D-027）
- 密钥不进日志；`settings_view` 掩码在上游
- 专有目录 `.ua/` 只允许专有工具写（不变量 5）

## 16. 单元测试
现有充分：test_session / test_recovery / test_compaction / test_commands / test_export。

## 17. 集成测试
`test_agent_loop.py`（system 入院、多轮重启、事件顺序）、`test_product.py`（审批事件顺序）、`test_mock_world.py:240`（跨工具闭环）、`test_layering.py`（不 import runtime）。

## 18. 回归测试
- `test_compaction.py::assert_no_silent_loss`：视野消失的每个 seq 都有 surface.replace 覆盖
- `test_session.py:94/111/134/178`：seq 连续、撕裂尾部、中间损坏
- 重放一致性：同一日志折出同一请求

## 19. 验收标准
- "模型可见 ⟺ 已记录"在对话内完整；唯一破口 `inject` 在 P5 补齐后消失（A1）
- 新增事件类型后 repair/projection/surface 均有对应分支，测试不回退
- SessionLog 仍在本地 JSONL，未迁往中台（原则 8）

## 20. 尚未确认的问题
- `TurnEndReason` 第 7 个成员的准确名称以 `events.py:174` 源码为准（本规格未逐字列全，避免编造）
- `external/event` 的唤醒路由（按 session_id，不按 world 名）在 P5 与 api.py 一起设计
- BlobStore 在真实大输出场景的使用率 UNKNOWN（代码存在，真机/长任务未验证）
