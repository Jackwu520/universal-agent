# HANDOFF — TASK-005

> 状态：**SUBMITTED**（2026-12-11；实施 Agent 只能报 SUBMITTED / BLOCKED）
> 分支 `task/task-005-window-wiring` · 工作树 `E:/ua-wt/task-005`
> 授权依据：`docs/development/decisions/DEC-002-token-window-optional.md`（APPROVED，口径 A）
> 前置：TASK-004 遗留 N6（生产装配未接 `context_window_tokens`）、N7（`rebind` 不重建 meter）

## 1. 交付物

| 文件 | 内容 |
|---|---|
| `docs/development/tasks/TASK-005/TASK.md` | 任务书 16 项（原文照录）+ §17 执行中记录（两处注释同步、负数校验结论） |
| `docs/development/tasks/TASK-005/DESIGN.md` | 设计：数据通路 · 类/函数 · 3 处取舍 · 接口 · 时序 · 异常 · 测试设计 |
| `docs/development/tasks/TASK-005/IMPLEMENTATION.md` | 实现：文件清单 · 源码原文 · 4 处与原设计差异 · 未完成 · 配置依赖变化 |
| `docs/development/tasks/TASK-005/TEST_REPORT.md` | 环境 · 原始输出 · 验收映射 · 四态分列 · 失败记录 · 剩余风险 |
| `docs/development/tasks/TASK-005/WALKTHROUGH.md` | 通俗说明 · 怎么打开 · 数据流 · 怎么验证 · 怎么扩展 · 7 条限制 |
| `docs/development/tasks/TASK-005/HANDOFF.md` | 本文件 |

## 2. 分支与 commit

| 项 | 值 |
|---|---|
| 分支 | `task/task-005-window-wiring` |
| 代码 + 测试 + 五份文档 | `7bf5db3` feat(bootstrap): 把 token 窗口接到生产装配链，rebind 重建 meter |
| 基线 | `main` = `abd33bb`（docs(status): TASK-004 验收结论） |
| 精确改动面 | `git diff --stat main...HEAD`（见 §7；HANDOFF 自身会让行数再变一次） |
| 本 HANDOFF 的提交 | 在 `7bf5db3` 之后单独一条；完整历史见 `git log --oneline -- docs/development/tasks/TASK-005/HANDOFF.md` |

## 3. 完成情况

| 任务书条目 | 状态 |
|---|---|
| §4.1 `_turn_deps` 加 `context_window_tokens=self.settings.context_window` + 注释 | 完成（`application.py:974`，注释 `:970-973`） |
| §4.2 `rebind` 在 `if config is not None` 内重建 meter + 写清取舍 | 完成（`loop.py:336-343`） |
| §4.3 新增测试 ≥4 项 | 完成（5 项，`tests/integration/test_window_wiring.py`） |
| §5 非目标（`_clamp_budget` / `Settings` / `estimate` / `_PRESEND_COMPACT_RATIO` / `compaction` 语义 / P3 校准） | 全部未触碰 |
| §11 负数校验：已有则不重复加 | 已有（`config.py:_size()` 对 `<=0` 抛 `ConfigError`），未加新校验；理由见 `DESIGN.md` §3.3 |
| §14 六份交付物 + 四态分列 | 完成（本目录 6 份，`TEST_REPORT.md` §4） |

## 4. 测试结果（原始输出见 `TEST_REPORT.md`）

| 命令 | 结果 |
|---|---|
| 指定 4 文件 pytest（新 5 + 禁区 30） | **35 passed**；junit `failures="0" errors="0"` |
| `tests/architecture` | **45 passed**；junit `0/0` |
| `tests/unit`（634，含禁区 2 文件） | **634 passed**；junit `0/0` |
| `tests/integration` 全量 + `e2e/test_turn_budget.py` | **175 passed, 1 warning**；junit `0/0` |
| `ruff check src tests` | **All checks passed!** |
| `mypy` | **no issues found in 200 source files** |
| 变异自检 A（撤掉接线）/ B（撤掉 meter 重建） | 各 **2 failed**，定位到对应用例；还原后重跑全绿 |
| `pytest tests`（整个 tests/） | **NOT_RUN**（工具中断，未粉饰；已用 unit 全量 + integration 全量 + turn_budget 覆盖） |
| `python scripts/check.py` | **NOT_RUN**（任务书未要求；ruff/mypy/architecture/指定测试均已单独跑） |

## 5. 设计符合性

- **接线方向单一**：`Settings.context_window` → `AgentConfig.context_window_tokens` →
  `TokenMeter`。未新增旁路，未让 `loop.py` import `platform`（`tests/architecture` 45 项全绿）。
- **默认零变化**：0 时 `estimate` 零调用、零压缩事件、一次对话调用（`:165-167` 三条断言；
  另有禁区 `test_presend_compaction.py` 4 项未改且全绿）。
- **rebind 语义一致**：meter 与 `_compactor` / `_context` 同属"配置派生物"，一起换。
- **未越 write-set**：`git status` 只有 2 个源码文件 + 1 个新测试 + 本目录；禁区文件一字未动。
- **与任务书的两处文字差异**（都不是"顺手重写"，逐条列在 `IMPLEMENTATION.md` §3）：
  1. `loop.py:162` 的 `AgentConfig` 注释由"生产装配未接此字段（另开任务）"改为
     "生产装配见 `platform/bootstrap` 的 `_turn_deps`"——不改就是假话；
  2. 测试做到 5 项（任务书要求 ≥4），把 `Settings.load` 的端口一致性单独拆了一条。

## 6. 需主 Agent 处理 / 决定的事项

1. **`rebind` 重建 meter 会清累计量**——这是本任务**唯一**可能招致返工的取舍。选它的依据
   （`snapshot()` 全仓无调用方）已在 `DESIGN.md` §3.1 留痕，行为也被 `test_window_wiring.py:209`
   钉住。**如果你认为"累计量必须跨请求保留"**，请把我改成方案 B：在 `TokenMeter` 加一个
   只换窗口的方法，并在同日重算 `context_pressure`（它是 `record()` 时写进快照的字段，
   只换 `_context_window` 会留下"字段正确、数值过期"的隐蔽错误）。
2. **`UA_LLM_CONTEXT_WINDOW` 的语义扩宽**：此前只夹字符预算，现在还会打开发前压缩。
   对已声明该值的部署，升级后长会话会多一次摘要调用（正常路径）。是否需要在
   `docs/`/升级说明里提一句，由你定（本任务 write-set 不含对外文档）。
3. **窗口是"部署事实"而非"请求参数"**：`rebind_agent` 从 `self.settings` 取，不接受按请求
   覆盖。若产品需要"用户在 UI 里选小模型 → 立即换窗口"，需另开任务（会涉及公共接口）。

## 7. `git diff --stat main...HEAD`

```
 docs/development/tasks/TASK-005/DESIGN.md          | 171 ++++++++++++++
 docs/development/tasks/TASK-005/IMPLEMENTATION.md  |  89 +++++++
 docs/development/tasks/TASK-005/TASK.md            | 130 +++++++++++
 docs/development/tasks/TASK-005/TEST_REPORT.md     | 207 +++++++++++++++++
 docs/development/tasks/TASK-005/WALKTHROUGH.md     | 128 +++++++++
 .../agent/runtime/agent_loop/loop.py               |  11 +-
 .../platform/bootstrap/application.py              |   5 +
 tests/integration/test_window_wiring.py            | 258 +++++++++++++++++++++
 8 files changed, 998 insertions(+), 1 deletion(-)
```

（上面是 `7bf5db3` 的快照，不含本 HANDOFF；加上后是 9 个文件。精确值以本命令重跑为准。）

## 8. 未解决问题与剩余风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| rebind 清累计量 | 将来接成本面板时"费用只有最后一条请求" | 当前无消费者；`test_window_wiring.py:209` 钉住行为，改时会红 |
| 估算系数未按 provider 校准 | 可能偏乐观/偏保守 | 锚点取大者 + 10% 余量 + 400 兜底路径原样保留；归 P3 |
| 图片 token 未计入（首轮） | 带图长会话可能仍吃一次 400 | 第二轮起锚点补上（TASK-004 遗留） |
| 每 turn 只强制压一次 | 同 turn 内二次撑爆靠 400 兜底 | 刻意保守，见 TASK-004 DESIGN §3.3 |
| "窗口 4000 + 预算被夹到 4000" 组合无行为断言 | 该组合下两套阈值同时可触发，归因不清 | 只做字段级端口验证；`TEST_REPORT.md` §6.5 已登记 |
| 全仓 `pytest tests` 未跑完 | `tests/e2e` 其余用例与 `tests/plugins` 未覆盖 | 已跑 unit 全量 + integration 全量 + `e2e/test_turn_budget.py`；剩余部分与本改动无交集 |

## 9. 回滚方案

删 `application.py:974` 一行 + `loop.py:343` 一行 + `tests/integration/test_window_wiring.py`
+ 本目录 6 份文档即可。`AgentConfig.context_window_tokens` 保留（默认 0，无副作用）。

## 10. 结论

**SUBMITTED**。任务书 §13 的 4 项要求全部有可复现证据（映射见 `TEST_REPORT.md` §3，
共 5 个用例覆盖）；§14 六条验收标准全绿。两项 **NOT_RUN**（全仓 `pytest tests`、`scripts/check.py`）
已写明原因与替代覆盖，**未**把任何未执行项记为 PASS。
没有发现必须 `BLOCKED` 的条件（沙箱未阻止写入）。
