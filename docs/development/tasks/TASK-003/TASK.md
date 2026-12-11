# TASK-003 — 新增 `ErrorCode.TURN_STOPPED`，把"策略叫停"与"预算/兜底"分开

> 状态：SUBMITTED（2026-12-11）· 分支 `task/task-003-turn-stopped` · 工作树 `E:/ua-wt/task-003`
> 授权依据：`docs/development/decisions/DEC-001-turn-stopped-error-code.md`（APPROVED，`DECISION_LOG` U-02）

## 1. 目标

新增错误码 `ErrorCode.TURN_STOPPED`，让 `agent/turn-stopping` 判定 `STOP` 时不再复用 `UNKNOWN`，
从而把"策略主动叫停"与"hook 写崩了""步数预算用尽"区分开。

## 2. 背景

`loop.py` 的 `_step_blocked()` 注释明确写着：把有语义的拒绝统一成 `UNKNOWN` 会让人分不清
"钩子说不行"和"钩子写崩了"。而 TASK-001 的 STOP 分支正好违反这条原则。用户已批准新增错误码
（`DEC-001`，`DECISION_LOG` U-02）。

## 3. 现状

- `loop.py:748`：无工具调用分支的 STOP → `{"code": str(ErrorCode.UNKNOWN), "message": stop.reason}`
- `loop.py:780`：有工具调用分支的 STOP → 同上
- `loop.py:791`：`max_steps` 耗尽 → `UNKNOWN`（**本次不动**）

## 4. 实现范围

1. `errors.py`：在 `ErrorCode` 中新增 `TURN_STOPPED = "TURN_STOPPED"`，放在新分节
   `# —— Agent Loop ——` 下。
2. `loop.py`：两处 STOP 的 `code` 改为 `str(ErrorCode.TURN_STOPPED)`。
3. `tests/unit/test_turn_stopping.py`：两个 STOP 用例补 `code == "TURN_STOPPED"` 断言；
   另加一条守护：`max_steps` 耗尽仍是 `UNKNOWN`。

## 5. 非目标

- 不改 `TurnEndReason` 七元闭集
- 不改 `max_steps` 耗尽分支
- 不改 `BLOCKED` 语义
- 不新增任何其他错误码
- 不改 `_step_blocked()`

## 6. 涉及文件（write-set）

- `src/universal_agent/agent/kernel/exceptions/errors.py`
- `src/universal_agent/agent/runtime/agent_loop/loop.py`
- `tests/unit/test_turn_stopping.py`
- `docs/development/tasks/TASK-003/{TASK,DESIGN,IMPLEMENTATION,TEST_REPORT,WALKTHROUGH,HANDOFF}.md`

**禁区**：其它 `src/**`、其它 `tests/**`、`pyproject.toml`、`.env`、`AGENTS.md`、
`docs/development/decisions/**`（只读，由主 Agent 维护）。

## 7. 模块职责

- `agent/kernel/exceptions/errors.py`：错误码闭集的唯一登记处；只登记真实产生的码。
- `agent/runtime/agent_loop/loop.py`：turn 主循环，`turn-stopping` 决策在此消费并翻译成
  `TurnResult.reason/error`。
- `tests/unit/test_turn_stopping.py`：`agent/turn-stopping` 的契约测试。

## 8. 类与函数

- `ErrorCode(StrEnum)`：新增成员 `TURN_STOPPED`；成员值必须与成员名完全相同（现有风格）。
- `Agent._drive()`（`loop.py`）：仅两处 `error={"code": ...}` 字面量变化，分支结构不动。

## 9. 接口与数据结构

- `ErrorCode.TURN_STOPPED`：`str()` 结果为 `"TURN_STOPPED"`。
- `TurnResult.error`：`dict[str, Any]`，STOP 时 `{"code": "TURN_STOPPED", "message": stop.reason}`。
- `TurnEndReason` 闭集、`BLOCKED` 语义、`interrupted` 等字段均不变。

## 10. 调用流程

`Agent.run_turn()` → `_drive()` → `_turn_stop_gate()`（`waterfall`，零监听者返回 `CONTINUE`）
→ `STOP` 时（无调用：模型产出后即收工；有调用：先 `_run_tools` 再收工）→ 返回
`TurnResult(reason=BLOCKED, error={"code": "TURN_STOPPED", ...})`。

## 11. 依赖关系

无新增依赖。`ErrorCode` 在 `loop.py` 中已 import，无需改 import。

## 12. 异常处理

无变化。STOP 仍是"正常判定"，不是异常路径；handler 崩溃仍 fail-open 到旧行为。

## 13. 安全约束

不涉及设备、网络、真实 LLM；测试全程 `FakeLlm` + `echo` 本地工具。

## 14. 测试要求

- 既有 5 项用例全绿，断言只增不减
- 新增守护断言：`max_steps` 耗尽的 `code` 仍是 `UNKNOWN`
- 交付物六份，`TEST_REPORT.md` 四态分列

## 15. 验收标准

1. `ErrorCode.TURN_STOPPED` 存在且被两处 STOP 使用
2. 两个 STOP 用例断言 `code == "TURN_STOPPED"`
3. `max_steps` 耗尽仍为 `UNKNOWN`，有断言守着
4. `tests/unit/test_turn_stopping.py` + `tests/integration/test_agent_loop.py` 全绿
5. `ruff check src tests`、`mypy` 通过
6. 六份交付物齐备

## 16. 交付要求

`git diff --stat main...HEAD`、验收标准 ↔ 测试函数/断言行号映射、三条命令原始输出、
六份交付物路径与四态清单、结论（SUBMITTED / BLOCKED）。不得粉饰、不得放宽断言。
