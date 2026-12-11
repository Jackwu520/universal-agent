# ARCHITECTURE_MAPPING — 现有代码到目标架构的映射

> 目标架构（任务书 §二）：`agent/` `extensions/` `security/` `platform/` `interfaces/`
> + 仓库根 `applications/` `bundles/` `profiles/` `config/` `data/` `tests/` `docs/`
>
> 分类：**KEEP** 直接保留 ｜ **MOVE** 位置调整 ｜ **REFACTOR** 改内部实现或依赖 ｜
> **REPLACE** 换实现 ｜ **REMOVE** 确认无用后删除 ｜ **NEW** 目标架构需要新增
>
> 前提：**当前目录结构已经等于目标结构**（5 分区 / 15 坐标 / 5 运行区全部就位）。
> 因此 `MOVE` 几乎不涉及"改目录名"，而是"同一职责放错了分区"。

---

## 0. 汇总

| 分类 | 项数 | 涉及行数（估） |
|---|---:|---|
| KEEP | 23 | ~26,000 |
| MOVE | 5 | ~1,700 |
| REFACTOR | 6 | ~2,400 |
| REPLACE | 2 | ~200 |
| REMOVE | 2 | ~60 |
| NEW | 11 | 0（全是待写） |

**读法**：这个分布说明"分层是对的、位置基本对，问题集中在**边界上的几处错位**和**大量未实现**"。
`MOVE` 少不是因为没发现问题，而是因为大部分模块的位置本来就正确。

---

## 1. 顶层结构

| 项 | 分类 | 理由 |
|---|---|---|
| 5 个分区（agent/extensions/security/platform/interfaces） | **KEEP** | 与任务书 §二逐字一致；`test_layering.py` 守"顶层不许冒出第 6 个" |
| 仓库根 5 个运行区 | **KEEP** | `applications` `bundles` `profiles` `config` `data` 全就位，`test_repo_layout.py` 逐项对账 |
| `tests/` 5 桶 | **KEEP** | unit / integration / plugins / e2e / architecture，根下无散落用例 |
| `docs/` 6 桶 | **KEEP** | architecture / contracts / plugins / development / guides / operations，根下只留 `README.md` |
| `frontend/` 在仓库根（不在 `interfaces/`） | **KEEP** | 前端是独立构建产物，不是 Python 包；放 `interfaces/` 会让 `src` 混入 npm 工程 |

---

## 2. `agent/`（智能体本体）

| 项 | 分类 | 理由 |
|---|---|---|
| `agent/kernel/` | **KEEP** | RANK 0、出边 0，真的不依赖任何项目内模块；`types` / `events` / `exceptions` 三件事都对 |
| `agent/kernel/contracts/`（占位） | **KEEP（位置）** | 目标架构里 kernel 该有契约层；**当前 1 行说明、无实现**，见 NEW |
| `agent/intelligence/contracts` | **KEEP** | 7 种流 chunk、adapter 协议、fold、meter 都在这 |
| `agent/intelligence/providers/openai_compat.py` | **KEEP** | 唯一真实接入，OpenAI 兼容已是事实标准 |
| `agent/intelligence/providers/{deepseek,ollama,openai,qwen}`（4 个 1 行包） | **KEEP（位置）** | 四家都走兼容协议，不需要各自实现；包名是给自己的注解，不是给代码的 |
| `agent/intelligence/routing/registry.py` | **REFACTOR** | 见 §6-D：它直接 import 并构造 `OpenAiCompatAdapter`，让"换 provider 不改核心"只对兼容厂商成立 |
| `agent/intelligence/contracts/types.py::StrictModel` | **MOVE** | 见 §6-C：`security` `platform/configuration` `platform/infrastructure` `extensions/*` 全都为一个 `extra="forbid"` 基类去依赖"模型接入"。下移到 `agent/kernel/types` 更符合语义（kernel 已经用 pydantic） |
| `agent/intelligence/contracts/meter.py::TokenMeter` | **REPLACE** | 47 行、生产 0 调用、测试仅 1 处。要么接线成真记账，要么删掉让"记账"这个词从 README 消失。**推荐接线**（见 RECOMMENDATIONS P1-3） |
| `agent/context/session/`（log · store · events · surface · commands · goal · export） | **KEEP** | 会话事实层是项目最扎实的部分：日志先行 + surface 折叠 + 崩溃容忍 |
| `agent/context/session/repair.py` | **MOVE（接线）** | 149 行完整实现 + 8 处测试，**生产 0 调用**。它该在 `JsonlStore` 打开会话时被调用（现在只跳过坏行，不补齐半截 turn） |
| `agent/context/session/projection.py` | **MOVE（接线）** | `ProjectionRegistry` 生产 0 调用；`interfaces/api` 自己另算标题 → 要么接线，要么删 |
| `agent/context/builder/` | **KEEP** | 装配 + 压缩 + AGENTS.md 注入 + profile 覆盖，`agent/context/builder/profiles.py` 是该在的位置 |
| `agent/context/memory/providers/store.py` | **KEEP** | 长期记忆，唯一实现，被 `memory` 工具用 |
| `agent/context/{knowledge,retrieval,user_context,contracts}`、`memory/strategies` | **KEEP（位置）** | 占位。目标架构里它们属于 context，**位置对、实现缺**（NEW） |
| `agent/runtime/agent_loop/`（loop · drift） | **KEEP** | 847 行主循环 + 漂移检测，核心资产 |
| `agent/runtime/agent/inbox.py` | **KEEP** | turn/step 两级领取，三通道（send/steer/inject）语义清楚 |
| `agent/runtime/state/events.py` | **KEEP** | turn / step / tool 事件模型 |
| `agent/runtime/task/jobs.py` | **MOVE（接线）** | `JobManager` 146 行，生产 0 调用。要么接进 `Runtime.create`，要么删 |
| `agent/runtime/{execution,orchestration,planning}` | **KEEP（位置）** | 占位。注意 `runtime/execution` 说明里写着"真正的执行在 `platform/infrastructure/execution`"——**两个 execution 不是重复，是"控制"与"能力"的分工**，但名字会误导，见 NEW |

---

## 3. `extensions/`（可替换扩展）

| 项 | 分类 | 理由 |
|---|---|---|
| `extensions/capabilities/contracts` | **KEEP** | 工具契约（`ToolDefinition` / `ToolContext` / `DangerLevel` / `ApprovalRequest`）住这里是对的：本体只看得见契约 |
| `extensions/capabilities/tools/`（registry · executor · stages · spill） | **KEEP** | 执行器是"能力"的核心：权限 / 超时 / 取消 / 归因 / 大输出落盘全在一处 |
| `extensions/capabilities/tools/definitions/` | **KEEP** | 21 个内置工具（files / shell / goal / todo / memory / skills / visual） |
| `extensions/capabilities/skills/` | **KEEP** | `SkillRegistry` + install |
| `extensions/capabilities/workflows/`（占位） | **KEEP（位置）** | NEW |
| `extensions/worlds/mobile/`（20 工具 · 9,081 行） | **KEEP** | `resources` / `services` / `providers` 三分法清晰，是六个世界的样板 |
| `extensions/worlds/home/`（7）`music/`（3）`news/`（1）`web/`（2） | **KEEP** | 各自独立、互不 import |
| `extensions/worlds/computer/`（9 行） | **KEEP（位置）** | 空壳是刻意的：「等第一个真实后端」。**不删**——删了就没有"电脑操作"这个位置 |
| `extensions/worlds/contracts/`（占位） | **KEEP（位置）** | World 统一契约；现在六个世界各写各的 `Store` Protocol，将来收敛到这里 |
| `extensions/integrations/mcp/client.py` | **KEEP** | stdio 客户端，分页 / 非文本内容块 / 超时差异都处理了 |
| `extensions/integrations/external_apis/connector.py` | **KEEP** | 声明式 HTTP，不改 Agent 就能加能力 |
| `extensions/integrations/{device_protocols,contracts}`（占位） | **KEEP（位置）** | NEW |

---

## 4. `security/`（安全体系）

| 项 | 分类 | 理由 |
|---|---|---|
| `security/policy/permission.py` | **KEEP** | 4 档模式 + glob + `Decision`，且**真被执行器调用**（`executor.py:174` / `:329`） |
| `security/approval/`（占位） | **MOVE** | 见 §6-审批：协议在 `capabilities/contracts`、实现在 `interfaces/{api,cli}`。目标架构把它归 security，**就得把实现搬过来**（至少把"等待/超时/多客户端"状态机搬过来，渲染留给 interfaces） |
| `security/audit/`（占位） | **KEEP（位置）** | 现状由 `SessionLog` 承担。若要做"安全审计"（谁批准了什么），是**派生视图**，不改事实层。NEW |
| `security/authorization/`（占位） | **KEEP（位置）** | 与 `policy` 的边界：policy 是"这次能不能做"，authorization 是"这个人能不能做"。现在只有单用户，没有实现是对的 |
| `security/sandbox/`（占位） | **KEEP（位置）** | 现状是 `execution` 的路径越界防护；容器沙盒在新位置等实现 |
| `security/identity/`（占位） | **KEEP（位置）** | 单用户本地运行不需要认证。NEW（多用户时） |
| `security/contracts/`（占位） | **KEEP（位置）** | 安全体系的公共契约 |

---

## 5. `platform/` 与 `interfaces/`

| 项 | 分类 | 理由 |
|---|---|---|
| `platform/configuration/config.py`（54 个 `UA_*`） | **KEEP** | 单点配置 + 校验；`profiles/*.yaml` 与 `config/*.yaml` 的键由测试对账 |
| `platform/infrastructure/execution/` | **KEEP** | 路径监狱 / 进程组终止 / 输出截断 / handles，是"副作用唯一出口" |
| `platform/infrastructure/logging/` | **KEEP** | JSON 日志 |
| `platform/infrastructure/observability/`（metrics · summary） | **MOVE** | 见 §6-A：它从 `SessionEvent` 派生指标，是**事实的投影**，不是基础设施。这是 3 个循环依赖的根因。建议移到 `agent/context/session/`（方案 C） |
| `platform/infrastructure/{storage,database,messaging,scheduler}`（占位） | **KEEP（位置）** | 注意 `storage` 与会话存储重叠：`JsonlStore` 在 `agent/context/session/store.py`。**Phase 1 必须先定"哪个是通用存储"** |
| `platform/services/registry/container.py`（`ServiceContainer`） | **REMOVE** | 156 行、生产 0 调用、只有测试。项目实际用的是 `Runtime.create` 显式装配 + 构造器注入。**保留它只会让人以为有 DI 容器**。（若坚持保留，则改判 REPLACE：换成真正被 `Runtime` 使用） |
| `platform/services/{resolver,context}`（占位） | **KEEP（位置）** | 已无 `container` 时，这两个是纯占位，不构成债务 |
| `platform/events/`（8 行占位） | **MOVE** | 事件总线在 `agent/kernel/events/bus.py`。两条路：① 把总线搬到 `platform/events`（但 kernel 要用它，会造成 platform→kernel 之外的新边）；② **删掉 `platform/events` 占位**，承认"进程内事件属于 kernel"。推荐 ② |
| `platform/plugins/`（7 个 1 行文件） | **KEEP（位置）+ NEW** | 插件装配现在是 `bootstrap/application.py` 里的静态 `WorldGroup`。若要做真插件（entry-points 已留空），这里就是落点 |
| `platform/bootstrap/application.py`（1,294 行） | **KEEP** | 唯一组合根，入边 0 出边 11——这是分层成立的关键证据 |
| `interfaces/api/app.py`（1,005 行） | **REFACTOR** | 混了四件事：SSE（该做）、审批状态机（→ security）、world 开关（→ bootstrap）、会话标题（→ projection）。见 §6-审批与 §6-4.6 |
| `interfaces/cli/cli.py`（357 行） | **REFACTOR（轻）** | 同样含 `ConsoleApprover`；渲染留下，审批决策逻辑要跟 api 合并到一处 |
| `interfaces/desktop/desktop.py`（663 行） | **KEEP** | 独立的宿主窗口，无测试（需 GUI），改动要人工验 |
| `interfaces/{voice,device_gateway,notifications}`（占位） | **KEEP（位置）** | NEW |

---

## 6. `REPLACE` / `REMOVE` 逐条说明（这几条需要你点头）

| # | 动作 | 对象 | 理由 | 不做的代价 |
|---|---|---|---|---|
| R1 | REPLACE | `agent/intelligence/contracts/meter.py::TokenMeter` | 未接线。改用 provider 返回的 usage 直接累计，或把它接进 loop | "记账"这个词继续名不副实 |
| R2 | REPLACE | `agent/intelligence/routing/registry.py` 的默认适配器构造 | 改成注册表 + 装配处注入具体 provider | 每加一家非兼容厂商都要改 Agent 本体 |
| R3 | REMOVE | `platform/services/registry/container.py` | 生产 0 调用，`Runtime` 用的是显式装配 | 新人会以为项目有 DI 容器，去找不存在的用法 |
| R4 | REMOVE | `agent/context/session/events.py::event_from_json` | 0 引用，反序列化走 `model_validate_json` | 一次误用会得到两套反序列化路径 |

> R3 / R4 属于"确认无用"，但仍**不在本阶段执行**——任务书 §四.7 要求"不擅自修复"。等你确认。

---

## 7. `NEW` 清单（目标架构需要新增的实现）

按"目标架构指定了位置、但没有任何实现"来列。**这是 Phase 1 的候选范围，不是 Phase 1 的承诺。**

| # | 位置 | 要写什么 | 依赖前提 |
|---|---|---|---|
| N1 | `security/approval/` | 审批状态机（挂起 / 等待 / 超时 / 多客户端 / 决定广播） | 先把 `interfaces/api` 的那套搬出来（R-审批） |
| N2 | `security/audit/` | 谁批准了什么、拒绝理由——从 `SessionLog` 派生，不新开事实层 | 无 |
| N3 | `security/sandbox/` | 容器 / 子进程隔离 | `platform/infrastructure/execution` 要开一个后端接口 |
| N4 | `platform/plugins/` | entry-points 发现 + manifest + 生命周期 | 先定"插件 = 世界 + 工具集"还是"插件 = 任意代码包" |
| N5 | `platform/infrastructure/scheduler/` | 定时 / 延迟任务 | 与 `JobManager` 合并还是二选一（先定） |
| N6 | `agent/context/knowledge/` + `retrieval/` | 知识库 / 向量检索 | 无 |
| N7 | `extensions/capabilities/workflows/` | 工作流 / DAG 编排 | 无 |
| N8 | `agent/runtime/orchestration/` | 多 agent / subagent | 无 |
| N9 | `agent/intelligence/{planning,reasoning}` | 规划、显式推理 | 无 |
| N10 | `extensions/integrations/device_protocols/` | 设备协议（蓝牙 / 串口 / MQTT 之外的） | 无 |
| N11 | `interfaces/{voice,device_gateway,notifications}` | 语音、终端设备接入、通知 | 无 |

---

## 8. 与"目标架构逐字对照"的差异表

任务书 §二列了每个分区的子模块。**逐字核对结果：结构 100% 对齐，无一处缺失、无一处多余。**

| 任务书要求 | 实际 | 一致 |
|---|---|---|
| `agent/`：Kernel、Intelligence、Context、Runtime | `agent/{kernel,intelligence,context,runtime}` | ✅ |
| `extensions/`：Capabilities、Worlds、Integrations | `extensions/{capabilities,worlds,integrations}` | ✅ |
| `security/`：Policy、Authorization、Approval、Audit、Sandbox、Identity | `security/{policy,authorization,approval,audit,sandbox,identity}`（+`contracts`） | ✅ |
| `platform/`：Configuration、Infrastructure、Services、Events、Plugins、Bootstrap | `platform/{configuration,infrastructure,services,events,plugins,bootstrap}` | ✅ |
| `interfaces/`：用户与外部设备入口 | `interfaces/{api,cli,desktop,voice,device_gateway,notifications}` | ✅ |
| 根：applications / bundles / profiles / config / data / tests / docs | 全部存在 | ✅ |

**所以这份映射表的价值不在"改目录"，而在"改归属"**：5 个 MOVE 全是"同一职责放错分区"，
6 个 REFACTOR 全是"边界上多知道了一件事"。
