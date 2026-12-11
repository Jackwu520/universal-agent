# SPEC：core/policy — 权限判定（独立于模型决策）

> 源码快照 2026-12-11 · 1 个核心文件（permission.py）· 依赖：kernel/llm/policy；不得依赖 tools。
> 原则 6：权限检查独立于模型执行决策。判定出口唯一，未来 CP 只换 Policy 来源。

---

## 1. 模块目标
把"要不要问人"变成 Runtime 可调用的能力：allow / deny / ask 三态闭集，无 approver 时 fail-closed。

## 2. 职责范围
- 危险等级 `DangerLevel`（按能否改变外部世界分级，不按工具类别）
- 权限模式 `PermissionMode`（ask/allow/readonly/deny）
- 规则 `Rule`（tool 与 value_pattern 都是 glob，最后匹配者胜出）
- `Policy.check()` 唯一判定入口
- `Approver` Protocol（CLI 终端 / Web 弹窗 / 测试脚本）

## 3. 非职责范围
- **不执行审批交互**（由 `ToolExecutor._ask` 与宿主 Approver 完成）
- 不知道具体工具的 handler 实现
- 不做模型决策；判定时不看模型输出

## 4. 当前实现（源码核实）
`permission.py`：`DangerLevel`(StrEnum) / `PermissionMode` / `DecisionKind` / `Decision` / `Rule.matches` / `ApprovalRequest` / `ApprovalOutcome` / `Approver(Protocol)` / `Policy.check(name, arguments, danger) -> Decision` / `Policy._by_mode`。

测试：`tests/test_policy.py`（8 项）、`test_tools.py:125/134/143`、`test_agent_loop.py:274/289`、`test_product.py:54`(HTTP 审批)、`test_approval_memory.py`(6)、`test_mobile_sensitive.py`(16)。

## 5. 目标能力
保持判定逻辑不变；未来只加 `PolicyProvider` 作为**来源**（候选接口，不实现）。人工接管（pause→人改→resume）在 P5。

## 6. 现有类清单
`DangerLevel`·`PermissionMode`·`DecisionKind`·`Decision`·`Rule`·`ApprovalRequest`·`ApprovalOutcome`·`Approver`·`Policy`。（均 KEEP）

## 7. 候选新增类
- `PolicyProvider(Protocol)` — **候选（P5/未来 CP）**：`load() -> tuple[PermissionMode, Sequence[Rule]]`；只提供来源，不改 `check()`。本轮不实现。

## 8. 需要调整职责的类
- `Policy` — **KEEP**：判定是唯一且已 VERIFIED 的出口，不动
- `Approver` — **KEEP**；`Rule` — **KEEP**
- 无类需 MODIFY（若加 `PolicyProvider` 是 ADD，且仅接口）

## 9. 函数级规格

| 函数 | 签名 | 职责 / 业务规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `Policy.check` | `(tool: str, arguments: dict, danger: DangerLevel) -> Decision` | 先按 mode 决策，再按规则覆盖（最后匹配者胜）；ask 无 approver 时由上层 fail-closed | `ToolExecutor.run`、`ToolExecutor._parallelizable` | 无异常，纯函数 | test_policy(8) | KEEP |
| `Policy._by_mode` | `(danger) -> Decision` | ask/allow/readonly/deny 四档的基础决策 | `Policy.check` | — | test_policy | KEEP |
| `Rule.matches` | `(tool: str, arguments: dict) -> bool` | tool glob + value_pattern glob 同时匹配 | `Policy.check` | — | test_policy | KEEP |
| `Approver.approve` | `async (request: ApprovalRequest) -> ApprovalOutcome` | 人工确认通道；各宿主实现不同 | `ToolExecutor._ask` → CLI/Web/测试实现 | 超时/异常 → 上层 deny | test_product/test_approval_memory | KEEP |

## 10. 数据结构与 Schema
- `Decision(kind ∈ allow/deny/ask)`（StrictModel）
- `ApprovalRequest`（tool / danger / reason / arguments）；`ApprovalOutcome`（approved / note）
- `DangerLevel` 三级：READ / WRITE / EXEC（按能否改变外部世界）

## 11. 对外接口
`Policy.check` 给 `ToolExecutor`；`Approver` 给宿主实现（CLI `ConsoleApprover`、HTTP `ApprovalBroker`）；`DangerLevel` 给 `ToolDefinition.danger`。

## 12. 依赖关系
依赖 kernel（StrictModel 契约）、llm（类型）；被 `agent/tools/executor.py`、`agent/runtime`、`app/product` 使用。禁止 import tools。

## 13. 调用链
```
Agent._run_tools → ToolExecutor.run
   → waterfall("tools/pre-execute")  [可改参]
   → Policy.check(定义名, 实际参数, danger)  ← 判的是改写后的值
   → Decision.ask → ToolExecutor._ask → Approver.approve（HTTP ApprovalBroker / CLI ConsoleApprover）
   → Decision.allow/deny → _execute 或拒绝
```
`ToolExecutor._parallelizable` 也调 `Policy.check` 决定是否批量并发。

## 14. 异常处理
- 无 approver 的 ASK → deny（fail-closed，D-033/原则 6）
- approver 超时 / 异常 → deny
- 审批事件顺序 `approval_asked` → `approval_decided` 落盘（`test_product.py:73-78`）
- 授权记忆按 turn 清空（`Agent._run_turn:347 → begin_turn`）

## 15. 安全要求
- 判定唯一出口；工具实现中不允许 `if dangerous: ask_user()`（职责不分散）
- 危险等级按"能否改变外部世界"分级；`home_lock_unlock` always_confirm；mobile sensitive 模块独立拦截
- 无 approver 一律拒绝；readonly 模式只读
- 判定用的参数必须是 pre-execute 改写后的实际值（沙箱改参不得绕过策略）

## 16. 单元测试
现有：test_policy(8)。覆盖充分。

## 17. 集成测试
- `test_tools.py`：路径监狱、审批、危险等级
- `test_product.py:54`：HTTP TestClient 端到端审批
- `test_approval_memory.py`：一个 turn 内同名工具只问一次
- `test_mobile_sensitive.py:16`：敏感操作拒绝（动作未发出）

## 18. 回归测试
- fail-closed：移除 approver 后 ask 一律拒绝
- 授权记忆跨 turn 不复用（A8-5）
- 审批事件顺序不可乱

## 19. 验收标准
- `Policy.check` 仍是唯一判定出口（grep 无第二处判定逻辑）
- 判定逻辑未被模型输出影响（原则 6）
- 即使加 `PolicyProvider`，`check()` 签名与行为不变
- 所有既有安全测试全绿

## 20. 尚未确认的问题
- 人工接管完整流程（pause→人改→resume）当前不存在（G/P1-5 边界），待 P5 设计确认
- `DangerLevel` 三级在真实设备行为下是否足够（真机 UNKNOWN）
