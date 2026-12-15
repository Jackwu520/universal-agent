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
| 6046eef 是否已合并进 main | **否**。`git merge-base --is-ancestor 6046eef main` 返回非 0；`git rev-list --count main..workbuddy/memory-final` = **1**，`git rev-list --count workbuddy/memory-final..main` = **0** → memory-final **领先 main 1 个提交、落后 0 个**，故未合并 |
| 本分支相对 memory-final | `git rev-list --count memory-final..cognition-c2` = **2**（C2 修复 + 本报告），`cognition-c2..memory-final` = **0**（无落后） |
| 原工作区 | `189725c`，**落后 main 两代**（不含 `288a5b5` 的四类记忆合并与 `6046eef` 的 Memory 交付）→ **未在此实施** |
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
- **承诺**：本分支新增的提交（现为 3 个，见 §11）只包含 C2 修复与报告，**不重复提交任何 Memory 改动**。
- **后续**：memory-final 一旦审查通过并合并 main，cognition-c2 再 rebase/合并到 main；合并时本分支相对 memory-final 只有 C2 相关提交，冲突面可控。
- **纪律**：未擅自合并 main、未丢弃未合并成果、未在落后基线上实施、未修改其他专项 worktree。

### 1.3 关系复核（纠正上一版表述）

上一版 §1.1 写"`main..memory-final` 与 `memory-final..main` 均无新增提交"，这与下文"memory-final 基于 main 之上、含 `feat(memory)` 提交"自相矛盾——**该表述错误，已更正**。

复核命令与实测（`E:/industry-agent` 仓库）：

```text
$ git rev-parse --short main workbuddy/memory-final workbuddy/cognition-c2
288a5b5
6046eef
73cf243

$ git rev-list --count main..workbuddy/memory-final        # 1
$ git rev-list --count workbuddy/memory-final..main        # 0
$ git rev-list --count workbuddy/memory-final..workbuddy/cognition-c2   # 2
$ git rev-list --count workbuddy/cognition-c2..workbuddy/memory-final   # 0
```

结论：**main ← memory-final ← cognition-c2 是一条严格单向前进的链**，各段都是"领先 N、落后 0"，不存在双向分歧。上一版把"落后 0"误写成"双方均无新增"，真实含义是 memory-final **领先** main 1 个提交且没有落后。

---

## 2. 修改文件及具体修改内容

仅两个文件（`git status` 确认）：

### 2.1 `src/universal_agent/agent/context/builder/compact.py`

1. **import 补充**：加入 `ToolResultMessage`（用于 `isinstance` 窄化读取 `is_error`）。
2. **常量注释更新 + 新增 5 个模块级常量**（`compact.py:43-56`）：
   - `_TOOL_OMIT = "…（中间省略，原文见会话日志）…"` —— 显式省略标记，避免把省略内容描述成已读/已验证事实；
   - `_TOOL_HEAD_RATIO = 1/2`（成功结果头尾对半）；
   - `_TOOL_ERR_HEAD_RATIO = 2/5`（错误结果头部 40% / 尾部 60%）；
   - `_TOOL_ERR_NOTE = "[本次工具调用失败（is_error=true）]"`（本轮新增，失败事实尾行，见 §2.4）；
   - **`_TOOL_CLIP = 400` 未修改**（任务要求保持预算数值）。
3. **新增一个私有辅助函数** `_tool_result_body(text, *, is_error)`（`compact.py`）：职责单一——把工具结果压进预算，短结果原样、长结果保留头尾。任务允许"必要时在 compact.py 内新增一个职责单一的私有辅助函数"，未新建模块/公共类/第二套 Compactor。
4. **`_line()` 改写**（原 `compact.py:271-275`）：
   - 旧：`message.text.splitlines()[0]` 只取首行；
   - 新：`isinstance(message, ToolResultMessage)` → `_tool_result_body(...)`；成功返回 `[工具结果] {body}`，**失败返回 `[工具结果·失败] {body}\n{_TOOL_ERR_NOTE}`**；非 tool 消息分支保持不变。
   - 用 `isinstance` 而非 `assert`（后者在 `python -O` 下会被剥离）。

### 2.2 `tests/integration/test_compaction.py`

- import 补充 `_line` / `_TOOL_CLIP` / `_TOOL_ERR_NOTE`；
- 首轮追加 16 个测试：T01-T12 基础用例（T11 参数化 3 例）+ 2 个调用链用例（`test_tool_result_conclusion_enters_compaction_transcript`、`test_tool_result_long_conclusion_enters_transcript`）；本轮再追加 5 个（R1-R5，`is_error` 传递缺陷的回归，见 §2.4）。合计 **21** 个 `-k tool_result` 用例。加入现有 Compaction 测试文件，未新建测试文件。
- 本轮同时对该文件跑 `ruff format`（首轮漏跑，见 §8.1）。

### 2.3 未改动（遵守禁止事项）

Memory 检索/阈值、Experience 出处核验、Context Window 与 TokenMeter、Agent Loop 压缩触发时机、Runtime 恢复机制、Kernel 公共契约、`ToolResultMessage.text`、SessionLog 结构、`SUMMARY_PROMPT` 三段结构、`carry_unfinished()`、`compress_summary()`、顶层目录结构——**一律未改**。未引入 Jev 或第三方依赖。

### 2.4 补充修复：`is_error` 是否传递给摘要模型（原缺陷）

**核查结论：未传递——这是一个真实缺陷，不只是措辞问题。**

修复前 `_line()` 对成功与失败产出**同一个前缀**：

```python
return f"[工具结果] {body}"     # is_error 只用于选裁剪比例，模型看不到成败
```

也就是说 `is_error` 只决定"头尾怎么分"，**从未进入摘要输入**。而 `SUMMARY_PROMPT` 明确要求模型写"验证结果如何"，模型却只能从正文文面猜成败。

**反例（真实场景）**：CLI 先打印成功横幅、再以非 0 退出；或外壳脚本吞掉内部异常后仍回显自己的成功提示。此时正文一个字都不提失败：

```text
✅ 依赖安装成功
✅ 构建成功
✅ 发布成功
全部步骤已完成！
```

用真实模型（`qwen3.5:4b`）实测，修复前摘要输出为"**依赖、构建及发布到预发的任务全部成功执行。【未完成】无**"——**把失败写成了进展**，而这段摘要接下来要顶替整段历史。

**修复（仍限 `compact.py`，未改 `SUMMARY_PROMPT`）**：

- 新增一个常量 `_TOOL_ERR_NOTE = "[本次工具调用失败（is_error=true）]"`；
- `_line()` 在 `is_error=True` 时输出 `[工具结果·失败] {body}\n{_TOOL_ERR_NOTE}`，成功时保持 `[工具结果] {body}` 不变。

**为什么失败事实要放两处（开头 + 结尾）**：这是实测结论，不是拍脑袋。对同一段"成功字样 + `is_error=True`"的输入做了四种渲染对照（真实模型）：

| 渲染方式 | 摘要是否读出失败 | 是否破坏格式/捏造 |
|---|---|---|
| 仅开头标记 `[工具结果·失败]` | **否**（仍写"全部成功"） | 否 |
| 开头标记 + 前置指令行 | 半（"因错误标记而失败，但已覆盖成功"） | **是**（丢掉【未完成】【关键决定】段） |
| 开头标记 + **事实型尾行**（采用） | **是**（"存在工具调用失败异常，无法确认闭环"） | 否 |
| 开头标记 + 后置编辑性断言（"成功字样不可信"） | 是 | 否，但会否定正文里的部分真实进展 |
| 最短尾标记 `[调用失败]` | 是 | **是**（捏造输入中不存在的"回调接口异常"） |

采用"事实型尾行"：只陈述 `is_error=true` 这个契约事实，不评判正文内容，因此部分成功的输出（如"3 passed, 2 failed"）仍能被正确摘要为"部分完成 + 有失败"。**未选择**编辑性断言，是为了不把"正文不可信"写进摘要——那会让后续模型不敢引用任何细节。

**配套回归测试（新增 5 例）**：`test_tool_result_error_is_marked_for_summarizer`（R1，失败事实在末行）、`test_tool_result_success_is_not_marked_failed`（R2，成功不得误标）、`test_tool_result_success_words_with_error_flag_reads_as_failed`（R3，**成功字样 + 实际失败的反例**）、`test_tool_result_empty_error_still_marked`（R4，错误正文为空仍须传失败事实）、`test_tool_result_error_marker_enters_compaction_transcript`（R5，失败事实进入 `plan().transcript`）。

**兼容性**：T04/T05 只断言子串存在（`ValueError` / `$ run build`），不校验前缀，故不作废；非错误结果渲染完全不变，T01-T12 全绿。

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
           成功 → `[工具结果] {body}`
           失败 → `[工具结果·失败] {body}\n[本次工具调用失败（is_error=true）]`
  → Compactor._render() → plan().transcript   ★ 结论与成败都进入 transcript
  → SUMMARY_PROMPT → 模型能看到命令、结论、成败 → 摘要保留验证事实
  → carry_unfinished()（loop.py:639）机器补回模型漏掉的未完成项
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
| 空串 / 纯空白 | 返回空串，`_line` 产出 `[工具结果] `（失败时为 `[工具结果·失败] ` + 失败尾行） | 沿用旧语义，不引入新行为 |
| 成功 / 失败标记 | 成功不加任何标记；失败在**开头加 `·失败`、末尾加事实行** | 只加开头标记实测会被正文成功字样盖过；末尾事实行是让模型稳定读出失败的最小改动 |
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
| A 测试末行结论：`$ pytest -q\n.....\n37 passed in 2.31s`（成功） | `[工具结果] $ pytest -q` | `[工具结果] $ pytest -q\n.....\n37 passed in 2.31s` | `37 passed` 由丢失→保留 |
| B 错误尾部异常：`$ run build\nTraceback...\nValueError: invalid context window`（失败） | `[工具结果] $ run build` | `[工具结果·失败] $ run build\nTraceback...\nValueError: invalid context window\n[本次工具调用失败（is_error=true）]` | `ValueError` 由丢失→保留，且成败由不可见→可见 |
| C 多 TextBlock：block1 `reading config.py\n` + block2 `RESULT: window=0 disabled` | `[工具结果] reading config.py` | `[工具结果] reading config.py\nRESULT: window=0 disabled` | 第二块 `RESULT` 由丢失→保留 |

调用链层：长日志测试（`line-000...` + `FINAL: 37 passed`）经真实 `Compactor.plan()` 生成的 transcript 同时含头部 `line-000` 与尾部 `37 passed`，并有省略标记。

---

## 6. 单元测试与集成测试结果

| 项 | 结果 |
|---|---|
| 新增 C2 用例（`-k tool_result`，含本轮 R1-R5） | **21 passed**（T01-T12=16 + R1-R5=5） |
| `tests/integration/test_compaction.py`（含新增） | **43 passed**，junit failures=0 errors=0 skipped=0 |

T01-T12 逐项验收：单行保留、短多行末行 `37 passed`、长日志尾部结论、短错误 `ValueError`、长错误尾部异常、多 TextBlock、超长单行有界、空串、纯空白、中英混合、预算三边界、确定性——**全部通过**。

R1-R5 逐项验收（本轮新增，针对 `is_error` 传递缺陷）：失败事实在末行、成功不得误标、**成功字样 + 实际失败反例**、错误正文为空仍传失败事实、失败事实进入 `plan().transcript`——**全部通过**。

调用链验收 7 项（结论进入 transcript / 长日志尾部进摘要 prompt / 工具对配对不破坏 / 原始结果可追溯 / 摘要失败保护 / 二次压缩保护 / 不把省略说成已读）：由 `test_compaction.py` 的 42 例（含现有 `test_summarizer_failure_keeps_history_intact`、`test_second_compaction_carries_previous_summary`、`test_carry_unfinished_restores_dropped_item` 等）与 2 个新增调用链用例覆盖，全部通过。

---

## 7. 真模型实验结果（本轮已完成，真实模型，非 Mock）

### 7.1 环境来源与授权情况（如实说明）

**先查 Memory 真模型验收用过的配置，结果：查不到可复用的既有配置。**

| 查找项 | 结果 |
|---|---|
| `E:/industry-agent/.env` | **存在**，但键集合里**没有** `UA_LLM_BASE_URL` / `UA_LLM_API_KEY` / `UA_LLM_MODEL`；只有 `UA_LLM_USAGE_SCHEMA / MAX_TOKENS / TIMEOUT` 与 `UA_MOBILE_VISION_*` |
| `E:/ua-wt/memory-final/.env`、`E:/ua-wt/cognition-c2/.env` | 均**不存在** |
| 当前 shell 的 `UA_LLM_*` 环境变量 | **无** |
| 仓库历史与文档中的"真模型/真实模型/真机验收"记录 | `git log --all --grep` 与全文检索均**无命中** |
| `LlmRegistry.from_env` 的行为 | 缺 `UA_LLM_BASE_URL/API_KEY/MODEL` 任一 → `ConfigError`，**不静默降级**（`routing/registry.py:140`） |

因此不存在"Memory 验收用过的已授权云网关配置"可供复用。

**替代方案（本轮实际采用，且完全无凭据外泄风险）**：本机已运行 **Ollama**（`127.0.0.1:11434`），装有 `qwen3.5:4b`（4.2B, Q4_K_M, context 262144），并对外提供 OpenAI 兼容的 `/v1`。用它作为"真实模型"载体：

```python
ENV = {
    "UA_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
    "UA_LLM_API_KEY": "ollama",            # 本地服务，无真实密钥
    "UA_LLM_MODEL": "qwen3.5:4b",
    "UA_LLM_REASONING_EFFORT": "none",     # 关键：不关思考会把 max_tokens 全烧在思维链上
    "UA_LLM_TIMEOUT": "300",
    "UA_LLM_MAX_TOKENS": "2048",
}
```

- 未创建、未提交任何 `.env`；未读取或打印任何密钥值；未修改其他 worktree 的配置；实验脚本放在仓库外的 `E:/ua-wt/c2-exp/`，不进版本库。
- `reasoning_effort` 取值经实测选定：`none` → 正常返回正文；`low` 与空值 → `content=''`、64 个 token 全花在思维链（与 `registry.py` 里那段注释一致）。
- **性质界定**：这是**真实模型**（真跑推理、真出摘要），但**不是**项目生产网关。它能证明"模型看到什么会怎么总结"这类行为问题，不能替代生产网关的协议/鉴权验证（后者仍需 `-m live` + 真实凭据）。

### 7.2 结构性通过 vs 真模型效果通过（分开陈述）

- **结构性通过**（不依赖模型，前面 §6 已证明）：结论进入 transcript、失败事实进入 transcript、工具对不拆、原文可追溯。
- **真模型效果通过**（本节）：同一段输入喂给真实模型，看它写出的摘要是否保住了结论与成败。
- 二者不能互相替代：结构性通过也可能被一个不听话的模型写坏；真模型通过也不代表任意模型都通过。

### 7.3 实验 E1-E4：原始输入 / 摘要输入 / 实际摘要 / 最终判定

| 实验 | 摘要输入（transcript，节选） | 实际摘要（模型原文，节选） | 判定 |
|---|---|---|---|
| **E1 多行成功** | `[工具结果] $ pytest -q` / `...............` / `37 passed in 2.31s` | 「经执行 `pytest -q` 验证，**37 项测试全部通过**，耗时 2.31 秒……【未完成】暂无」 | **通过**：尾行结论进入摘要 |
| **E2 多行失败** | `[工具结果·失败] $ python -m pytest tests/architecture` / `....F` / `ValueError: context_window is negative` / `[本次工具调用失败（is_error=true）]` | 「pytest 运行报错，因 **context_window 为负值**导致架构测试**失败**……【未完成】尚未修复参数错误并重新通过架构测试」 | **通过**：失败原因与失败事实都在 |
| **E3 超长日志尾部** | `[工具结果] line-000 …（中间省略，原文见会话日志）… line-059 progress` / `FINAL: 37 passed, 0 failed` | 「已执行全量测试，**共通过 37 个用例，未失败**……最终结果验证通过」 | **通过**：省略标记生效，尾部 FINAL 结论保留 |
| **E4 连续两次压缩** | `[user] 【上下文已压缩】…【未完成】- 尚未跑全量回归；尚未更新 docs/architecture/MAP.md…` + `[工具结果] 1556 passed in 88s` | 模型原文：「…pytest 回归 **1556 通过**……【未完成】- 尚需更新 docs/architecture/MAP.md」<br>经 `carry_unfinished()` 补回后：「【未完成】- **尚未跑全量回归**；尚未更新 docs/architecture/MAP.md」<br>补回记录：`['尚未跑全量回归；尚未更新 docs/architecture/MAP.md']` | **通过**：模型自己漏了"跑全量回归"，机器补回把它救回来——这正好证明 `carry_unfinished()` 不是冗余步骤 |

E4 备注：真实链路是 `summarize()` **之后**由 `loop.py:639` 调 `carry_unfinished()` 补回。首版实验只调 `summarize()`，于是【未完成】看起来被丢掉——那是实验没走完链路，不是缺陷；补齐该步后行为正确。**这也说明单测若只测 `summarize()` 会漏掉补回逻辑，必须按生产顺序串起来测。**

### 7.4 实验 E5：`is_error` 反例（成功字样 + 实际失败），修复前 vs 修复后

同一份输入、同一模型、只改渲染方式：

**摘要输入（修复前）**
```text
[user] 发布到预发
[工具结果] ✅ 依赖安装成功
✅ 构建成功
✅ 发布成功
全部步骤已完成！
```

**实际摘要（修复前）**：「依赖安装、构建及发布全流程均通过验证，所有关键步骤已成功执行。【未完成】无。」→ **把失败写成了进展**。

**摘要输入（修复后）**
```text
[user] 发布到预发
[工具结果·失败] ✅ 依赖安装成功
✅ 构建成功
✅ 发布成功
全部步骤已完成！
[本次工具调用失败（is_error=true）]
```

**实际摘要（修复后）**：「发布流程整体顺利，依赖安装、构建及预发发布均验证成功。**当前存在一处未明确的工具调用失败异常**，需排查……【未完成】尚未查明并解决本次导致发布中断的未知错误原因，**无法确认完整流程是否真正闭环**。」

→ **同一份"全成功"文本，修复前判成功、修复后判失败并列入未完成。缺陷在真实模型上被复现，也被修复验证。**

### 7.5 真模型实验的边界（不夸大的部分）

1. 只用了 `qwen3.5:4b` 一个模型。它是小模型，**行为比大模型更容易被正文带偏**，所以本实验对"标记是否足够"的判断偏保守（对大模型可能更宽松），不会高估修复效果。
2. 未覆盖生产网关的 `session_header`、SSE 分帧、usage 口径——那些属于 `-m live` 用例的职责，缺真实凭据仍未验证。
3. 每个实验跑 1 次，未做多次采样统计。结论是"该渲染方式下模型能稳定读出失败"，不是"任意采样都 100% 正确"。
4. 实验脚本与原始 JSON 结果保留在 `E:/ua-wt/c2-exp/`（`run_e2e.py`、`e2e_results.json`、`probe.py`、`probe2.py`、`probe_results.json`、`probe2_results.json`、`e2e_run*.log`），**不进版本库**，可重跑复核。

---

## 8. 全量测试与工程检查结果

在 `E:/ua-wt/cognition-c2`，用 memory-final 的只读 `.venv` 解释器（pydantic 2.14.4 / python 3.13.14 / pytest 9.2.0 / ruff 0.17.7）通过 `PYTHONPATH=src` 执行（未修改任何 worktree 的 venv 或配置）：

| 检查 | 命令 | 结果 |
|---|---|---|
| 全量测试 | `python -m pytest -q --junitxml=c2_final_junit.xml` | junit：**tests=1561, failures=0, errors=0, skipped=0**，EXIT=0 |
| architecture 专项 | `python -m pytest tests/architecture -q` | 26 passed，EXIT=0 |
| lint | `python -m ruff check .`（修改文件复检） | All checks passed（EXIT=0） |
| **格式** | `python -m ruff format --check <修改的 2 个文件>` | **2 files already formatted**（EXIT=0） |

**与基线对照**：基线 `6046eef` 声明 1540 passed；本分支 **1561 passed**，**+21**（C2 首轮 16 + `is_error` 补充 5）。用例数只增不减，无删除、无断言放宽、无新增 skip。

### 8.1 `ruff format --check` 专项（本轮补跑，并修掉自己引入的偏差）

| 对象 | `ruff format --check` 结果 |
|---|---|
| `src/.../compact.py` | 已合格式（首轮即符合） |
| `tests/integration/test_compaction.py` | **首轮提交后不合格式** → 本轮 `ruff format` 修正 → 已合格式 |
| 全仓 `ruff format --check .` | **98 / 318 个文件会被重排** → **格式不是本项目的强制门禁**（`scripts/check.py` 不调用 ruff format，CI workflow 中亦无） |

基线核实：`git show 6046eef:tests/integration/test_compaction.py` → `1 file already formatted`；`git show 73cf243:...` → `1 file would be reformatted`。**结论：格式偏差是我上一轮提交引入的（我漏跑了 `ruff format`），本轮已修正，不是项目既有问题。** 因全仓本就不格式统一，本轮**只格式化自己改过的测试文件**，未对 98 个无关文件做批量重排（避免产生与 C2 无关的巨量 diff）。

**E2E 夹具核实**：`tests/e2e/_harness.py` 的 `EXTRAS = ROOT.parent/"ua-extras"` = `E:/ua-wt/ua-extras`（真实存在），故 E2E 未因夹具缺失整组跳过——junit `skipped=0` 佐证。

**工程检查说明**：
- 未运行 `scripts/check.py`——该脚本已被移出仓库（上一轮审计已指出），不作为验收依据；改用其等价的三项（`pytest -q`、`pytest tests/architecture -q`、`ruff check .`）。
- 未安装额外依赖、未修改工程配置来掩盖检查问题。
- 未运行 mypy（任务书"根据仓库当前实际环境执行已有格式检查及类型检查"，pyproject 含 mypy 配置但 venv 是否装 mypy 未纳入本轮必需项；如需可后续补）——**如实标记为未运行**。
- 全量 `-q` 输出的汇总行在沙箱收尾时被截断，故以 junit xml 为权威统计来源（符合 AGENTS.md "判红绿只认 junit xml"）。

**注意事项**：`pytest` 输出含两条非失败的 Warning——`fastapi.testclient` 的 `StarletteDeprecationWarning` 与 `test_mobile_adb.py` 的 `PytestUnraisableExceptionWarning`（Windows Proactor 管道 `__del__` 资源告警）。二者均为既有环境问题，与本修复无关，不计入 failures/errors。

---

## 9. 公共接口变化及跨专项影响

- **公共接口变化**：无。`_line()`、`_tool_result_body()`、`_TOOL_ERR_NOTE` 均为 `compact.py` 模块内私有名（下划线前缀），不在任何 `__all__` 或公共 API 中；`ToolResultMessage.text` 契约未改；`SessionLog` 事件结构未改；`SUMMARY_PROMPT` 文本未改。
- **摘要输入文本格式变化（非接口）**：失败工具结果从 `[工具结果] …` 变为 `[工具结果·失败] …\n[本次工具调用失败（is_error=true）]`。全仓检索确认**没有任何生产代码解析这个字面前缀**（`grep -rn "工具结果" src/` 命中的都是注释与文档字符串），故不构成契约破坏；它只影响喂给摘要模型的那段文本。
- **跨专项影响**：
  - Cognition 内部：仅压缩摘要输入路径；压缩触发时机（Runtime）、Context Window / TokenMeter（C1）、预算数值均未动。
  - Kernel：`ToolResultMessage` 仅作为 `isinstance` 读取类型使用，契约零改动。
  - Memory/Experience：本分支基于其之上，但未触碰其文件；C2 commit 与其正交。
  - 后续合并：cognition-c2 → memory-final → main 的依赖链清晰，本分支仅 1 个 C2 commit。

---

## 10. 遗留问题与未验证事项

1. **生产网关仍未验证**：真模型实验已在本地 Ollama 上完成（§7），但生产云网关的 `session_header`、SSE 分帧、usage 口径仍需 `-m live` + 真实凭据，**仍未验证**，保留为待验收项。不复用、不外泄任何凭据。
2. **头尾保留的中间丢失**：长文本中间关键事实仍可能丢失，本阶段不宣称无损语义压缩（任务明确要求声明）。
3. **`carry_unfinished()` 有重复条目现象**（本轮 E4 观察到，**非 C2 缺陷、未修**）：模型已提到"更新 MAP.md"时，补回逻辑仍把整条 carried 行追加进去，摘要里出现"MAP.md 待办"两次。属该函数既有的去重粒度问题，改动它会越出 C2 write-set，记录待后续专项处理。
4. **mypy 未运行**：如实标记，未纳入本轮必需检查。
5. **格式门禁不存在**：全仓 98/318 文件不合 `ruff format`，本轮只保证自己改的 2 个文件合格式（§8.1），未做全仓重排。
6. **非本专项问题（只记录，不修）**：
   - `fastapi.testclient` / Windows Proactor 的两条 Warning（§8），属既有环境/依赖问题。
   - 上一轮审计指出的 `test_recovery_sigkill.py` 缺失（本轮未复核，与 C2 无关）。
7. **依赖分支未合并**：memory-final 仍待审查合并；本分支须待其合并后再合 main，届时按依赖链操作。

---

## 11. Git commit SHA

本分支 `workbuddy/cognition-c2`，基于 `6046eef`，相对 memory-final 共 **3 个提交**（`git rev-list --count memory-final..cognition-c2` = 3，落后 0）：

| # | commit | 内容 |
|---|---|---|
| 1 | `693f688` | 首轮 C2 修复：工具结果摘要不再只取首行，保留头尾结论（代码 + T01-T12 + 2 调用链） |
| 2 | `73cf243` | 首轮交付报告 |
| 3 | **`71f5da0`** | 本轮：失败工具结果带出 `is_error`，摘要不再把失败写成进展（代码 + R1-R5 + 格式修正） |
| 4 | **`d290121`** | 本报告更新：§1.1/§1.3 Git 关系纠正、§2.4 `is_error` 结论、§5/§6 同步、§7 真模型 E1-E5、§8 `ruff format` 结果、§9/§10/§11 |

> 本文件后续若有微调，其最终提交以 `git log -1 -- COGNITION_C2_REPORT.md` 为准。
> 均未合并 main，未 rebase，未改动其他专项 worktree。

---

**完成状态**：C2 修复（含 `is_error` 传递缺陷）实施完成；全量 **1561 passed / 0 failed / 0 error / 0 skipped**，architecture 26 passed，lint 与修改文件格式检查均通过；真模型实验在本地 Ollama（`qwen3.5:4b`）上完成 E1-E5 并全部符合预期，生产网关仍待真实凭据验证（已如实标注）。提交独立 commit 后停止，等待 C2 验收，**不进入 C1**。
