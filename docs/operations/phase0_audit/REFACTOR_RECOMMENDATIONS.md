# REFACTOR_RECOMMENDATIONS — 重构建议、风险与待讨论问题

> 本文件只给建议，**不执行任何改动**（任务书 §四.7）。
> 优先级定义：
> **P0** = 不改会持续产生错误认知或故障风险；
> **P1** = 结构性错位，越晚改越贵；
> **P2** = 清理与一致性。

---

## 1. P0：先修"认知风险"，不是先改代码

### P0-1　崩溃修复实现了但没接线

| 项 | 内容 |
|---|---|
| 现状 | `agent/context/session/repair.py`（149 行）有完整实现，`tests/integration/test_recovery.py` 有 8 处调用；**生产代码 0 调用** |
| 事实 | `JsonlStore` 读日志时会跳过损坏行，但**不会补齐"缺失的 turn 结束事件"**。也就是说"进程在第 3 步被杀"这种最常见的中断，读回来的会话会缺一个 turn 尾巴 |
| 建议 | 在 `JsonlStore` 打开会话（或 `SessionLog` 构造）时调用一次 `repair`，并把"修了什么"写进日志（可观测） |
| 风险 | **中**：repair 会追加事件，若在只读查看（`ua show`）时也触发，会改历史。必须限定"写模式打开时才修" |
| 验证 | 新增一条 e2e：进程内写到一半 `os._exit(1)`，重开后 `turn_end` 存在 |
| 工时 | 小（接线 + 1 条测试） |

**为什么是 P0**：这是唯一一个"文档说有能力、测试说通过、实际不做"的三重错位。它会让人误判恢复能力。

### P0-2　`live` 标记是空的

| 项 | 内容 |
|---|---|
| 现状 | `pyproject.toml` 注册了 `live` marker、`addopts = "-m 'not live'"`，但 `grep -rn "@pytest.mark.live" tests` → **0** |
| 后果 | `README` 与 `tests/README` 里"`pytest -m live` 真实网关冒烟"指向空集合。接真实模型是否还通，没有任何自动化证据 |
| 建议 | 要么补 3~5 条 `live` 用例（真 SSE 分帧 / 粘性 session / usage 口径 / 工具调用往返），要么把"live"从文档与配置里删掉 |
| 风险 | 低（补测试不改产品代码） |
| 工时 | 中（需要真凭据与稳定网关） |

### P0-3　`TokenMeter` 未接线，"记账"名不副实

| 项 | 内容 |
|---|---|
| 现状 | `intelligence/contracts/meter.py` 47 行，生产 0 调用；`README` 与能力地图把"记账"列为已实现 |
| 事实 | 用量来自 provider 每次返回的 `usage`，**没有跨调用的累计口径**；`ua show` 显示的 token 是单次透传 |
| 建议 | 二选一：① 把 `TokenMeter` 接进 loop（每次 LLM 调用后累加，落进事件）；② 删掉它，并把文档里的"记账"改成"透传 usage" |
| 风险 | 低 |
| 工时 | 小 |

---

## 2. P1：结构性错位（越晚改越贵）

### P1-1　`observability` 在 platform，造成 3 个循环依赖

| 项 | 内容 |
|---|---|
| 现状 | `platform/infrastructure/observability/metrics.py` import `agent/context/session/events.py`（反向边）；`agent/context/session/export.py` 又 import 回来（正向）。`extensions/capabilities → platform/infrastructure → agent/context → extensions/capabilities` 成环 |
| 根因 | 指标是**会话事实的投影**，却被归到"技术平台" |
| 建议（推荐 C） | 把 `SessionMetrics` / `summary` 移到 `agent/context/session/`（同层，投影与事实放一起），`platform/infrastructure/observability` 只留"进程级"指标（如执行耗时、日志） |
| 备选 A | observability 改为订阅 `TypedEventBus` 不再 import 事件类型；代价是事件面要补齐（现在只有 13 处 emit） |
| 备选 B | observability 单列坐标并排到 context 之上；代价是"platform 是技术底座"的语义被破坏 |
| 风险 | **高**：`export.py`、`api/app.py`、`desktop` 都拿 `SessionMetrics`；移动会牵动 3 个入口的 import 与测试 |
| 工时 | 中（1 天量级，含测试） |

**这一条必须你拍板走哪个方案**，因为它改变 `platform/` 的语义边界。

### P1-2　审批：协议、发起、实现分居三个分区

| 项 | 内容 |
|---|---|
| 现状 | 协议 `extensions/capabilities/contracts/types.py`；发起 `tools/executor/executor.py:355`；实现 `interfaces/api/app.py:215` + `interfaces/cli/cli.py`；声明归属 `security/approval/`（占位） |
| 建议 | 把**状态机**（挂起 / 等待 / 超时 / 多客户端 / 决定广播）搬进 `security/approval/`；`interfaces` 只保留"怎么问人"（终端提问、HTTP 端点、SSE 推送） |
| 风险 | 中：`api/app.py` 的审批与 SSE 流紧耦合（同一事件循环、同一个 id 表），拆的时候要把"推送"与"决定"分开 |
| 工时 | 中 |

### P1-3　`StrictModel` 放在"模型接入"层

| 项 | 内容 |
|---|---|
| 现状 | `security`、`platform/configuration`、`platform/infrastructure`、`extensions/*` 全都 `from agent.intelligence.contracts.types import StrictModel`，只为 `BaseModel + extra="forbid"` |
| 建议 | 下移到 `agent/kernel/types/`（kernel 已经在用 pydantic：`types/goal.py:28`、`types/todo.py:18`），`intelligence` 从 kernel re-export 保持兼容 |
| 风险 | **低-中**：纯 import 改向，mypy strict 会抓全；但 `test_kernel_depends_on_nothing` 的语义要跟着更新（kernel 仍不依赖项目内模块，只是多了一个"严格基类"职责） |
| 工时 | 小-中（机械改 + 跑测试） |

### P1-4　`interfaces/api/app.py` 承担四件业务

| 项 | 内容 |
|---|---|
| 现状 | 1,005 行里有：SSE（该做）、审批状态机（→ security）、world 开关（→ bootstrap/world 自己的 schema）、会话标题（→ projection，而 projection 未接线） |
| 附加问题 | `app.py:56` 直接 import `home.model.EntityType`——这是**唯一一条 `interfaces → extensions/worlds` 边** |
| 建议 | 按"这是协议还是决策"切：SSE 帧与路由留 api；审批决策 → security；world 开关 → `WorldGroup` 暴露 `available()` / `toggle()`，api 只转发 |
| 风险 | 中：api 有 152 条 e2e 用例覆盖面广，拆分要一条条对 |
| 工时 | 中-大 |

### P1-5　同一职责两处表达（4 组）

| 职责 | 实话住在 | 占位声明住在 | 建议 |
|---|---|---|---|
| 事件总线 | `agent/kernel/events/bus.py` | `platform/events/` | **删 `platform/events` 占位**，承认"进程内事件属于 kernel"；把 `platform/events` 留给"跨进程序列 / 外部事件桥"（若真有那天） |
| 插件装配 | `bootstrap/application.py`（静态 `WorldGroup`） | `platform/plugins/` | **保留占位 + 先定语义**：插件是"世界+工具集"还是"任意代码包"？定完再写，别先写框架 |
| 会话存储 | `agent/context/session/store.py`（`JsonlStore`/`BlobStore`） | `platform/infrastructure/storage/` | 明确 `storage` 是"通用对象存储"（给截图、附件、大输出用），会话日志永远归 context |
| 审批 | `interfaces/{api,cli}` | `security/approval/` | 见 P1-2 |

**这一条不是"错"，是"未定"。** 不定就会在 Phase 1 产出两套并行实现。

---

## 3. P2：清理与一致性

| # | 项 | 建议 | 风险 |
|---|---|---|---|
| P2-1 | `platform/services/registry/container.py`（`ServiceContainer`，156 行，生产 0 调用） | 删。项目用的是 `Runtime.create` 显式装配 | 低：只有 1 个测试文件引用 |
| P2-2 | `agent/context/session/events.py::event_from_json` | 删（0 引用，反序列化走 `model_validate_json`） | 低 |
| P2-3 | `extensions/integrations/mcp/client.py::python_server` | 移到 `tests/fixtures/`（它是测试辅助） | 低 |
| P2-4 | `intelligence/contracts/types.py::message_text` | 要么用起来，要么删；它的 docstring 说"用于日志与 CLI 渲染"，实际 0 调用 | 低 |
| P2-5 | `agent/context/session/projection.py` | 接线（api 用它的标题/计数）或删 | 低-中 |
| P2-6 | `agent/runtime/task/jobs.py`（`JobManager`） | 接线或删。注意 `jobs.py` 里 2 处 `emit` 永不触发 | 中（若删，`handle` 的注释要跟着改） |
| P2-7 | `web` 世界工具数（代码 2 / 旧文档 1） | 改文档，不改代码 | 低 |
| P2-8 | `agent/runtime/execution/` 与 `platform/infrastructure/execution/` 同名 | 在 `runtime/execution/__init__.py` 里写明"这里是执行**控制**，不是执行**能力**"，或改名 `control/` | 低 |

---

## 4. 风险清单（做上面任何一条会影响什么）

| 风险 | 触发点 | 表现 | 缓解 |
|---|---|---|---|
| **e2e 大面积红** | P1-4（拆 api）、P1-1（搬 observability） | `tests/e2e` 152 例里大量引用 `create_app` / `SessionMetrics` | 先跑基线（本报告 §TEST），改完全量重跑；junit 对比，不看退出码 |
| **mypy strict 连锁报错** | P1-3（搬 StrictModel） | 200 文件全量类型检查，import 改向会一次报很多 | 先改定义 + re-export，再逐包改 import，别一步到位 |
| **历史会话读不出来** | P0-1（接 repair） | repair 会追加事件；若在读模式触发会污染日志 | 只在写模式打开时修；加一条"只读会话不被修改"的测试 |
| **两套审批并存** | P1-2 做一半 | api 与 cli 各走一套，超时语义不一致 | 先抽出状态机并让 api 用它，再让 cli 用 |
| **占位包越写越多** | 先写 plugin / events 框架 | 框架没人用，半年后再删一次 | 每个 NEW 都必须绑定一个"谁调用它"的答案，否则不写 |

---

## 5. 待讨论问题（需要你决策，不决策就卡住 Phase 1）

### 架构类（4 条，来自 DEPENDENCY_AUDIT §5）

1. **`observability` 走 A/B/C 哪个方案？**（推荐 C：指标随事实走）
2. **事件总线归 kernel 还是 platform？**（建议归 kernel，`platform/events` 改语义或删）
3. **审批归 security 还是 interfaces？**（建议状态机归 security，渲染归 interfaces）
4. **插件到底是什么？**（"世界+工具集的声明" vs "任意 Python 包"）——不定就不要写 `platform/plugins`

### 口径类（3 条）

5. **`bundle.yaml` 要不要真生效？** 现在仍**没有任何代码读它**（`test_repo_layout` 只验世界名存在）。
   要么写 `bundles/loader.py` 把声明翻成 `WorldGroup` 列表，要么明确"它只是文档"。
6. **`config/*.yaml` 要不要参与加载？** 现在两份模板都明确写着"不参与加载"，真正的配置来源是环境变量 + `profiles/`。
   留着不加载的模板，容易被当成"改这里就生效"。
7. **`repair` / `jobs` / `projection` / `meter` 四件未接线的东西：接线还是删？**
   建议：`repair` 接线（P0-1）、`meter` 接线、`jobs` 与 `scheduler` 二选一、`projection` 接线（api 正需要它）。

---

## 6. 明确**不建议**做的事（防止过度重构）

| 不建议 | 原因 |
|---|---|
| 把 42 个占位包删掉 | 它们是排期表，不是债务。删了 Phase 1 又要重新讨论位置 |
| 给六个世界抽一个 `World` 基类 | D-034 已经否过：世界是目录约定，不是抽象层。抽基类会让 `mobile` 的 20 工具被最弱的公共接口压扁 |
| 把 `JsonlStore` 换成数据库 | 日志即事实、可 `cat`、可回放，是这个项目最硬的资产。换库是另一个项目 |
| 拆成多个 Python 包（monorepo） | 只有一个部署单元，运维成本远大于收益（ARCHITECTURE §4 已论证） |
| 为了"消除循环依赖"把 `metrics` 直接删掉 | 指标是 `ua show` 与 summary 的数据源，删了会丢可观测性。要移，不要删 |
| 现在补 `pytest-cov` 就谈"覆盖率达标线" | 先有数字再谈线。覆盖率线是管理工具，不是质量本身 |

---

## 7. 如果只能做三件事

1. **P0-1 接 `repair`** —— 修掉"三处说法不一致"的那一处，成本最小、收益最直接。
2. **P1-1 定 `observability` 归属** —— 它一个人造了 3 个环，不解决，后面每加一个指标都在加重。
3. **P1-5 给 4 组"两处表达"定生死** —— 不定，Phase 1 一定会写出两套。
