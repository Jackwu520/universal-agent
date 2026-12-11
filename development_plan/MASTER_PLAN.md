# MASTER PLAN — Universal Agent 总体架构与开发任务书

> 编制日期：2026-12-11 · 性质：**只读审计 + 工程设计 + 任务拆解** · 源码快照：`src/universal_agent/`（124 个 `.py`）
> 本文件是总任务书的**导航与基线**。接手者（人或 AI）应从这里开始，按 §8 阅读路径逐层深入。
> 本轮未修改任何业务源码、测试、配置或设备；`development_plan/` 下全部文件为新建文档。

---

## 1. 最终建设目标

将现有项目逐步建设为：

> **One Agent Type + One Agent Runtime + Many Worlds**

- **Universal Agent 是唯一主规划大脑**：跨 World 的意图理解、拆解、分发、汇总都汇聚到它，不引入第二个 Planner。
- **World 负责各自环境的能力描述、状态观察与动作执行**，彼此独立。
- **Core 提供模型、权限、Session、Execution 等基础能力**，不认识具体 Agent 或 World。
- **Host 负责装配与产品入口**（当前 CLI / HTTP / Desktop 三个壳）。
- **未来 Control Plane 独立接入**，通过标准接口与 Agent 交互，不提前侵入 Agent 内部。

### 1.1 必须保留的十条架构原则

1. Core 不依赖具体 Agent 或 World。
2. Agent 不依赖具体产品 Host。
3. World 之间保持独立。
4. Universal Agent 是唯一跨 World 规划主体。
5. Mobile Runtime 不是第二个 Universal Agent。
6. 权限检查独立于模型执行决策。
7. 真实执行结果必须有独立验证证据。
8. SessionLog 是 Agent 自身的事实层，不迁移到未来 Control Plane。
9. 优先复用现有代码，不为追求架构整齐而重写已有模块。
10. 所有必要架构调整必须先提出方案并经用户批准。

原则的机器化落点在 [`ARCHITECTURE_RULES.md`](ARCHITECTURE_RULES.md)，含 `tests/test_layering.py` 的 13 层 ALLOWED 矩阵。

---

## 2. 本轮工作性质与边界

| 允许 | 禁止 |
|---|---|
| 只读审计现有源码与测试 | 修改任何业务源码 |
| 生成 `development_plan/` 下文档 | 修改/放宽现有测试断言 |
| 记录差异与 UNKNOWN | 安装依赖、重构模块、修改真实设备 |
| 提出候选设计（明确标注） | 声称未经验证的设计已实现 |
| 提出需用户批准的架构调整 | 提前实现未来 Control Plane 功能 |

**本任务完成即停止，不开始任何业务功能开发，等待用户审查总任务书。**

---

## 3. PHASE 0-A 阶段报告：现有工程基线审计（已完成）

### 3.1 审计方法

- **以源码为准**：用只读 AST 脚本遍历 `src/universal_agent/` 全部 124 个 `.py`，提取真实文件清单、类清单（含基类）、函数签名（含类型标注）、docstring，共识别 326 个类、约 1,051 个顶层函数与类方法（与 `docs/code_knowledge/` 快照同量级）。
- **交叉验证**：读取 `docs/MAP.md`、`docs/ARCHITECTURE.html`、`DECISIONS.md`（54 条已决 + 5 条待确认）、`docs/ENGINE_GAP.md`、`docs/AGENT_TARGET_ARCHITECTURE.html`、`docs/agent_readiness/*` 五个附件、`docs/code_knowledge/*`、`docs/design/*`、`.iot/mobile_runtime/M2_*`、`.iot/mobile_world/*`，再用 `tests/test_layering.py` 核实依赖硬约束。
- **证据口径**：沿用 agent_readiness 的 VERIFIED / IMPLEMENTED / PARTIAL / MISSING / UNKNOWN 五态；**Fake 通过不等于真实设备通过**；代码存在不等于已验证。

### 3.2 结构与规模基线（源码核实）

```
src/universal_agent/
├── core/    kernel(8) llm(7) policy(2) session(9) execution(5) observability(3)  — 无"智能体"概念
├── agent/   tools(9+) memory(2) extensions(5) runtime(9)                         — 不知道所在产品
└── app/     worlds(6) visual(3) product(9)                                       — 唯一知道"这是产品"
```

- 顶层只有三个分组目录，由 `tests/test_only_grouped_packages_at_top_level` 强制。
- 依赖方向由 `tests/test_layering.py` 的 `ALLOWED` 矩阵强制；13 层，`product` 可用全部层，`kernel` 只能用自己。
- World 之间禁止 import，由 `test_worlds_do_not_import_each_other` 强制。
- 六类 World：`home`（mock/mqtt/ha）、`mobile`（adb，20 工具，最厚）、`music`（seam+kugou）、`news`（seam+rss）、`web`（W0 只读）、`computer`（**空壳**，仅 `__init__.py`，实际由 builtin shell + `core/execution/local.py` 承担）。

### 3.3 能力成熟度基线（来自 `docs/agent_readiness/*`，2026-12-11 快照）

| 层 | 结论 |
|---|---|
| Agent 基础 / Runtime / LLM / Tool / Session / Policy | 引擎完整、闭环可用；单测证据强 |
| World | 契约与 Fake 扎实；**真实设备/真 provider 行为 UNKNOWN**（live 测试默认跳过） |
| 跨 World | **空白**：全仓无 `cross.world` / `multi.world` / `orchestrat` / `aggregate` / `synthesize` 命中 |

十大关键缺口（G1–G10，详见 `docs/agent_readiness/CRITICAL_GAPS.md`）：

| ID | 缺口 | 审计优先级 | 本任务书优先级（见 §5） |
|---|---|---|---|
| G1 | 外部事件不落盘（`inbox.py` 内存 deque） | P0 | P5 |
| G2 | 没有暂停/原地恢复 | P0 | P5 |
| G3 | 跨 World 无规划/分发/汇总 | P0 | P4 |
| G4 | 真实设备验证不足 | P1 | P3 |
| G5 | 记忆不可更新/删除 | P1 | P1 |
| G6 | 三个 stage 生产 handler 为零 | P1 | P1 |
| G7 | 事前 token 估算缺失 | P1 | P1 |
| G8 | 完成判定依赖模型自报 | P1 | P1 |
| G9 | 并发隔离仅限单进程 | P1 | P5 |
| G10 | turn / LLM 请求级超时未见 | P1 | P1 |

> **差异说明**：agent_readiness 按"事实层破口优先"把 G1/G2 列 P0；本任务书按"能力域"分组，把长期运行类（G1/G2/G9）统一放到 P5。**两者不矛盾**：前者是依赖关系排序，后者是交付批次排序。任务清单以本任务书为准，依赖关系在 [`TASKS/`](TASKS/) 中显式标注。

### 3.4 问题的根因分类（接手者先读这一节）

> 缺口 G1–G10 在 agent_readiness 里是按**发现顺序**罗列的，本任务书 §5 是按**优先级（什么时候修）**排列的。
> 两者都缺一个维度：**到底缺的是什么（根因）**。补上这一维后，10 个缺口收敛为 5 类——
> 这是"问题看起来很多"的真正原因：不是问题多，是没有按根因归类。

**两维分类，正交使用**：

| 维度 | 回答的问题 | 取值 |
|---|---|---|
| 优先级轴（§5） | 什么时候修 | P0–P5 |
| **根因轴（本节）** | 缺的是什么 | 事实层 / 判定 / 约束 / 验证 / 协作 |

**5 类根因 → 每类只需一个原语**（修一类，不是逐条救火）：

| 根因类 | 缺口 | 一句话根因 | 一个原语解决 | 对应任务 |
|---|---|---|---|---|
| **事实层缺口** | G1 / G2 | 状态只活在内层，没进 SessionLog | 把状态变成事件（`external/event` + `agent/paused` checkpoint） | P5-01 / P5-02 |
| **判定缺口** | G5 / G6 / G8 | runtime 无独立决策，全靠模型自报 | 可插拔判定点（stage handler + memory update/forget） | P1-01 / P1-04 / P1-05 |
| **约束缺口** | G7 / G9 / G10 | 缺资源与时间的硬边界 | 硬边界（事前预算 + 超时 + 外置锁） | P1-02 / P1-03 / P5-03 |
| **验证缺口** | G4 | Fake 与真实之间的信任断层 | 真实样本回放（fixture，一个方法覆盖全部 world） | P2 / P3 |
| **协作缺口** | G3 | 多 World 没有汇聚点 | 汇聚点（只读投影 + 汇总事件） | P4-01 / P4-02 |

**怎么用这张表**：
- 遇到新缺口，先归到某一类；若已有同类原语，优先复用，不另起炉灶（原则 9）。
- 接手者应说"这是判定缺口，走 stage"，而不是"这是 G8，去翻优先级表"。
- 一个任务可能横跨两类（如 P5 同时含事实层与约束），在 [`TASKS/`](TASKS/) 中已按主根因归类、次根因在任务描述里标注。
- 根因轴与优先级轴正交：同一根因类可分布在不同阶段（判定缺口主要在 P1，协作缺口在 P4），**不要因为"都在修判定"就合并阶段**。

### 3.5 审计发现的重要事实（接手者必读）

1. **没有独立 Planner 类**。意图/推理/规划/工具选择由模型完成，规则在 `agent/runtime/prompt.py`，能力在 `ToolDefinition.schema()`。不要"补一个 Planner"——除非先取得模型规划失败率的真实证据并经用户批准。
2. **只有一个事实写入口** `SessionLog.append()`；内存里没有 `messages` 列表。
3. **两类"事件"不可混**：`core/session` 事件是**事实**（append-only 落盘）；`core/kernel/events.py::TypedEventBus` 是**广播**（可丢，给 UI / 拦截链）。
4. **三条 waterfall stage 已接线但生产 handler 为零**：`tools/pre-execute`、`tools/post-execute`、`agent/pre-step`（`tests/test_stages.py` 7 项覆盖，生产注册点 0）。
5. **`inject` 不落盘**是"模型可见 ⟺ 已记录"不变量的唯一对话内破口。
6. **Mobile World 的 Open-AutoGLM 已有深度审计**（`.iot/mobile_runtime/M2_*`：76 项能力，14 可用/17 部分/41 不存在/4 UNKNOWN），结论：必须**绕开 `main.py`、独立进程、专属环境**，从 `PhoneAgent + step()` 接入；**不得重复开发已有能力，不得引入 Mobilerun**。
7. **文档缺口（UNKNOWN）**：`docs/AGENT_TARGET_ARCHITECTURE.html` 引用了 `AGENT_ARCHITECTURE_AUDIT.md`、`AGENT_CONTROL_PLANE_BOUNDARY.md`、`AGENT_DECOUPLING_RECOMMENDATIONS.md` 三份文档，**项目中均不存在**（含 `docs/agent_readiness.zip` 仅 5 个附件）。三份内容记为 UNKNOWN，不据此设计。
8. **测试数量差异**：agent_readiness 报告称"60 个测试文件 / 1,026 用例"；实测 `tests/test_*.py` 为 **67 个文件**。差异记录于 `CHANGE_MANAGEMENT/DECISION_LOG.md`，不影响能力判定。

---

## 4. 各阶段报告索引

| 阶段 | 状态 | 交付物 |
|---|---|---|
| PHASE 0-A 基线审计 | ✅ 完成 | 本文件 §3；各 SPEC.md 的「当前实现」节 |
| PHASE 0-B 目标架构设计 | ✅ 完成 | [`SYSTEM_DESIGN.md`](SYSTEM_DESIGN.md) |
| PHASE 0-C 模块详细规格 | ✅ 完成 | [`MODULE_SPECIFICATIONS/`](MODULE_SPECIFICATIONS/) 13 份 |
| PHASE 0-D 类/函数级设计 | ✅ 完成 | 各 SPEC.md 的「函数级规格」节 + 本文件 §7 标记口径 |
| PHASE 0-E 开发任务拆分 | ✅ 完成 | [`TASKS/`](TASKS/) P0–P5 |
| PHASE 0-F 测试与回归设计 | ✅ 完成 | [`TESTING/`](TESTING/) 4 份 |
| PHASE 0-G 文档一致性 | ✅ 完成 | [`CHANGE_MANAGEMENT/`](CHANGE_MANAGEMENT/) 2 份 |

---

## 5. 优先级与依赖总览

> 括号内为 **§3.4 根因类**；本节按优先级（时间轴）排列，根因轴见 §3.4。

- **P0**：总体设计、模块契约、工程基线（**本轮已完成**，无需再开发）。
- **P1**：Agent Core 可靠性〔判定 + 约束〕— G8 完成判定、G7 Token 预算、G10 LLM/Turn 超时、G5 Memory 更新与遗忘、G6 生产 stage handler。
- **P2**：Mobile World 真实任务闭环〔验证 + 判定〕— Mobile Runtime、Open-AutoGLM Adapter、Policy、Verify。
- **P3**：其他 World 真实环境验证与能力完善〔验证〕（home/web/music/news/computer）。
- **P4**：Universal Agent 跨 World 协作〔协作〕— 能力发现、任务分发、结果汇总（G3）。
- **P5**：长期运行〔事实层 + 约束〕— Pause/Resume（G2）、外部事件持久化（G1）、多进程部署（G9）、产品化。

**硬依赖**：P4 的能力发现依赖 P1 的完成判定与 G1 的事件落盘语义；P5 的 Pause/Resume 依赖 G1 的 checkpoint 事件化。**不得把未来 Control Plane 功能（设备注册/账号/统一策略下发/集中监控）提前放进 P1**——它们的唯一合法落点是未来独立进程 + 四条虚线接口（见 `SYSTEM_DESIGN.md` §10）。

**两维不可混用**：优先级轴决定排期，根因轴决定复用哪个原语。同一根因类可跨阶段（判定缺口在 P1、协作在 P4），不可因"同类"而合并阶段；跨阶段任务以主根因归类。

---

## 6. 关键设计约束（不可违反）

1. 优先保留现有稳定代码；不为类数量增加复杂度。
2. 不引入第二个跨 World Planner。
3. 不将 Mobile Runtime 与 Universal Agent 混合。
4. 不统一 Home 和 Mobile 的所有底层接口形状（两者 observe 同步/异步差异是刻意的，见 `mobile/caps.py:7-17` 与 D-043）。
5. 不重复开发已有的 Open-AutoGLM 能力；不引入 Mobilerun。
6. 不修改真实设备；不擅自改变现有公共接口。
7. SessionLog 留在 Agent 内，不迁往 Control Plane。

---

## 7. 类/函数标记口径（PHASE 0-D）

每个核心类与函数在各 SPEC.md 中标记：

| 标记 | 含义 |
|---|---|
| `KEEP` | 保留，不改签名不改职责 |
| `MODIFY` | 修改实现或职责（须列出改动点与兼容风险） |
| `ADD` | 新增（**候选设计**，除非源码已存在） |
| `DEPRECATE` | 计划废弃，给出迁移路径 |
| `UNKNOWN` | 证据不足，需进一步核实 |

现有类和函数均依据源码 AST 结果；新设计的类/函数一律标注"候选设计"，不伪装成现有实现。不为凑齐文档强行增加类。

---

## 8. 接手者阅读路径

1. 读本文件 → 明确目标、原则、边界、优先级。
2. 读 [`ARCHITECTURE_RULES.md`](ARCHITECTURE_RULES.md) → 明确不能违反的硬约束。
3. 读 [`SYSTEM_DESIGN.md`](SYSTEM_DESIGN.md) → 明确每个调整的理由与取舍。
4. 按需读 [`MODULE_SPECIFICATIONS/<模块>.md`](MODULE_SPECIFICATIONS/) → 定位要改的文件、类、函数。
5. 读 [`DEPENDENCY_GRAPH.md`](DEPENDENCY_GRAPH.md) 与 [`DATA_FLOW.md`](DATA_FLOW.md) → 确认调用链与数据流。
6. 读 [`TASKS/<阶段>.md`](TASKS/) → 领取任务、依赖、验收、回滚。
7. 读 [`TESTING/`](TESTING/) → 确定要跑的测试与真实环境验证边界。
8. 改动前后对照 [`CHANGE_MANAGEMENT/`](CHANGE_MANAGEMENT/) → 登记决策与状态。

---

## 9. 交付验收：接手者应能回答的十个问题

| # | 问题 | 对应文档 |
|---|---|---|
| 1 | 仅凭文档找到要修改的模块 | 本文件 §3 + 各 SPEC.md「当前实现」 |
| 2 | 知道应保留哪些现有类 | 各 SPEC.md 的 `KEEP` 标记 |
| 3 | 知道需新增哪些类 | 各 SPEC.md 的 `ADD`（候选）标记 |
| 4 | 知道每个函数应完成什么 | 各 SPEC.md「函数级规格」 |
| 5 | 知道输入输出和调用关系 | SPEC.md + `DEPENDENCY_GRAPH.md` + `DATA_FLOW.md` |
| 6 | 知道不能修改哪些模块 | `ARCHITECTURE_RULES.md` |
| 7 | 知道需运行哪些测试 | `TESTING/REGRESSION_MATRIX.md` |
| 8 | 知道怎样判断任务完成 | `TASKS/` 验收标准 + `TESTING/ACCEPTANCE_CRITERIA.md` |
| 9 | 知道失败时如何回滚 | `TASKS/` 各任务回滚方案 |
| 10 | 不需重新自行设计整个项目 | `SYSTEM_DESIGN.md` + 全套 SPEC |

---

## 10. 终止条件

本任务书交付完毕即停止。**下一步需用户审查并批准**；任何涉及架构调整、扩大范围或改变公共接口的实现，必须先进入 `CHANGE_MANAGEMENT/DECISION_LOG.md` 取得批准。
