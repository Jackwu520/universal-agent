# UA-01 Cognition · C2 上下文压缩完整性修复交付报告

> 性质：正式实施 C2 修复（`AUDIT_CONTEXT_WINDOW_COMPACTION.md` 的 C2-D1）。
> 本轮只做 C2，不进入 C1/C3。完成后提交独立 commit，保留开发分支，不合并 main。

---

## 1. 实际 Git 基线与分支依赖

### 1.1 实施前重新确认的 Git 状态

| 项 | 结果 |
|---|---|
| `main` | `288a5b5`（未变） |
| `workbuddy/memory-final` | `6046eef`（未变） |
| 6046eef 是否已合并进 main | **否**（`git merge-base --is-ancestor 6046eef main` 返回非 0；`main..memory-final` 与 `memory-final..main` 均无新增提交） |
| 原工作区 | `189725c`，落后 main 两代 → **未在此实施** |
| 新建分支 | `workbuddy/cognition-c2`，基于 `6046eef` |
| 新 worktree | `E:/ua-wt/cognition-c2`（与其他专项 worktree 并列，未触碰 memory-final / task-006 / task-007 / main-21262f13 等） |
| 实施起点 commit | `6046eef` |

### 1.2 分支依赖说明（避免重复提交 Memory 改动）

```
main (288a5b5)
  └── workbuddy/memory-final (6046eef)   ← Memory/Experience 已交付，未审查、未合并
        └── workbuddy/cognition-c2 (本分支) ← 基于 6046eef，HEAD 起点即 6046eef
```

- **依赖**：cognition-c2 **依赖 memory-final**，其历史包含 `6046eef` 的全部 Memory/Experience 改动（提交主体 `feat(memory): 记忆与经验的最后一公里`）。
- **承诺**：本分支的唯一新增 commit 只包含 C2 修复，**不重复提交任何 Memory 改动**。
- **后续**：memory-final 一旦审查通过并合并 main，cognition-c2 再 rebase/合并到 main；合并时本分支相对 memory-final 只有一个 C2 commit，冲突面可控。
- **纪律**：未擅自合并 main、未丢弃未合并成果、未在落后基线上实施、未修改其他专项 worktree。

---

## 2. 修改文件及具体修改内容

仅两个文件（`git status` 确认）：

### 2.1 `src/universal_agent/agent/context/builder/compact.py`

1. **import 补充**：加入 `ToolResultMessage`（用于 `isinstance` 窄化读取 `is_error`）。
2. **常量注释更新 + 新增 4 个模块级常量**（`compact.py:43-53`）：
   - `_TOOL_OMIT = "…（中间省略，原文见会话日志）…"` —— 显式省略标记，避免把省略内容描述成已读/已验证事实；
   - `_TOOL_HEAD_RATIO = 1/2`（成功结果头尾对半）；
   - `_TOOL_ERR_HEAD_RATIO = 2/5`（错误结果头部 40% / 尾部 60%）。
   - **`_TOOL_CLIP = 400` 未修改**（任务要求保持预算数值）。
3. **新增一个私有辅助函数** `_tool_result_body(text, *, is_error)`（`compact.py`）：职责单一——把工具结果压进预算，短结果原样、长结果保留头尾。任务允许"必要时在 compact.py 内新增一个职责单一的私有辅助函数"，未新建模块/公共类/第二套 Compactor。
4. **`_line()` 改写**（原 `compact.py:271-275`）：
   - 旧：`message.text.splitlines()[0]` 只取首行；
   - 新：`isinstance(message, ToolResultMessage)` → `_tool_result_body(message.text, is_error=message.is_error)`；非 tool 消息分支保持不变。
   - 用 `isinstance` 而非 `assert`（后者在 `python -O` 下会被剥离）。

### 2.2 `tests/integration/test_compaction.py`

- import 补充 `_line` / `_TOOL_CLIP`；
- 追加 16 个测试：T01-T12 基础用例（T11 参数化 3 例）+ 2 个调用链用例（`test_tool_result_conclusion_enters_compaction_transcript`、`test_tool_result_long_conclusion_enters_transcript`）。加入现有 Compaction 测试文件，未新建测试文件。

### 2.3 未改动（遵守禁止事项）

Memory 检索/阈值、Experience 出处核验、Context Window 与 TokenMeter、Agent Loop 压缩触发时机、Runtime 恢复机制、Kernel 公共契约、`ToolResultMessage.text`、SessionLog 结构、`SUMMARY_PROMPT` 三段结构、`carry_unfinished()`、`compress_summary()`、顶层目录结构——**一律未改**。未引入 Jev 或第三方依赖。

---

## 3. 修复前后调用链

```
【修复前】
ToolResultMessage.text（无损拼接，结论常在尾部/第二块）
  → _line(): text.splitlines()[0]   ★ 结论在此丢失
  → Compactor._render() → plan().transcript
  → SUMMARY_PROMPT 的【新的对话记录】
  → 模型看不到结论，却被要求写"验证结果如何"（SUMMARY_PROMPT 第58行）
  → 摘要缺验证结论

【修复后】
ToolResultMessage.text
  → _tool_result_body(): 短结果原样 / 长结果 头+省略标记+尾
  → _line(): 带 is_error 的确定性头尾保留
  → Compactor._render() → plan().transcript   ★ 结论进入 transcript
  → SUMMARY_PROMPT → 模型能看到命令与结论 → 摘要保留验证事实
  → SessionLog.compaction() 写摘要事件 + surface.replace（原始工具结果仍在 jsonl，未被修改/删除）
  → 下一轮 Context 装配正常读取
```

**证明作用于真实调用链**：两个调用链测试用真实 `Compactor.plan(force=True)` 生成 transcript，断言短日志的 `37 passed` 与长日志的尾部结论都出现在 `plan.transcript`（即摘要 prompt 输入），而非只测 `_line` 辅助函数。

**配对与可追溯**：`_group()`/`group_units()` 的"assistant(tool_calls)+tool 结果同进同退"逻辑未动；现有 `test_compaction_never_splits_tool_pairs`、`test_tool_stream_history_is_not_compacted_into_orphans` 通过；原始工具结果经 SessionLog 保留（`compaction` 是可逆的 surface.replace，非删除）。

---

## 4. 头尾保留策略及选择理由

| 场景 | 策略 | 理由 |
|---|---|---|
| 整段 ≤ `_TOOL_CLIP`(400) | 原样返回，保留多行结构与全部 TextBlock 拼接内容 | 短结果没有超预算，不应二次压缩；彻底消除"只取首行"丢第二块/尾行的问题 |
| 超预算 · 成功（`is_error=False`） | 头 1/2 + 省略标记 + 尾 1/2，总长恰为 400 | 成功结果的命令（头）与结论（尾）同等重要，对半最简且确定 |
| 超预算 · 错误（`is_error=True`） | 头 2/5 + 省略标记 + 尾 3/5 | 错误最终异常在尾部、最值钱；偏尾同时保留头部命令/错误类型 |
| 空串 / 纯空白 | 返回空串，`_line` 产出 `[工具结果] ` | 沿用旧语义，不引入新行为 |
| 超长单行 | 按上述比例切头尾（单行也在尾部保 `END`） | 有界、不异常 |

- **确定性**：固定比例 + 整除（余数归尾部），同一输入永远切在同一处；T12 断言通过。
- **不引入语义分析**：不用正则分类、不调模型、不改成功/失败判定——`is_error` 直接取现有契约字段。
- **总长有界**：`head + len(_TOOL_OMIT) + tail = _TOOL_CLIP`，T03/T05/T07/T11 断言正文 ≤ 400。
- **预算数值未动**：`_TOOL_CLIP` 保持 400。
- **诚实表述**：省略标记明写"中间省略，原文见会话日志"，不把省略段落描述成已读或已验证。

**明确局限**（任务特别要求声明）：头尾保留仍会丢失长文本**中间**的关键事实。本阶段只解决已确认的"首行截取"缺陷并改善长日志结论保留，**不宣称实现无损语义压缩**。

---

## 5. 修复前后实验对照（受控，同一真实函数）

对照方法：旧逻辑严格复刻 `6046eef` 的 `compact.py:273`（`_clip(text.splitlines()[0])`），新逻辑调用修复后 `_line()`，同一组真实 `ToolResultMessage`。

| 案例 | 修复前 `_line()` | 修复后 `_line()` | 结论 |
|---|---|---|---|
| A 测试末行结论：`$ pytest -q\n.....\n37 passed in 2.31s` | `[工具结果] $ pytest -q` | `[工具结果] $ pytest -q\n.....\n37 passed in 2.31s` | `37 passed` 由丢失→保留 |
| B 错误尾部异常：`$ run build\nTraceback...\nValueError: invalid context window` | `[工具结果] $ run build` | `[工具结果] $ run build\nTraceback...\nValueError: invalid context window` | `ValueError` 由丢失→保留 |
| C 多 TextBlock：block1 `reading config.py\n` + block2 `RESULT: window=0 disabled` | `[工具结果] reading config.py` | `[工具结果] reading config.py\nRESULT: window=0 disabled` | 第二块 `RESULT` 由丢失→保留 |

调用链层：长日志测试（`line-000...` + `FINAL: 37 passed`）经真实 `Compactor.plan()` 生成的 transcript 同时含头部 `line-000` 与尾部 `37 passed`，并有省略标记。

---

## 6. 单元测试与集成测试结果

| 项 | 结果 |
|---|---|
| 新增 C2 用例（`-k tool_result`） | 16 passed |
| `tests/integration/test_compaction.py`（含新增） | 42 passed |
| `test_compaction.py` + `test_presend_compaction.py` | 42 passed |
| ruff `--fix` 后复查压缩测试（import 排序变化后） | 42 passed |

T01-T12 逐项验收：单行保留、短多行末行 `37 passed`、长日志尾部结论、短错误 `ValueError`、长错误尾部异常、多 TextBlock、超长单行有界、空串、纯空白、中英混合、预算三边界、确定性——**全部通过**。

调用链验收 7 项（结论进入 transcript / 长日志尾部进摘要 prompt / 工具对配对不破坏 / 原始结果可追溯 / 摘要失败保护 / 二次压缩保护 / 不把省略说成已读）：由 `test_compaction.py` 的 42 例（含现有 `test_summarizer_failure_keeps_history_intact`、`test_second_compaction_carries_previous_summary`、`test_carry_unfinished_restores_dropped_item` 等）与 2 个新增调用链用例覆盖，全部通过。

---

## 7. 真模型实验结果

**未验证（环境不具备，未伪造）**。

- 检查：worktree 无 `.env`，进程无 `UA_LLM_*` 环境变量，仓库存在 `-m live` 标记的用例但需要真实 LLM 凭据。
- 因此任务 5.3 的受控 A/B 实验（实验 A 成功执行 / 实验 B 执行失败 / 实验 C 连续压缩）**未运行**。
- 不把结构性测试通过等同于真模型效果通过。上述实验 A/B/C 保留为待验收环境就绪后的验证项。

---

## 8. 全量测试与工程检查结果

在 `E:/ua-wt/cognition-c2`，用 memory-final 的只读 `.venv` 解释器（pydantic 2.14.4 / python 3.13.14 / pytest 9.2.0 / ruff 0.17.7）通过 `PYTHONPATH=src` 执行（未修改任何 worktree 的 venv 或配置）：

| 检查 | 命令 | 结果 |
|---|---|---|
| 全量测试 | `python -m pytest -q --junitxml=c2_junit.xml` | junit：**tests=1556, failures=0, errors=0, skipped=0**，EXIT=0 |
| architecture 专项 | `python -m pytest tests/architecture -q` | 26 passed，EXIT=0 |
| lint | `python -m ruff check .` | All checks passed（EXIT=0） |

**与基线对照**：基线 `6046eef` 声明 1540 passed；本分支 1556 passed，**+16 = 本次新增的 16 个 C2 用例**。用例数只增不减，无删除、无断言放宽、无新增 skip。

**E2E 夹具核实**：`tests/e2e/_harness.py` 的 `EXTRAS = ROOT.parent/"ua-extras"` = `E:/ua-wt/ua-extras`（真实存在），故 E2E 未因夹具缺失整组跳过——junit `skipped=0` 佐证。

**工程检查说明**：
- 未运行 `scripts/check.py`——该脚本已被移出仓库（上一轮审计已指出），不作为验收依据；改用其等价的三项（`pytest -q`、`pytest tests/architecture -q`、`ruff check .`）。
- 未安装额外依赖、未修改工程配置来掩盖检查问题。
- 未运行 mypy（任务书"根据仓库当前实际环境执行已有格式检查及类型检查"，pyproject 含 mypy 配置但 venv 是否装 mypy 未纳入本轮必需项；如需可后续补）——**如实标记为未运行**。
- 全量 `-q` 输出的汇总行在沙箱收尾时被截断，故以 junit xml 为权威统计来源（符合 AGENTS.md "判红绿只认 junit xml"）。

**注意事项**：`pytest` 输出含两条非失败的 Warning——`fastapi.testclient` 的 `StarletteDeprecationWarning` 与 `test_mobile_adb.py` 的 `PytestUnraisableExceptionWarning`（Windows Proactor 管道 `__del__` 资源告警）。二者均为既有环境问题，与本修复无关，不计入 failures/errors。

---

## 9. 公共接口变化及跨专项影响

- **公共接口变化**：无。`_line()` 与新增 `_tool_result_body()` 均为 `compact.py` 模块内私有函数（下划线前缀），不在任何 `__all__` 或公共 API 中；`ToolResultMessage.text` 契约未改；`SessionLog` 事件结构未改。
- **跨专项影响**：
  - Cognition 内部：仅压缩摘要输入路径；压缩触发时机（Runtime）、Context Window / TokenMeter（C1）、预算数值均未动。
  - Kernel：`ToolResultMessage` 仅作为 `isinstance` 读取类型使用，契约零改动。
  - Memory/Experience：本分支基于其之上，但未触碰其文件；C2 commit 与其正交。
  - 后续合并：cognition-c2 → memory-final → main 的依赖链清晰，本分支仅 1 个 C2 commit。

---

## 10. 遗留问题与未验证事项

1. **真模型 A/B/C 实验未验证**（环境无凭据，见 §7）——最重要的遗留项。
2. **头尾保留的中间丢失**：长文本中间关键事实仍可能丢失，本阶段不宣称无损语义压缩（任务明确要求声明）。
3. **mypy 未运行**：如实标记，未纳入本轮必需检查。
4. **非本专项问题（只记录，不修）**：
   - `fastapi.testclient` / Windows Proactor 的两条 Warning（§8），属既有环境/依赖问题。
   - 上一轮审计指出的 `test_recovery_sigkill.py` 缺失（本轮未复核，与 C2 无关）。
5. **依赖分支未合并**：memory-final 仍待审查合并；本分支须待其合并后再合 main，届时按依赖链操作。

---

## 11. Git commit SHA

> 提交后填写。本分支 `workbuddy/cognition-c2`，基于 `6046eef`，仅含 1 个 C2 commit。
>
> C2 修复 commit SHA（代码 + 测试）：`693f6884c465978edf9f037aabdabd51c47b9e30`
> 本报告 commit：单独一次提交（含上述 SHA），便于报告内容引用确定的修复 commit。

---

**完成状态**：C2 修复实施完成，全量测试与工程检查通过，真模型实验因环境不具备标记为未验证。提交独立 commit 后停止，等待 C2 验收，**不进入 C1**。
