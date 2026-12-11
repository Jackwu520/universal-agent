# 决策日志（DECISION LOG）

> 快照 2026-12-11 · 本轮为**只读审计 + 设计**，未修改任何业务代码。
> 本文件记录两类内容：①现有设计文档与源码的差异（记录，不修改旧文档）；②本轮提出的待批准架构调整。
> 原则 10：所有必要架构调整必须先提出方案并经过用户批准。

---

## 0. 用户确认的设计决策（2026-12-11 追加）

| # | 决策 | 来源 | 落地 |
|---|---|---|---|
| U-01 | 问题需要按**根因**分类，不能只按发现顺序/优先级罗列；10 个缺口收敛为 5 类根因（事实层 / 判定 / 约束 / 验证 / 协作），每类一个原语解决 | 用户发现："问题多是因为没有分类或分类不仔细" | 已加入 `MASTER_PLAN.md` §3.4，并在 §5 每个优先级标注根因类；采用"一个入口、不增文件"方式，未新建独立文档 |
| U-02 | **批准新开错误码 `ErrorCode.TURN_STOPPED`**：`agent/turn-stopping` 判定 STOP 时不再复用 `UNKNOWN`；并**继续**按 P1 顺序推进（下一项 P1-02） | 用户 2026-12-11："继续，新开" | 新增错误码属公共接口变更，经批准；任务号为 `TASK-003`，决策记录 `docs/development/decisions/DEC-001-turn-stopped-error-code.md` |
| U-03 | **预算口径定为 A**：字符为默认口径不变，token 窗口为可选叠加（`AgentConfig.context_window_tokens`，0=关闭，声明后才提前压缩） | 用户在 A/B/C 中选择 A | 决策记录 `docs/development/decisions/DEC-002-token-window-optional.md`；任务 `TASK-004` |
| U-04 | **批准新增 `ErrorCode.TURN_TIMEOUT`**，仅用于**整轮总时限**；**LLM 请求级超时复用已有 `LLM_TIMEOUT`**，不新增 | 用户 2026-12-11 在「批准 TURN_TIMEOUT / 复用 LLM_TIMEOUT / 只做请求级」中选择批准 | 决策记录 `docs/development/decisions/DEC-003-turn-timeout-error-code.md`；任务 `TASK-006`（P1-03 / G10） |

> 说明：此决策只调整**任务书的组织维度**，不改变任何架构结论、任务内容或优先级排期——根因轴与优先级轴正交，纯索引层增强。

---

## 1. 现有文档与源码的差异（记录，不修改）

| # | 已有文档 | 说法 | 源码核实结果 | 处理 |
|---|---|---|---|---|
| D-01 | `docs/agent_readiness/AGENT_READINESS_REPORT.md` §0 | "tests/ 下 60 个测试文件、1,026 个 pytest 用例" | 实测 `tests/test_*.py` 为 **67 个文件**（用例数未重新统计） | 差异记录；以源码为准。用例数 1,026 为快照值，未复核 |
| D-02 | `docs/AGENT_TARGET_ARCHITECTURE.html` §header | 引用 `AGENT_ARCHITECTURE_AUDIT.md` / `AGENT_CONTROL_PLANE_BOUNDARY.md` / `AGENT_DECOUPLING_RECOMMENDATIONS.md` | 三份文档在仓库中**均不存在**（含 `docs/agent_readiness.zip` 仅 5 个附件） | 标记 **UNKNOWN**；本设计只依据 HTML 正文与源码，不依据缺失文档 |
| D-03 | `docs/agent_readiness/CRITICAL_GAPS.md` §6 | `docs/MAP.md` 未登记 `status/inject/rebind/_run_turn` 与 `tests/test_inbound.py` | 属实（MAP.md §3 逐文件索引未含这些工作区新增项） | 记录，不修改 MAP（本轮禁止改旧文档；实施阶段按"加模块同步文档"规则处理） |
| D-04 | `docs/ROADMAP.md:34` | 称不变量 2 没守住 | agent_readiness 判定"仍成立但含义变了"：inject 已实现但不落盘，差距在外部事件入口 | 记录；以 agent_readiness 与源码为准 |
| D-05 | `docs/ENGINE_GAP.md` §2.1/2.3 | system prompt 入院、预算裁剪记账曾是 P0 缺口 | 已修复并提交（§7 记录），本轮审计按修复后代码判定 | 一致，无差异 |
| D-06 | `docs/code_knowledge/CLASS_CATALOG.md` §10 | 标注"工作区未提交内容"（AgentStatus/inject/rebind/_run_turn 等） | 这些类/方法在当前工作区源码中存在 | 一致；本轮按工作区源码审计，与快照说明相符 |
| D-07 | 目标架构优先级 vs agent_readiness 优先级 | agent_readiness 把 G1/G2/G3 列 P0 | 本任务书按能力域把 G3→P4、G1/G2/G9→P5 | 两者是依赖排序 vs 交付批次排序，不矛盾；任务清单以任务书为准，依赖在 TASKS 中显式标注 |
| D-08 | `docs/ARCHITECTURE.md`（804 行）与 `docs/MAP.md` | MAP.md 明确说 ARCHITECTURE.md §4 曾烂过（列 14 个不存在文件、漏 62 个真实文件） | test_docs_layout 现守住 MAP；ARCHITECTURE.html 由 test_arch_diagram 守住 | 本轮不修改旧文档；新设计放 development_plan/，避免三处各写一份 |

**处理原则**：不擅自修改旧文档；新设计与旧文档冲突时，先记录差异和原因。若未来要改旧文档，须单独批准。

---

## 2. 待批准架构调整（本轮提出）

> 状态说明：`PENDING` = 待批准；`APPROVED` = 已批准；`REJECTED` = 已否决。
> **未获批准前，对应任务只能停留设计状态，不得实现。**

### A-01 · 新建 Mobile Runtime 执行器（独立进程）

- **对应任务**：P2-01 / P2-02 / P2-03
- **提案**：在 Mobile World 下建独立进程执行器（`TaskManager`/`ExecutionController`/`StateStore`/`OpenAutoGLMAdapter`），从 `PhoneAgent + step()` 接入 vendored Open-AutoGLM，绕开 `main.py`。
- **理由**：真实任务闭环需要可托管执行；原则 5 要求它不是第二个 UA（它不持有 SessionLog、不改 prompt、不做跨 World 规划）。
- **范围扩大点**：新进程 + IPC 协议 + 专属 Python 环境 + PATH 注入（K1-K6 硬约束）。
- **迁移成本**：高；兼容性风险：全局状态污染、步内阻塞只能进程级停止。
- **可否不做**：最小系统可用现有 adb 直连；但任务书 P2 明确要求闭环。
- **状态**：**PENDING（GATE-1）**

### A-02 · 跨 World 协调器与状态语义

- **对应任务**：P4-02
- **提案**：在 Agent 内加协调逻辑 + 新只读事件投影 + 汇总事件；状态来自 `todo/update` + `tool/*` 投影，不建第二份可变状态。
- **理由**：修 G3，"通用"与"工具箱"的分界线。
- **范围扩大点**：新协调模块 + 事件投影 key；需确认不违反原则 4（唯一规划主体）。
- **可否不做**：不可——P4 核心内容。
- **状态**：**PENDING（GATE-2）**

### A-03 · 扩展 SessionEventType 闭集（external/event）

- **对应任务**：P5-01
- **提案**：新增 `external/event` 事件类型 + `ExternalEventData` + `SessionLog.external_event()` + `POST /events`。
- **理由**：修 G1，补"模型可见 ⟺ 已记录"唯一破口；长期运行前提。
- **范围扩大点**：事件闭集扩展（需同步 repair / projection / surface）+ 新 HTTP 入口。
- **可否不做**：不可——P5 长期运行前提。
- **状态**：**PENDING（GATE-3）**

### A-04 · 扩展事件闭集（agent/paused + checkpoint）

- **对应任务**：P5-02
- **提案**：新增 `agent/paused` 事件 + checkpoint（step / 边界 seq / 在途工具三分类）+ `/pause` `/resume`。
- **理由**：修 G2，长任务可跨进程原地恢复。
- **范围扩大点**：事件闭集扩展 + resume 语义 + API 端点；checkpoint 必须是事件不是内存快照。
- **状态**：**PENDING（GATE-4）**

### A-05 · 会话锁外置（多进程）

- **对应任务**：P5-03
- **提案**：`AppState.lock` 外置为文件锁/Redis 锁，支持多 worker。
- **理由**：修 G9，避免同 session 双跑。
- **范围扩大点**：改变部署模型；单 worker 行为必须不变。
- **可否不做**：单 worker 下可不调整。
- **状态**：**PENDING（GATE-5）**

---

## 3. 本轮明确"不做"的决策（避免过度设计）

| # | 决策 | 理由 |
|---|---|---|
| N-01 | 不新增 Planner 类替代模型规划 | 无模型规划失败率证据；原则 9 |
| N-02 | 不重构 World 契约、不统一 Home/Mobile Store 形状 | 同步/异步 observe 差异是刻意设计（D-043、`mobile/caps.py:7-17`） |
| N-03 | 不把 SessionLog 迁到 Control Plane | 原则 8 |
| N-04 | 不引入 Mobilerun | 任务书约束 8 |
| N-05 | 不提前实现 Control Plane 六项能力 | 原则 5、任务书约束 5；只保留四条虚线接口 |
| N-06 | 不做 PTC / JS 沙箱 | `tools/execute` 钩子未接；需要沙箱（ENGINE_GAP §4.1） |
| N-07 | 不降低任何测试断言、不为验收连真设备 | 测试矩阵四条禁令 |
| N-08 | 不修改 `docs/MAP.md` / `ARCHITECTURE.html` 等旧文档 | 本轮禁止；差异记在 §1，实施阶段按同步规则处理 |

---

## 4. 决策流程

1. 发现需调整架构 → 在本文件 §2 追加提案（含理由/成本/风险/可否不做）。
2. 暂停，等待用户批准（GATE）。
3. 批准后 → 在 `IMPLEMENTATION_STATUS.md` 标记状态，进入对应任务实施。
4. 否决 → 标记 REJECTED，记录原因，不做。
5. 实施中若发现提案有偏差 → 回到本文件追加修订，重新批准。
