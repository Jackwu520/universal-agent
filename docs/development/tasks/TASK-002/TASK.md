# TASK-002 — `agent/turn-stopping` 补一条"有工具调用 + STOP"的契约测试

> 状态：SUBMITTED（2026-12-11）· 分支 `task/task-002-n2-test` · 工作树 `E:/ua-wt/task-002`

## 1. 目标

为 `agent/turn-stopping` 决策链中**尚未被测试覆盖的分支**补一条契约测试：
**本步有工具调用 + 策略返回 STOP**。

## 2. 背景

TASK-001 实现了 `agent/turn-stopping`（三态 `CONTINUE/NUDGE/STOP`）。其中"有工具调用时 STOP"是
实施 Agent 自行补的行为（原任务书未定义），代码注释里的语义是：**工具必须执行完再收工**，
因为跳过会在日志里留下没有结果的 `assistant.tool_calls`，下一次请求会被网关判成协议错误。
该分支目前**零测试覆盖**。

## 3. 现状

- `src/universal_agent/agent/runtime/agent_loop/loop.py:735` — `stop = await self._turn_stop_gate(...)`
  在 `if not calls:`（同文件 `:739`）之前调用。
- `loop.py:771` — 有工具调用时先 `await self._run_tools(calls, turn, step)`，再在 `:773` 判 `STOP`
  并返回 `TurnEndReason.BLOCKED`。
- `loop.py:894` — `_run_tools` 末尾写 `step_end(finish="tool_calls")`。
- 既有测试 `tests/unit/test_turn_stopping.py` 有 4 项，全部针对 `calls == 0` 的情形。

## 4. 实现范围

只在 `tests/unit/test_turn_stopping.py` **追加**测试（不改动既有 4 项的任何断言）。

## 5. 非目标

- 不改 `src/**` 任何生产代码（包括不改错误码、不改注释）
- 不改既有 4 项测试
- 不重构 Harness
- 不新增依赖

## 6. 涉及文件（write-set）

- `tests/unit/test_turn_stopping.py`（追加）
- `docs/development/tasks/TASK-002/TASK.md`
- `docs/development/tasks/TASK-002/DESIGN.md`
- `docs/development/tasks/TASK-002/IMPLEMENTATION.md`
- `docs/development/tasks/TASK-002/TEST_REPORT.md`
- `docs/development/tasks/TASK-002/WALKTHROUGH.md`
- `docs/development/tasks/TASK-002/HANDOFF.md`

**禁区**：`src/**`、`tests/integration/**`、`tests/architecture/**`、`pyproject.toml`、`.env`、
`AGENTS.md`、`docs/` 下除 `docs/development/tasks/TASK-002/` 以外的任何文件。

## 7. 模块职责

`tests/unit/test_turn_stopping.py` 是 `agent/turn-stopping` 的契约测试集合：断言"插口没接线时行为
逐字不变"以及"接线后三态各自的收工语义"。本任务只在同一集合内补第 5 项。

## 8. 类与函数

复用既有 `Harness`（文件顶部）。新增一个测试函数
`test_stop_with_tool_calls_runs_the_tools_before_stopping`。

## 9. 接口与数据结构

用 `FakeLlm` 脚本产生一次**带工具调用**的响应。`tests/fakes/fake_llm.py:49` 的
`tool_stream((call_id, name, arguments))` 就是 `tool_calls` 的表达方式，末尾自动给
`FinishChunk(reason=TOOL_CALLS)`。工具选 `build_default_tools` 里的只读工具 `list_dir`
（`args_model=ListDirArgs(path=".")`，`danger=READ`）。

## 10. 调用流程

`agent.send(...)` → `run_turn()` → 第 1 步模型返回 `tool_calls` → `_run_tools` 执行 →
`agent/turn-stopping` 返回 STOP → turn 以 `BLOCKED` 结束。

## 11. 依赖关系

测试只依赖既有 `Harness` 与 `FakeLlm`，不引入新 fixture 体系、不新增第三方依赖。

## 12. 异常处理

测试需覆盖的判定：策略 STOP 不应导致工具调用被跳过（否则留下孤儿 `tool_calls`）。

## 13. 安全约束

不执行真实设备、真实网络、真实 LLM 调用。工具必须是本地只读的（`list_dir`）。

## 14. 测试要求（必须断言四件事）

1. 工具**确实执行了**：日志里存在该 tool_call 对应的 `tool_result` 事件（不能只有 `tool_call`）
2. turn 结局是 `TurnEndReason.BLOCKED`，且 `result.error["message"]` 等于策略给的 `reason`
3. `step/start` 与 `step/end` 数量相等（事件不许失衡）
4. 模型只被调用 1 次（`fake.calls == 1`），且 `result.steps == 1`

## 15. 验收标准

- 新增测试通过；`tests/unit/test_turn_stopping.py` 全部 5 项通过
- `tests/integration/test_agent_loop.py` 全过，既有断言未被改动
- `ruff check src tests` 通过；`mypy` 无问题
- 六份交付物齐备，`TEST_REPORT.md` 分 PASS/FAIL/NOT_RUN/BLOCKED 四态

## 16. 交付要求

原始命令输出（import 路径确认、pytest、ruff）、测试函数名与断言行号对照、六份交付物清单、
结论（SUBMITTED / BLOCKED）与理由。

## 变更记录

- 2026-12-11 派发时冻结；执行期间无范围变更。
