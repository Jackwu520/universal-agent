# AGENTS.md — 本仓库的强制约定（v2.1 · 阶段制统一规范）

> 每个在本仓库动手的 Agent（人或模型）开工前必须读完这一页。违反下列任一条，改动一律打回。
> 配套协议：`E:/ua-extras/docs/development/AGENT_HANDOFF_PROTOCOL.md`（v2.1，双 Agent 阶段制）。
> 文档与状态根目录在仓库外：`E:/ua-extras/`（DEC-005）。仓库内只放代码、配置与这一份规则。
> 本文件自 2026-12-15 起取代旧四专项模式：旧「每任务六份交付物」「16 项任务书」「每提交必跑全量」条款已归档，见 §4、§6。
> 自 2026-12-26 起增加 §10 两项长期开发原则（单一实现收敛 + 增量验证）；开发期验证口径以 §10 为准，正式发布门禁能力保留（§6）。

## 1. 项目是什么

UniversalAgent：统一个人智能体。电脑 / 手机 / 平板 / ESP32-S3 / 智能家居是**同一 Agent 的入口与执行终端**，不是互相独立的 Agent。

当前阶段目标只有一个：**能真正跑起来、能完成任务、能调工具的最小个人智能体**。不要为填满目录而开发。

## 2. 代码地图（改动落点，别放错）

R1 重组后**顶层就是 28 个扁平功能域**（agent/extensions/platform 三分区制已废除；收口清理裁决删除 ServiceContainer 后 platform/ 移除；外加外部编码智能体接入 `agenthub` 与多智能体编排 `orchestration`）：

```
src/universal_agent/
├── kernel/        0  全系统汇点：不变式、错误、ID、时钟、事件总线、Goal/Todo 契约
├── model/         1  模型接入：LLM 路由、Provider、提示词、token 计量
├── security/      2  这一步能不能做：权限档位、审批、敏感特性
├── tool/  config/  3  工具运行时 / 配置（同层禁互依）
├── observability/ 4  副作用与观察：执行、日志、指标
├── memory/  session/  experience/  context/  5-8  记忆 / 会话事实 / 经验 / 上下文装配
├── agent/  skill/  attachment/  orchestration/  9  循环（loop + loop_support）/ 技能 / 附件 / 多智能体编排（任务台账、结算、监督器与看护）
├── task/  subagent/  agenthub/  10  任务（执行轮 task/rounds.py）/ 子智能体 / 外部编码 CLI 接入与群聊
├── scheduler/ 11   event/  heartbeat/  notification/  12   调度 / 事件 / 心跳 / 通知
├── proactive/  world/  integration/  13   主动体系 / 外部世界 / 外部接入
├── mcp/  voice/   14  MCP 协议接入 / 语音交互（ASR/TTS 引擎适配与语音会话编排）
├── interfaces/    15  HTTP / CLI / 桌面入口（api 内含 app + requests + support）
└── bootstrap/     16  组合根：Runtime 装配（application + runtime_support + default_tools）
```

- 依赖方向由 `tests/architecture/test_layering.py` 的 `RANK` / `BACK_EDGES` / `STORE_ACCESS` 机器强制（28 域坐标 + Tarjan 循环检测 + 入口点守卫 + kernel 汇点 + 包遮蔽禁令）
- 导航索引：`E:/ua-extras/docs/architecture/MAP.md`（是什么、在哪）与 `MAP_INDEX.md`（文件→符号行号，脚本生成，见 §8）

**架构红线**：不得新增 `BACK_EDGES` / `STORE_ACCESS` 登记条目（每条必须写明唯一理由且精确匹配）、不得让 kernel 依赖任何域、不得让业务核心依赖 interfaces/bootstrap、不得让 world 子域横向 import、不得让旧分区（agent/*/extensions/platform 子结构）复活、不得留下 `X.py` 与 `X/` 并存的遮蔽。Package ≠ Plugin，不要每个类都包成 Plugin。

## 3. 任务与阶段状态

- 工作以「阶段」（phase）为交付单位；任务编号 `TASK-xxx` 仅用于追踪，不再驱动文档模板。
- 任务状态闭集：`PENDING ASSIGNED RUNNING BLOCKED SUBMITTED REVIEWING REWORK ACCEPTED REJECTED CANCELLED`。
- 实施 Agent 只能报 `SUBMITTED` 或 `BLOCKED`。**只有主 Agent / 项目负责人能设 `ACCEPTED`。** 自称完成不等于完成。
- **阶段状态唯一事实源**：`E:/ua-extras/state/CURRENT.md`（≤ 5 KB；git/junit 字段由 `scripts/eng/state.py sync` 生成，其余字段在 `E:/ua-extras/state/facts.json` 维护）。新会话或上下文压缩后先读它，不再翻历史报告。

## 4. 交付物（阶段制，替代旧「每任务六份」）

每个阶段只交 **1 份阶段报告 + 1 份状态文件 + 1 份机器可读证据清单**：

| 交付物 | 位置 | 内容要求 |
|---|---|---|
| 阶段报告 | `E:/ua-extras/<STAGE>_REPORT.md` | 完成了什么 · 为什么这样设计 · 证据路径 · 未决项 |
| 阶段状态 | `E:/ua-extras/state/CURRENT.md` | 当前分支/提交/已完成/下一步/未决问题，≤ 5 KB |
| 证据清单 | `E:/ua-extras/ua-1/verify/LATEST.json`（或 `<gate 目录>/manifest.json`） | 每条断言的 PASS/FAIL/OBSERVATION + 命令 + junit/结果文件 + 时间戳 |

- 小改动 / 集中修复：1 页阶段简报（模板 `E:/ua-extras/docs/development/templates/STAGE_BRIEF.md`）+ 1 份交付报告即可，不再拆成六份。
- 旧 `TASK.md / DESIGN.md / IMPLEMENTATION.md / TEST_REPORT.md / WALKTHROUGH.md / HANDOFF.md` 六份制仅对 `E:/ua-extras/docs/development/tasks/TASK-002..007` 有效，属历史证据，**不再适用于新工作**。
- **测试口径不变量**：PASS / FAIL / NOT_RUN / BLOCKED 必须分列；不得虚构，**没跑的测试不许写 PASS**。

## 5. 修改纪律

- write-set 之外一律不许改。需要改更多，先向主 Agent / 负责人申请。
- 一个阶段一个分支/worktree，`main` 只接收合并。阶段合并后尽快清理已合并 worktree（`git worktree remove`）；未合并分支与未验收改动保留。
- **不得为了变绿而放宽断言、删测试、加 skip**。用例数只能增不能减。
- 不得 `--no-verify` 跳过钩子；不得用覆盖文件的方式解决冲突。
- 不得把未实现说成已实现，不得把预留模块说成已完成模块。

## 6. 测试门：开发期增量验证 + 正式发布门禁（不删测试、不弱化断言）

**开发期默认只做 §10 的增量验证（定向测试 3–10 实例；复杂修改累计 ≤20 实例，含失败复跑），未经负责人明确授权不执行全量 pytest / L2 / L3 / merged。** 下表的 `gate.py` 能力全部保留为**正式发布/合并门禁**（也用于 CI），仅在负责人明确授权的发布/合并窗口执行一次并留证；旧「每阶段必须 L2/L3/merged」的要求即行废止，冲突处以 §10 为准。

统一入口：`python E:/ua-extras/scripts/eng/gate.py <l1|l2|l3|merged|status>`；判绿只认 junit XML；每次执行写入 `E:/ua-extras/state/metrics.jsonl`。

| 级别 | 何时（授权口径） | 命令 | 内容 |
|---|---|---|---|
| **L1 定向** | 每次改动后（开发期默认，无需额外授权） | `gate.py l1 <受影响的测试文件...>` | 只跑受影响测试（`-m "not live"`）+ junit，输出一行结论表；计入定向测试预算 |
| **L2 阶段/发布门（快速）** | 仅负责人明确授权的阶段/发布窗口 | `gate.py l2` | 全量 pytest 明确记 `NOT_RUN`（不跑、不伪装 PASS），执行 ruff check / ruff format --check / mypy + 架构测试单列 + 统一验收；`complete=false`，不作 L3/merged 证据 |
| **L2 完整发布门** | 仅负责人明确授权的发布/合并窗口 | `gate.py l2 --full`（或 `UA_GATE_FULL_SUITE=1`） | **完整质量门**：ruff check / ruff format --check / mypy（三项单列）+ 全量 `pytest -q -m "not live"` + 架构测试单列 + 统一验收（13 + 16 + 17 + 真实模型切换），缺一不可；**同一 cache_key 证据自动复用，不重跑** |
| **L3 合并门** | 授权合并 `main` 前一次 | `gate.py l3 [--full]` | 要求工作区干净；复用同 cache_key 的 L2 完整 PASS 证据并冻结，不重复执行；无可用 L2 证据时补跑完整 L2（需 `--full`） |
| **merged** | 授权合并后在 `main` 上 | `gate.py merged [--full]` | 在新 main HEAD 上执行质量门并留证（默认快速，加 `--full` 出完整证据；不跨 commit/工作区复用） |

- **证据绑定**：`cache_key = <short_commit>-<tools_fingerprint12>[-dirty-<status_hash>]`；指纹覆盖
  `scripts/eng/*.py`、6 个验收脚本、仓库关键配置（`pyproject.toml` / `.github/workflows/ci.yml` /
  `tests/conftest.py`）与 worktree 路径；dirty 时叠加 `git status` + `git diff HEAD` 哈希。
  提交、工作区、脚本或配置任一变化都使旧证据失效。`verify.py` 的 `tree_key` 与 gate 共用同一绑定。
- 诊断选项 `--skip-quality / --skip-arch / --no-acceptance` 只用于开发期，生成 `complete=false` 的 `_diag` 证据，**不得用于 L3/merged**；默认快速门（不跑全量 pytest）生成 `complete=false` 的 `_quick` 证据，同样**不得用于 L3/merged**（2026-12-22 负责人决策：测试源码不删，全量按需 `--full` 触发；2026-12-26 起开发期不再默认触发 §6 任何 L2+ 门）。
- **部分验收隔离**：`verify.py --only` 经 `UA_ACCEPTANCE_RESULTS` 把结果写进 partial 输出目录，不覆盖
  `acceptance/results.json`，不更新 `LATEST.json`。
- **版本记录与可复现**：`scripts/eng/versions.py record/check`（`E:/ua-extras/state/tool_versions.json`）；
  `verify.py` manifest 的 `tooling` 字段记录脚本/配置 sha256 与指纹。
- 质量门基础命令与 CI（`.github/workflows/ci.yml`）同源，仍使用标准工具 CLI：
  `python -m ruff check .` · `python -m ruff format --check .` · `python -m mypy` · `pytest` · `tests/architecture`。
  开发期 ruff / mypy 可直接执行或经 `scripts/eng/gate_lite.py`；**不再要求每次提交前跑全量 pytest**。
- **禁止在同一 cache_key 重复执行相同全量或验收**；需要重跑必须加 `--force` 并在交付说明写明原因（抖动/修复后重验）。
- 真实模型用例（`s1` / `s6-real` / `real_switch`）只在 L2/L3/merged 跑一次；开发期用确定性桩验证同一逻辑，**不得删减真实模型门禁**。
- 判绿口径：只认 junit xml 的 `failures` / `errors`；`skipped`、`deselected`、`NOT_RUN` 单列不算通过。退出码陷阱与 CI 口径说明见 `scripts/eng/README.md`。
- 质量门现状（UA-1 合并基线）：`bafe011` 遗留的 `ruff format --check .` 105 个文件与 `mypy` 12 个报错已在 UA-1 清零（未加 `type: ignore`、未放宽配置），四道质量门与全量测试当前均应全绿；若再出现红色须如实暴露、不得降级掩盖，**不得把未合并分支的绿写成 main 已绿**。

## 7. 文档与状态同步

- 文档根：`E:/ua-extras/docs/`，六桶：`architecture / contracts / development / guides / operations / plugins`。仓库内不放 docs、报告与任务交付物。
- 模块地图：`MAP.md` + `MAP_INDEX.md`；新增/删除模块后运行 `python E:/ua-extras/scripts/eng/map_index.py build` 刷新索引（以源码为准，索引只作导航）。
- 决策记录：`E:/ua-extras/docs/development/decisions/DEC-xxx.md`。旧 `DECISION_LOG.md`、`IMPLEMENTATION_STATUS.md` 已冻结归档，**不再更新**；冲突时以阶段状态文件 `state/CURRENT.md` 为准。
- 规则变更须同时更新本文件与协议；旧版本归档到 `E:/ua-extras/_archive/`，**不得静默覆盖**。

## 8. 源码读取与双 Agent 协作

- **读取纪律**：先读 `state/CURRENT.md` → `MAP.md` / `MAP_INDEX.md` → `git diff --stat` / `git log -1 -- <file>` → 带 `offset/limit` 读必要区间。同一文件同一轮不重复整读未变化内容；两个 worktree 的同名文件用 `git diff` 对比，不各读一遍。
- **实现与复核分离**：实施 Agent 只写；复核 Agent 只读只验、不改代码。未复核不得设 `ACCEPTED`。
- **子 Agent 默认后台运行**（除下一步立即依赖其结论外），主 Agent 等待期做只读准备或下一阶段设计；子 Agent 只回传「结论表 ≤ 2 KB + 证据路径」，原始日志落盘不回传。
- **自主委派判据**（面向模型的 `task` 工具，与上一条的"阶段制双 Agent 协作"是两回事）：跨多文件/模块的调查梳理、独立资料分析、需要读很多文件再归纳的任务，**主动**用 `task(readonly=true)` 委派——只读子代理可并行（上限 `UA_SUBAGENT_MAX_PARALLEL`，默认 3），不碰工作区；要改文件的实现任务用 `readonly=false`，串行。需要和用户来回确认、或一两次工具调用就能完成的琐事**直接做，不要委派**。委派 prompt 必须自包含（子代理看不到当前对话）。**一旦判断要委派，第一条动作就发 task，不要先自己 list_dir/shell 探索**——探索交给子代理，否则中间结果留在主对话里，违背委派初衷。这条是引导不是强制：不要求每个复杂任务都分工，判断权在主 Agent。
- **复核复用证据**：复核者看 `git diff main...HEAD` + 断言清单 + 定向重跑受影响子集与新增断言（计入 §10 预算）；如阶段曾获负责人明确授权并跑过 L2/L3/merged，则引用同 cache_key（commit + 工作区 + 脚本/配置指纹绑定）的证据；开发期不得为复核自行触发全量门移。
- **机械操作脚本化**：junit 汇总、Git 快照、状态渲染、证据清单与密钥扫描、报告路径检查、会话耗时统计，一律用 `E:/ua-extras/scripts/eng/` 下的确定性脚本，不手工拼临时解析命令。

## 9. 需要先问的 7 类决策

顶层架构调整 · 核心模块职责变化 · 公共接口与重要数据结构 · Security 安全底线与审批规则 · 大规模重构 · 重要功能或数据删除 · 明显增加复杂度的设计。

其余实现细节可自行决定，但重要取舍要记录。已批准的任务书条目视为已授权，不得在执行中二次扩权。

## 10. 长期开发原则（2026-12-26 负责人设定，适用于本项目后续所有开发）

**原则一 · 单一实现收敛**
- 同一职责、相同业务语义必须收敛到统一实现。
- 允许存在多个调用入口（CLI / HTTP / 工具 / 前端 / 脚本等），但不得无必要地维护多套执行逻辑、状态和持久化实现。
- 确有语义差异的独立路径可以保留，但须在代码注释或交付说明中写明差异理由。
- 动手前先查 `MAP.md` / `MAP_INDEX.md` 与既有实现，优先扩展现有统一实现；发现同语义重复实现时，在本任务 write-set 内一并收敛（新增重复实现视为不合格）；跨范围收敛先向负责人申请。

**原则二 · 增量验证**
- 开发期间「修改什么就验证什么」，同时检查受影响的直接调用方（调用点检索 / MAP_INDEX / 定向测试覆盖其行为）。
- 普通修改：控制在 **3～10 个定向测试实例**；复杂修改：累计原则上**不超过 20 个**，含失败复跑。测试实例 = 一次独立的测试执行进程（如一次定向 pytest 指定文件/用例、一次 `gate.py l1` 调用）；失败重跑计入预算。
- **未经负责人明确授权，不执行全量 pytest、`gate.py l2`（快速或 `--full`）、`gate.py l3`、`gate.py merged` 或任何重复全量回归。**
- 正式发布/合并门禁能力完整保留在 `gate.py` 与 CI（§6 全部级别），仅在发布/合并窗口经负责人明确授权触发并留证；门禁脚本不因本原则削弱。
- 不删除测试、不弱化断言、不加 skip；没跑的测试写 `NOT_RUN`，不得写成 PASS。预算不足以覆盖影响面时，先说明影响范围与追加测试条数，获负责人授权后再跑。
- 本原则与旧文档（含历史任务书、历史计划、`DEC` 中「每阶段必跑 L2/L3」的表述）冲突时，以本节为准；正式门禁的执法口径不变。
