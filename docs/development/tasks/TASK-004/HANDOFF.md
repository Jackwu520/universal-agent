# HANDOFF — TASK-004

> 状态：**SUBMITTED**（2026-12-11，实施 Agent 只能报 SUBMITTED/BLOCKED）
> 分支 `task/task-004-token-estimate` · 工作树 `E:/ua-wt/task-004`
> 授权依据：`docs/development/decisions/DEC-002-token-window-optional.md`（APPROVED，口径 A）

## 1. 交付物

| 文件 | 内容 |
|---|---|
| `docs/development/tasks/TASK-004/TASK.md` | 任务书（16 项，与派发一致，未变更） |
| `docs/development/tasks/TASK-004/DESIGN.md` | 设计：结构 · 类/函数 · 6 处取舍 · 异常边界 · 测试设计 |
| `docs/development/tasks/TASK-004/IMPLEMENTATION.md` | 实现：文件清单 · 关键实现 · 4 处与原设计的差异 · 未完成 · 配置变化 |
| `docs/development/tasks/TASK-004/TEST_REPORT.md` | 测试：环境 · 原始输出 · 验收映射 · 四态分列 · 失败记录 · 剩余风险 |
| `docs/development/tasks/TASK-004/WALKTHROUGH.md` | 通俗说明 · 目录 · 怎么验证 · 怎么扩展 · 5 条当前限制 |
| `docs/development/tasks/TASK-004/HANDOFF.md` | 本文件 |

## 2. 分支与 commit

| 项 | 值 |
|---|---|
| 分支 | `task/task-004-token-estimate` |
| 代码 + 测试 + 五份文档 commit | `02e218c` feat(loop): 发请求前按 token 估算提前压缩（DEC-002 口径 A） |
| 本 HANDOFF 的 commit | `c0cabee`（初版）→ `3cea959`（补 commit 号与 stat）；完整历史见 `git log --oneline -- docs/development/tasks/TASK-004/HANDOFF.md` |
| 基线 | `main` = `9e2765c`（docs(decision): DEC-002 …） |
| 合并前必读 | `git diff --stat main...HEAD`（见 §7） |

## 3. 完成情况

| 任务书条目 | 状态 |
|---|---|
| A. `TokenMeter.estimate`（唯一新增公开方法，纯函数，无新依赖） | 完成（`meter.py:71`） |
| B1. `AgentConfig.context_window_tokens = 0` + 职责边界注释 | 完成（`loop.py:163`） |
| B2. `__init__` 建 `self._meter` | 完成（`loop.py:257`） |
| B3. `folded.usage` 后 `record()` | 完成（`loop.py:750`） |
| B4. `_drive` 发前检查（`window<=0` 跳过、>0.9 强制压、重建、每 turn 一次、与 400 兜底互不影响） | 完成（`loop.py:612`、`643-680`） |
| B5. 不改 `_maybe_compact` / `Compactor` / `_messages` 语义 | 完成（未触碰这三处） |
| 非目标全部保持 | 完成（`max_chars`/`compact_at`/`compact_keep`/`context/trimmed`/`Settings`/错误码/事件格式均未改） |
| 测试 ≥7 项 | 完成（9 项：单元 5 + 集成 4） |
| 六份交付物、TEST_REPORT 四态分列 | 完成 |

## 4. 测试结果（摘要，原始输出见 `TEST_REPORT.md`）

| 命令 | 结果 |
|---|---|
| 任务书指定 6 文件 pytest | **54 passed**（junit `failures=0 errors=0`） |
| 其中新增 9 项 | **9 passed** |
| `ruff check src tests` | **All checks passed!** |
| `mypy` | **no issues found in 200 source files** |
| 全仓 `pytest tests`（1066 项，含 `tests/architecture`） | **1061 passed, 5 skipped**；`failures=0 errors=0` |
| 变异自检 3 处（还原后无残留） | 3/3 如期变红 |

## 5. 设计符合性

- 与 `DEC-002` 口径 A 一致：默认零变化、token 窗口可选叠加、每 turn 最多一次、
  估算偏保守（锚点取大者）、不引 tokenizer。
- 与任务书**唯一**实质差异：`estimate` 额外计入 assistant 工具调用参数的字符数
  （`AssistantMessage.text` 不含它，不算就是稳定低估）。方向是更保守，符合 DEC-002 §4.5；
  已加 `test_tool_call_arguments_are_counted` 守护，并在 DESIGN §3.1 / IMPLEMENTATION §3 留痕。
- 未越 write-set：`git diff --stat main...HEAD` 只有 9 个文件（2 改 + 2 测 + 5 文档）。
  禁区文件（三组回归测试、`tests/architecture/**`、`pyproject.toml`、`.env`、`AGENTS.md`、
  `docs/development/decisions/**`）一字未动。

## 6. 需主 Agent 处理 / 决定的事项

1. **是否接受 `estimate` 计入工具调用参数**（IMPLEMENTATION §3.1）。若认为超出任务书公式，
   回退方式是删 `meter.py:96-99` 那段 `for call in message.tool_calls` 与对应用例——但那样
   每次工具调用后都会低估。
2. **`context_window_tokens` 接生产装配**：本任务明确非目标，需要新任务给 `Settings` 加字段
   （建议 `UA_LLM_CONTEXT_WINDOW`，`Settings.context_window` 已存在，可直接复用）。
3. **`rebind()` 是否应重建 meter**：当前不重建（保留累计记账），代价是 `context_pressure`
   除数可能过期。当前无消费者；接线时需一并定夺。

## 7. `git diff --stat main...HEAD`

```
 docs/development/tasks/TASK-004/DESIGN.md          | 113 +++++++++++
 docs/development/tasks/TASK-004/IMPLEMENTATION.md  |  62 ++++++
 docs/development/tasks/TASK-004/TASK.md            | 120 ++++++++++++
 docs/development/tasks/TASK-004/TEST_REPORT.md     | 171 ++++++++++++++++
 docs/development/tasks/TASK-004/WALKTHROUGH.md     | 123 +++++++++++
 .../agent/intelligence/contracts/meter.py          |  64 +++++-
 .../agent/runtime/agent_loop/loop.py               |  56 ++++++
 tests/integration/test_presend_compaction.py       | 215 +++++++++++++++++++++
 tests/unit/test_token_estimate.py                  | 102 ++++++++++
 9 files changed, 1025 insertions(+), 1 deletion(-)
```

（`main...HEAD` 现为 **10 个文件**：上面 9 个 + `HANDOFF.md` 自身。HANDOFF 每次修文档都会
让总插入行数变化，精确值以 `git diff --stat main...HEAD` 为准；上面是代码提交 `02e218c` 的快照。）

## 8. 未解决问题与剩余风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 真实 provider 的系数偏差未验证 | 估算可能偏乐观/偏保守 | 锚点取大者 + 10% 余量 + 400 兜底路径原样保留；校准归 P3 |
| 图片 token 未计入（首轮无锚点时低估） | 带图的长会话可能仍吃一次 400 | 第二轮起锚点补上；后续可把 `IMAGE_CHARS` 下移或另设常量 |
| `rebind()` 不重建 meter | `context_pressure` 除数过期 | 当前无消费者，见 §6.3 |
| 每 turn 只压一次 | 同 turn 内二次撑爆只能靠 400 兜底 | 刻意保守（避免每步一次摘要调用）；DESIGN §3.3 |
| `python scripts/check.py` 未跑 | 总门未走 | 任务书只要求 ruff + mypy + 指定测试；全仓 pytest 已单独跑过 |

## 9. 回滚方案

删 `AgentConfig.context_window_tokens` 字段、`__init__` 的 `self._meter` 两行、`_drive` 里的
`presend_compacted` 与发前检查块（`loop.py:612`、`643-680`、`750`）、`_PRESEND_COMPACT_RATIO`、
`meter.estimate` 与两个测试文件即可回到"只有字符预算"的状态；`record`/`_pressure` 不受影响。

## 10. 结论

**SUBMITTED**。验收标准 ①–⑪ 全部有可复现证据（映射见 `TEST_REPORT.md` §3）；
仅 3 项按任务书要求/设计**未跑**（`scripts/check.py` 总门、真实 provider 校准、生产装配接线），
均已写明原因，未虚报。
