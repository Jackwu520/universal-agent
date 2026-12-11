# 实施状态（IMPLEMENTATION STATUS）

> 快照 2026-12-11 · **本轮状态：设计完成，未实施任何业务功能**。
> 本文件是任务进展的唯一真值表；实施阶段每完成一项即更新，不提前标记完成。

---

## 1. 阶段状态总览

| 阶段 | 状态 | 说明 |
|---|---|---|
| PHASE 0-A 基线审计 | ✅ 完成 | 13 模块源码 AST 核实 + 文档交叉验证 |
| PHASE 0-B 目标架构设计 | ✅ 完成 | SYSTEM_DESIGN.md |
| PHASE 0-C 模块规格 | ✅ 完成 | 13 份 SPEC.md |
| PHASE 0-D 类/函数级设计 | ✅ 完成 | 各 SPEC §9 + KEEP/MODIFY/ADD 标记 |
| PHASE 0-E 任务拆分 | ✅ 完成 | TASKS/ P0–P5 |
| PHASE 0-F 测试设计 | ✅ 完成 | TESTING/ 4 份 |
| PHASE 0-G 文档一致性 | ✅ 完成 | 本文件 + DECISION_LOG.md |
| **业务功能实施** | ⛔ **未开始（等待用户审查批准）** | 本任务完成即停止 |

---

## 2. 任务实施状态表

| Task ID | 目标 | 状态 | 批准门 | 前置依赖 | 备注 |
|---|---|---|---|---|---|
| P0-01 | 总任务书与契约冻结 | ✅ 完成 | — | — | 本轮交付 |
| P1-01 | 完成判定策略（G8） | ⬜ 未实施 | 无需 | P0-01 | 待用户批准总任务书后启动 |
| P1-02 | token 估算（G7） | ⬜ 未实施 | 无需 | P0-01 | — |
| P1-03 | turn/LLM 超时（G10） | ⬜ 未实施 | 无需 | P1-02 | — |
| P1-04 | 记忆更新/遗忘（G5） | ⬜ 未实施 | 无需 | P0-01 | — |
| P1-05 | 生产 stage handler（G6） | ⬜ 未实施 | 无需 | P0-01 | — |
| P2-01 | Mobile Runtime 骨架 | ⬜ 未实施 | **GATE-1 PENDING** | P1-05 | 不得提前实现 |
| P2-02 | Open-AutoGLM Adapter | ⬜ 未实施 | GATE-1 | P2-01 | — |
| P2-03 | Mobile Policy+Verify 闭环 | ⬜ 未实施 | GATE-1 | P2-01 | — |
| P3-01 | 真机契约回放（G4） | ⬜ 未实施 | 无需 | P0-01 | 本轮不连真设备 |
| P3-02 | Computer World 契约 | ⬜ 未实施 | 无需 | P3-01 | — |
| P4-01 | World 能力发现 | ⬜ 未实施 | 无需 | P1 | — |
| P4-02 | 跨 World 编排（G3） | ⬜ 未实施 | **GATE-2 PENDING** | P4-01 + P5-01 设计 | 不得提前实现 |
| P5-01 | 外部事件落盘（G1） | ⬜ 未实施 | **GATE-3 PENDING** | P0-01 | 不得提前实现 |
| P5-02 | pause/resume（G2） | ⬜ 未实施 | **GATE-4 PENDING** | P5-01 | 不得提前实现 |
| P5-03 | 多进程锁（G9） | ⬜ 未实施 | **GATE-5 PENDING** | P5-01 | — |
| P5-04 | 产品化收尾 | ⬜ 未实施 | 无需 | P3 + P4 | — |

状态词表：`⬜ 未实施` · `🔄 进行中` · `✅ 完成（已验证）` · `⏸ 暂停（待批准）` · `❌ 失败（需回滚）`。

---

## 3. 交付文件清单（本轮产出）

| 文件 | 状态 | 说明 |
|---|---|---|
| `development_plan/MASTER_PLAN.md` | ✅ 已生成 | 总导航 + 基线 + 阶段报告 |
| `development_plan/SYSTEM_DESIGN.md` | ✅ 已生成 | PHASE 0-B 目标架构 |
| `development_plan/DEPENDENCY_GRAPH.md` | ✅ 已生成 | 四类关系区分 |
| `development_plan/DATA_FLOW.md` | ✅ 已生成 | 事实流/广播流/副作用流 |
| `development_plan/ARCHITECTURE_RULES.md` | ✅ 已生成 | 不变量 + 分层矩阵 |
| `development_plan/MODULE_SPECIFICATIONS/*.md` | ✅ 13 份已生成 | core 6 + agent 4 + app 3 |
| `development_plan/TASKS/*.md` | ✅ 6 份已生成 | 索引 + P1–P5 |
| `development_plan/TESTING/*.md` | ✅ 4 份已生成 | 回归/集成/真实/验收 |
| `development_plan/CHANGE_MANAGEMENT/DECISION_LOG.md` | ✅ 已生成 | 差异 + 5 个待批准门 |
| `development_plan/CHANGE_MANAGEMENT/IMPLEMENTATION_STATUS.md` | ✅ 已生成 | 本文件 |

---

## 4. 本轮未做的事（诚实声明）

- ❌ 未修改任何业务源码（`src/universal_agent/**` 零改动）
- ❌ 未修改任何既有测试（`tests/**` 零改动）
- ❌ 未安装依赖、未修改配置
- ❌ 未连接或修改真实设备
- ❌ 未执行任何开发任务
- ❌ 未声称任何候选设计已实现
- ❌ 未修改旧文档（MAP / ARCHITECTURE / DECISIONS 等）

---

## 5. 下一步

**等待用户审查总任务书**。用户审查后：

1. 若批准整体方案 → 按 `TASKS/` 顺序启动 P1（无需批准门的任务先行）。
2. 若需调整 → 在 `DECISION_LOG.md` 记录调整意见，重新评审对应 SPEC / TASK。
3. 涉及 GATE-1~5 的任务 → 单独批准后才启动。

实施过程中每完成一个任务，必须：①跑对应 A 编号验收 ②更新本文件状态 ③更新 DECISION_LOG（若有偏差）。

---

## 6. 实施进度（TASK 级 · 主 Agent 审查后才记 ACCEPTED）

| TASK | 任务书编号 | 状态 | 分支 / 提交 | 验收 | 备注 |
|---|---|---|---|---|---|
| `TASK-001` | P1-01 完成判定可插拔（G8） | **ACCEPTED**（PASS_WITH_NOTES） | `task/p1-01-turn-stopping` → 合并提交 `370ecd0` | 见下 §6.1 | 4 项契约测试；N1–N4 为已记录非阻塞问题 |
| `TASK-002` | P1-01 遗留 N2 补测 | **ACCEPTED**（PASS） | 见 §7 | 见 §7 | 「有工具调用 + STOP」分支现有用例守护 |
| `TASK-003` | 新增 `ErrorCode.TURN_STOPPED`（N1） | **ACCEPTED**（PASS） | 见 §8 | 见 §8 | 闭集扩展，经用户批准（`DECISION_LOG` U-02） |
| `TASK-004` | 发前 token 估算与提前压缩（P1-02 / G7） | **ACCEPTED**（PASS_WITH_NOTES） | `task/task-004-token-estimate` → `fab4417` | 见 §9 | 口径 A；三变异命中 |
| `TASK-005` | 生产装配接线与 rebind 修 meter（N6/N7） | **ACCEPTED**（PASS_WITH_NOTES） | `task/task-005-window-wiring` → merge commit `9a5622d` | 见 §10 | 全链路打通；三变异命中 |
| `TASK-006` | turn / LLM 请求级总时限（P1-03 / G10） | **ACCEPTED**（PASS_WITH_NOTES） | `task/task-006-timeout` → merge commit `f4889f0` | 见 §11 | 1089 测试全绿（+23）；四变异命中；默认关 |

### 6.1 TASK-001 独立复核记录（2026-12-11）

**改动范围**（`git diff main...HEAD`，仅 3 个文件，未越界）：
`agent/runtime/state/events.py` +53 · `agent/runtime/agent_loop/loop.py` +112/-2 · `tests/unit/test_turn_stopping.py` +197。

**我亲自验证的事实**（非采信自评）：

| 检查 | 方法 | 结果 |
|---|---|---|
| 导入的是被审查的代码树 | `python -c "print(loop.__file__)"` | 指向 worktree，未误用主树 editable 安装 |
| 新增契约测试 | 分支只读快照内独立跑 pytest | 4 项全过 |
| 既有 agent loop 回归 | `tests/integration/test_agent_loop.py` | 全过，未改断言 |
| 分层与仓库守门 | `tests/architecture/` | 全过，未碰 `test_layering.py` |
| 全量回归 | 快照内 `pytest tests` | exit=0（基线 1046 + 新增 4） |
| 静态检查 | ruff / mypy | `All checks passed` / 200 文件无问题 |
| step/start↔step/end 配对 | 读 `_run_tools` 尾部 894 行 | STOP 走工具路径时 `step_end` 已写，事件平衡 |
| 零 handler 行为不变 | 测试断言完整事件序列 | `USER→TURN_START→STEP_START→ASSISTANT→STEP_END→TURN_END(completed)` |

**非阻塞问题**（已记录，进后续批次）：

- **N1** STOP 复用 `ErrorCode.UNKNOWN`，与 `_step_blocked` 注释"统一 UNKNOWN 会分不清钩子拒绝与钩子崩了"的原则相悖。闭集新增错误码属 B 类变更，需用户批准后另开任务。
- **N2** "本步有工具调用 + STOP"分支是实施 Agent 自行补的行为（任务书未定义），**无测试覆盖**。下一批补一条测试，或把该分支收敛为 `CONTINUE`——按"不新增未验证语义"原则，优先补测试。
- **N3** NUDGE 后历史以 assistant 结尾，提醒只进 system。OpenAI 兼容网关通常可继续，但真实 provider 需验证 → 纳入 P3 真机契约回放。
- **N4** `finish=max_tokens` 且无工具调用时在 gate 之前返回，策略看不到该格，与 `TurnStopGate.finish` 字段语义轻微错位。

**流程缺口**：本任务未提交六份交付物（TASK/DESIGN/IMPLEMENTATION/TEST_REPORT/WALKTHROUGH/HANDOFF）。交付协议于 2026-12-11 19:10 才确立，不追溯本任务；**自 TASK-002 起强制**。

---

## 7. TASK-002 · turn-stopping「有工具调用 + STOP」分支补测

| 项 | 值 |
|---|---|
| 任务书编号 | P1-01 遗留 N2 |
| 状态 | **ACCEPTED**（PASS） |
| 分支 / 合并 | `task/task-002-n2-test` → `4b13954` |
| 交付物 | `docs/development/tasks/TASK-002/` 六份齐备（550 行） |

### 7.1 独立复核

| 检查 | 方法 | 结果 |
|---|---|---|
| write-set 未越界 | `git diff --name-only main...HEAD` | 7 个文件：1 测试 + 6 文档；`src/**` 零改动 |
| 既有 4 项断言未改 | 读 diff | 唯一删除行是 import 追加 `tool_stream` |
| 新用例四件断言 | 读代码 181–236 行 | ①`tool_result` 存在且 `tool_call_id` 配对 ②`BLOCKED`+原因逐字 ③step 开关各 1 次 ④`fake.calls==1`、`steps==1`；另加 `tool_result` 早于 `turn_end` 的顺序断言 |
| 全量回归 | 快照内 `pytest tests` | exit=0（覆盖 5 项单测 + 16 项集成 + `tests/architecture`，含新增 `docs/development/tasks/` 后的文档布局守门） |
| **变异测试** | 注入"STOP 时跳过 `_run_tools`" | **仅新用例红**（`assert [] == ['c1']`），其余 4 项仍绿 → 测试真有牙 |
| 六份交付物质量 | 抽查 TEST_REPORT / HANDOFF / IMPLEMENTATION §3 | 数字与命令为真实输出；两处与原设计的差异如实记录（含"断言 `(empty)` 写错后修正"），未减判定项 |

### 7.2 主 Agent 补位

实施 Agent 将 `scripts/check.py` 与 `pytest tests/architecture` 记为 `NOT_RUN`（理由：需在主树执行）。我在合并前的分支快照内跑了全量 `pytest tests`，exit=0，等于把这两项 NOT_RUN 补成了 PASS；`ruff`/`mypy` 沿用它已贴的原始输出，合并后在主树复跑一次确认。

### 7.3 结论说明

- **PASS 而非 PASS_WITH_NOTES**：任务书四项验收全部满足，且变异测试证明断言有效，无遗留问题。
- N1（`TURN_STOPPED` 错误码）、N3（NUDGE 后历史以 assistant 结尾）、N4（`max_tokens` 不进 gate）仍挂着，分别等用户批准 / P3 真机回放 / 后续批次。

---

## 8. TASK-003 · 新增 `ErrorCode.TURN_STOPPED`（原 N1）

| 项 | 值 |
|---|---|
| 授权 | `DEC-001`（`DECISION_LOG` U-02，用户 2026-12-11 批准） |
| 状态 | **ACCEPTED**（PASS） |
| 分支 / 合并 | `task/task-003-turn-stopped` → `29575f4` |
| 交付物 | `docs/development/tasks/TASK-003/` 六份齐备（473 行） |

### 8.1 独立复核

| 检查 | 方法 | 结果 |
|---|---|---|
| write-set | `git diff --name-only` | 9 个文件（6 文档 + 2 源码 + 1 测试），无越界 |
| 源码最小化 | 读 diff | `errors.py` +6（新分节，放在 `UNKNOWN` 兜底之前）；`loop.py` 仅 2 处字面量替换，分支结构未动 |
| `max_steps` 未受累 | 读 diff + 守护用例 | `loop.py:791` 保持 `UNKNOWN` |
| 断言只增不减 | 读测试 diff | 2 条新断言 + 1 个新用例；无删除、放宽、skip |
| 全量回归 | 快照内 `pytest tests` | exit=0 |
| **变异 M1** | 一处 STOP 退回 `UNKNOWN` | `test_stop_ends_the_turn_as_blocked_with_the_gate_reason` 红，其余 5 绿 |
| **变异 M2** | 预算耗尽改成 `TURN_STOPPED` | `test_step_budget_exhaustion_stays_unknown` 红，其余 5 绿 |

### 8.2 结论

两条新断言分别被两次定向变异命中，说明"归因可区分"这件事是被测试守住的，不是注释里写写。
`scripts/check.py` 仍被实施 Agent 记为 `NOT_RUN`（判据：需主仓库解释器），已由我在合并前快照内补跑，exit=0；合并后在主树复跑确认。

**遗留变化**：N1 关闭；N3 / N4 保留。

---

## 9. TASK-004 · 发前 token 估算与提前压缩（原 P1-02 / G7）

| 项 | 值 |
|---|---|
| 授权 | `DEC-002`（`DECISION_LOG` U-03，用户选 A） |
| 状态 | **ACCEPTED**（PASS_WITH_NOTES） |
| 分支 / 合并 | `task/task-004-token-estimate` → `fab4417` |
| 交付物 | `docs/development/tasks/TASK-004/` 六份（701 行） |

### 9.1 独立复核

| 检查 | 方法 | 结果 |
|---|---|---|
| write-set | `git diff --name-only` | 10 个文件；三个禁区测试、`architecture/**`、`pyproject.toml` 零改动 |
| `window<=0` 零成本 | 读 `loop.py` 发前块 + spy 测试 | 整段 `if window > 0` 包住，`estimate` 一次不调 |
| 两个开关未混用 | 读代码 | `presend_compacted` 与 `overflow_retried` 独立；400 路径原样 |
| 压完重建 | 读代码 + 测试断言请求顺序 | 摘要请求先于对话请求，且旧历史已换摘要 |
| 全量回归 | 快照内 `pytest tests` | exit=0，**1061 passed**（基线 1046 + 前三次任务 6 + 本次 9） |
| 数字对账 | 它报 1061 passed/5 skipped（1066），我跑 1061 passed/0 skip | `-o addopts=""` 会收集 live 用例后 skip；默认 `-m 'not live'` 直接不收。通过数一致，非虚报 |
| **变异 M1**：发前检查整段失效 | 注入 `and False` | `test_small_window_compacts_before_send` + `test_summarizer_failure_...` 红，两个零配置用例仍绿 |
| **变异 M2**：`window=0` 也估算 | 去掉 `window > 0` 条件 | 两个零配置用例**同时**红（含"基线行为不变"），说明该测试也能抓"关不掉却在压" |
| **变异 M3**：去掉锚点校正 | `return heuristic` | `test_estimate_is_anchored_by_last_usage` 红 |

### 9.2 实施 Agent 主动申报的偏差（已裁定接受）

`estimate` 额外把 assistant 消息里的工具调用参数计入字符数。原任务书只写"消息文本"。裁定：**接受**，理由——工具调用参数对网关是实打实的输入 token，漏算会让"读整文件"这类调用低估数千 token；该行为有专门用例守护，且方向更保守，符合 `DEC-002 §6.3`。

### 9.3 遗留（已登记，非阻塞）

- **N5** 图片 token 记为 0：视觉类请求首轮可能低估。归 P3 真机回放一起校准。
- **N6** `rebind()` 不重建 meter（`context_pressure` 除数可能过期；当前无消费者）。
- **N7** **生产装配未接** `Settings.context_window` → `AgentConfig.context_window_tokens`，功能在产品里尚不可达。需单开 TASK-005，本任务刻意不扩范围。
- **N8**（cosmetic）`_json_len()` 返回字符串而非长度，名字与返回类型不符。

---

---

## 10. TASK-005 · 生产装配接线与 rebind 修 meter（原 N6 / N7）

| 项 | 值 |
|---|---|
| 授权 | `DEC-002`（N6 / N7 的收尾，无需新决策） |
| 状态 | **ACCEPTED**（PASS_WITH_NOTES） |
| 分支 / 合并 | `task/task-005-window-wiring`（`7bf5db3` + `6177667` + `e24e1cb`）→ merge commit |
| 交付物 | `docs/development/tasks/TASK-005/` 六份 |

### 10.1 独立复核

| 检查 | 方法 | 结果 |
|---|---|---|
| write-set | `git diff --stat main...HEAD` | 9 个文件 +1115/-1；`application.py`、`loop.py`、`test_window_wiring.py` + 6 份文档；禁区零改动 |
| 只动该动的地方 | 逐行读源码 diff | 两处功能改动（接线 1 行、`rebind` 重建 meter 1 行+注释）＋一处注释纠真（`loop.py:162`） |
| 注释纠真是否超范围 | 读改动语义 | 原文"生产装配未接此字段（另开任务）"在本任务合并后即为假话，改为指向 `_turn_deps`。判**正确纠真**，非违规 |
| 全量回归 | 快照 `.ua/review-task-005` 内 `pytest tests` | `tests=1066 failures=0 errors=0 skipped=0`（基线 1061 + 本任务 5） |
| 导入来源校验 | `python -c "print(universal_agent.__file__)"` | 指向快照 `src`，未被主仓 editable 安装劫持 |
| live 用例未真跑 | 读 `pyproject.toml` | `addopts = -q -m 'not live'`，两个 live 文件**取消收集**，未打真模型 |
| **变异 M1**：删掉接线那行 | 删除 `context_window_tokens=...` | 仅 2 红，正是 `test_settings_window_reaches_the_agent_config` / `test_env_window_setting_...`；其余 1064 绿 |
| **变异 M2**：`rebind` 不重建 meter | 删除重建行 | 仅 2 红，正是 `test_rebind_switches_the_window_...` / `test_rebind_updates_derived_objects_together` |
| **变异 M3**：`window > 0` → `>= 0` | 破坏"默认关"守卫 | 4 红：两个零配置用例 + 默认 settings 用例 + rebind 用例，说明"关不掉"能被抓住 |

### 10.2 关键裁定（我做的、实施 Agent 不能自己定的）

1. **`rebind` 重建 meter 会清空累计计数** —— 接受。依据是 `snapshot()` 全仓无调用方，"拿旧窗口算新请求压力"是实际错误，丢一份没人读的计数不构成损害；已在代码注释里写死"将来出账单必须改成保留累计量"。
2. **`loop.py:162` 注释改真** —— 接受。属事实纠错，不改行为。

### 10.3 遗留（已登记，非阻塞）

- **N6 / N7 关闭**（本任务正是修它们）。
- **N9**（新）`rebind` 清累计量本身是诚实取舍，但若将来接账单/成本统计，必须按注释改法重做——已在 `HANDOFF.md` 与代码注释双写。
- **N5 / N8 / N3 / N4** 状态不变。

### 10.4 至此 P1-02 闭环

`Settings.context_window` → `AgentConfig.context_window_tokens` → `TokenMeter` 全链路已通，产品里**真的能用**了：`.env` 写 `UA_LLM_CONTEXT_WINDOW=4k` 即触发发前估算；不写则行为与引入前逐字一致。

---

## 11. TASK-006 · turn / LLM 请求级总时限（原 P1-03 / G10）

| 项 | 值 |
|---|---|
| 授权 | `DEC-003`（错误码口径）+ `DEC-004`（压缩流继承时限裁决） |
| 状态 | **ACCEPTED**（PASS_WITH_NOTES） |
| 分支 / 合并 | `task/task-006-timeout`（`3d9bbcb` 实现 + `0d300bf` 交付物 + `afff613` 任务书更正）→ merge commit `f4889f0` |
| 交付物 | `docs/development/tasks/TASK-006/` 六份 |

### 11.1 独立复核（9 分 03 秒，主 Agent 未碰代码、未读大 diff）

| 检查 | 方法 | 结果 |
|---|---|---|
| write-set | `git diff --stat main...HEAD` | 13 文件 +1746/-16：5 源码 + 3 新测试 + 5 交付物；全在 §6 白名单 |
| 禁区 | 文件名过滤 | `tests/architecture/`、`pyproject.toml`、`cancel.py`、`events.py`、`AGENTS.md`、5 个既有测试**零改动** |
| 错误码位置 | 读 `errors.py:71/74/77` | `TURN_TIMEOUT` 位于 `TURN_STOPPED` 与 `UNKNOWN` 之间，`StrEnum` |
| 请求级时限 | 读 `retry.py:66,82` | 每 attempt 重置 deadline；`None` 走原 `async for` 零开销；`Cancelled` 先于超时上抛 |
| turn 级时限 | 读 `loop.py:406,650,686` | 记录 deadline；检查在 `_enter_step`(686) **之前**(650) |
| env 归一 | 读 `config.py:415` | 缺失 / 空 / `<=0` → `None`；非数字抛 `ConfigError` |
| 接线单向 | 读 `application.py:978-984` | `Settings → AgentConfig`；`agent/runtime` 无 `platform` 导入 |
| 全量回归 | 独立重跑 + junit xml | `tests=1089 failures=0 errors=0 skipped=0`（基线 1066 + 本任务 23 = 7+6+10） |
| 架构 / 静态 | `pytest tests/architecture`、`scripts/check.py` | 45 绿；ruff 通过；mypy 200 文件无问题 |
| **变异 M1**：删循环顶 deadline 检查 | 临时 worktree 注入 | 仅 T2、T3 红（2 红 / 21 绿） |
| **变异 M2**：`turn_timeout_s` 默认改 `0.0` | 同上 | 仅 T1 红（1 红 / 22 绿），"默认关"守卫有效 |
| **变异 M3**：`Cancelled` 也转 `LLM_TIMEOUT` | 同上 | T6 两条红（2 红 / 21 绿） |
| **变异 M4**：`<=0` 不归 `None` | 同上 | T8 的 `-1`/`0`/`0.0`/`-0.5` 四条红（4 红 / 19 绿）；`""` 不红属正确（空串在字符串层已归一） |

### 11.2 关键裁定

1. **压缩摘要流继承请求级时限** —— **接受**。任务书 §4.1 原写"不受影响"，与 `_compactor_for`（`loop.py:181-193`）传 `retry=config.retry` 的事实矛盾；`compact.py:128` 为 `retry or RetryPolicy(...)`。代码无错、任务书错，行为本身更合理（摘要流也是一次 LLM 调用）。见 `DEC-004`。
2. **复核 Agent 越界改任务书（`afff613`）** —— 不返工，但确立约束：复核 Agent 只读只跑、只上报，不得写任何文件；审查者不得靠改标准迁就实现。见 `DEC-004 §6`。

### 11.3 遗留（非阻塞）

- **N10**（新）程序化构造 `Settings(turn_timeout_s=-1)` 不经归一，仅 env 层守。防御纵深可加强，非阻断。
- `UA_TURN_TIMEOUT_S` / `UA_LLM_REQUEST_TIMEOUT_S` 默认关，不配置时产品行为与引入前**逐字一致**。
- **N5 / N8 / N3 / N4 / N9** 状态不变。
