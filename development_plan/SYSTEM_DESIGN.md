# 系统目标架构设计（PHASE 0-B）

> 快照 2026-12-11。**在现有工程基础上设计，不为追求架构整齐而重写。**
> 每一项调整都按六问展开：当前实现 → 限制 → 为什么必须调整 → 推荐目标 → 迁移成本 → 兼容性风险 → 可否不调整。
> 标注 `候选` 的内容是设计建议，**尚未实现**；标注 `UNKNOWN` 的是证据不足。

---

## 0. 一句话目标形态

```
One Agent Type + One Agent Runtime + Many Worlds

Universal Agent（唯一规划大脑 = 现有 Agent._drive + 待补的跨 World 编排）
    ├── Core：kernel / llm / policy / session / execution / observability（基础能力，无智能体概念）
    ├── Agent：tools / memory / extensions / runtime（智能体本体，不知道产品在哪个壳里）
    ├── World：home / mobile / music / news / web / computer（能力描述 + 状态观察 + 动作执行）
    ├── Host：product（装配 + CLI/HTTP/Desktop 三入口）
    └── [未来] Control Plane：独立进程，四条虚线接口接入，不侵入 Agent
Mobile Runtime = World 内的执行器，**不是**第二个 Universal Agent
```

**关键判断**：当前架构已经非常接近目标。真正需要"建设"的不是重新分层，而是**补五个能力空白**：①完成判定 ②token/超时治理 ③记忆更新 ④跨 World 编排 ⑤长期运行（外部事件落盘 + pause/resume）+ 一个 Mobile Runtime 执行器。**没有一项要求推翻现有分层**。

---

## 1. Core 的最终职责

| 项 | 内容 |
|---|---|
| 当前实现 | 6 包：kernel（取消/时钟/容器/事件/错误/ID/goal/todo）、llm（7 种 chunk 契约+适配器）、policy（三态判定）、session（事实层）、execution（路径监狱+子进程）、observability（日志+指标） |
| 限制 | 缺事前 token 估算（G7）；turn 级超时不在 core（G10）；`external/event` 事件类型不存在（G1）；Session 的 `repair` 不认识 pause 状态 |
| 为什么调整 | Core 是唯一可被 Agent 与未来 Control Plane 共同依赖的稳定层；判定、事实、副作用出口必须保持唯一 |
| 推荐目标 | **保持 6 包不变**；在 llm/meter.py 增 `estimate()` 候选方法；session/events.py 扩展闭集加 `external/event`、`agent/paused`（经评审）；execution 保持唯一副作用出口 |
| 迁移成本 | 低（新增方法/事件类型，不改公共签名） |
| 兼容性风险 | 事件闭集扩展会让 `repair.py` / `projection.py` 的穷举分支需要处理新值——必须同步补 |
| 可否不调整 | token/超时可不调整（P1 降级为"已知限制"）；但 `external/event` 若不调整，长期运行无从建起 |

**不可做**：Core 不得 import 任何 `agent.*` / `app.*`（原则 1，`test_layering` 强制）。

---

## 2. Agent 的最终职责

| 项 | 内容 |
|---|---|
| 当前实现 | `Agent`（agent.py:163）单类承担 turn/step 循环、上下文装配、模型调用、工具执行编排、事件落盘；规划由模型写 todo/goal 完成，无独立 Planner 类 |
| 限制 | 完成判定靠"模型还调不调工具"（G8）；跨 World 无规划/分发/汇总（G3）；无 pause（G2） |
| 为什么调整 | "Universal Agent 是唯一跨 World 规划主体"这条原则要求规划能力在 Agent 内聚合，但**不要求新增 Planner 类**——模型仍是规划引擎，runtime 需要的是"完成判定策略可插拔"与"跨 world 任务状态投影" |
| 推荐目标 | 保持 `Agent` 单类；新增可插拔的 **turn-stopping 策略**（挂 `agent/turn-stopping` stage，候选）与 **跨 World 任务协调器**（纯投影 + 分发，候选）；**不引入第二个 Planner 类** |
| 迁移成本 | 中（stage handler + 投影；loop 主体不动） |
| 兼容性风险 | 完成判定策略若与 `max_steps` 冲突，须明确优先级（建议：`max_steps` 为硬上限，策略在每步后判定） |
| 可否不调整 | G8 可不调整（作为已知限制）；G3 不可不调整——"通用"与"工具箱"的分界线就在这里 |

**关键决策（D 系列）**：`DECISIONS.md` D-038 "Profile 实验：Agent 是一个，装配是数据" 已确立单 Agent 类型。本设计延续：Profile 是数据，`Runtime.agent(profile=...)` 装配不同工具集，**不产生第二个 Agent 类**。

---

## 3. Runtime 的最终职责（Agent Runtime）

| 项 | 内容 |
|---|---|
| 当前实现 | `agent/runtime/` 9 模块：agent（loop）、inbox、prompt、agents_md、context、compact、drift、jobs、events |
| 限制 | inbox 内存不落盘（G1）；无 pause/resume（G2）；turn/LLM 无超时（G10）；并发隔离单进程（G9） |
| 为什么调整 | Runtime 是"人在环里"的唯一入口，外部事件与长任务治理必须在这里落地才能守住事实层 |
| 推荐目标 | inbox 加结构化 payload + `external/event` 落盘；新增 `agent/runtime/pause.py`（候选，checkpoint 为事件）；`AgentConfig` 增 turn/LLM 超时字段（候选）；并发锁外置（P5，候选） |
| 迁移成本 | 中-高（pause/checkpoint 涉及事件闭集、repair、API 端点三处） |
| 兼容性风险 | 事件闭集扩展 + resume 幂等是关键风险点；必须配套 A2 全套验收（pause→重启→resume 不重跑） |
| 可否不调整 | 最小可用系统可不调整；但任务书 P5 明确要求，属目标形态的一部分 |

**边界**：Runtime 不 import extensions / memory / product（`test_layering` FORBIDDEN）；extensions/memory 依赖 runtime 只为 `ContextSource` 协议。

---

## 4. Tool System 的最终职责

| 项 | 内容 |
|---|---|
| 当前实现 | `ToolDefinition` + `ToolRegistry` + `ToolExecutor`（10 步流水线）+ stages + spill + builtin（files/shell/todo/goal/task） |
| 限制 | 三个 stage 生产 handler 为 0（G6）；全量 schema 都发（无按需发现）；工具失败无自动替代策略 |
| 为什么调整 | stage 是"可组合、能拒绝的统一缝"——沙箱改参、MCP 前置策略、审计钩子都需要它；零件和测试已在，只差接线 |
| 推荐目标 | **优先只做接线**：把现有 `Policy` / 路径监狱接到 `tools/pre-execute` 作为生产 handler（候选）；按需发现与自动替代列为 P2+ 优化 |
| 迁移成本 | 低（接线，不改协议） |
| 兼容性风险 | handler 改参必须重新走 Policy（流水线顺序不可变）；post-execute 崩溃不得报失败 |
| 可否不调整 | 技术可不调整（功能靠直接调用生效），但"可扩展"停留在 API 层——架构风险，建议 P1 做最小接线 |

---

## 5. Policy 的最终职责

| 项 | 内容 |
|---|---|
| 当前实现 | `Policy.check(tool, arguments, danger) -> Decision(allow/deny/ask)`；`DangerLevel` 三级；`Rule` glob 最后匹配者胜；无 approver → fail-closed |
| 限制 | 只能放行/拒绝，不能在 pre-execute 改参；策略来源是本地 `Settings`，无外部 provider |
| 为什么调整 | 原则 6 要求"权限检查独立于模型执行决策"——这一点**已经成立**，不要为了"更强策略"把它和模型判断混在一起 |
| 推荐目标 | **保持判定逻辑不变**；未来 Control Plane 只提供 `PolicyProvider` 作为**来源**（候选接口），判定仍在 `Policy.check`；人工接管流程在 P5 补齐 |
| 迁移成本 | 低（只加来源接口）；人工接管中 |
| 兼容性风险 | 策略来源可替换后，必须保证"写进日志的档位就是真正生效的档位"（`_run_turn` 从 executor.policy.mode 读，不从调用方传） |
| 可否不调整 | 判定逻辑**可以不调整**（已 VERIFIED）；只加接口来源，不动核心 |

---

## 6. Session / Memory 的边界

| 项 | 内容 |
|---|---|
| 当前实现 | Session：`SessionLog`（唯一写入口）+ `JsonlStore` + `surface` + `projection` + `repair`，本地 JSONL；Memory：`MemoryStore`（JSONL 追加）+ `MemorySource`（进 system）+ write/search 工具 |
| 限制 | Memory 无 update/forget（G5）；Session 的 `repair` 不认识暂停/外部事件；`ProjectionRegistry` 只读但无跨 World 任务投影 |
| 为什么调整 | 原则 8：SessionLog 是 Agent 事实层，**不能迁到 Control Plane**；Memory 是跨会话笔记，与 Session（单会话事实）边界清晰，不能混 |
| 推荐目标 | Session 保持本地事实层；Memory 加 `update/forget` 事件（候选，工具危险等级 WRITE）；跨 World 状态做**新投影**（从 todo/tool 事件折出，不引入第二份可变状态） |
| 迁移成本 | Memory 低；跨 World 投影中 |
| 兼容性风险 | Memory 更新/遗忘必须事件化，否则重启后状态不一致；投影是只读派生，禁止反向写入 |
| 可否不调整 | Memory 更新可不调整（已知限制）；但冲突事实持续污染 prompt，建议 P1 做 |

**边界声明**：Control Plane 通过 `ProjectionReader` 读派生视图，**不拷贝日志、不反向写入**（目标架构 HTML §bridge）。

---

## 7. World 的统一约定

| 项 | 内容 |
|---|---|
| 当前实现 | 每世界六件套：`model.py`（领域模型）/ `caps.py`（能力声明）/ `seam.py`（provider 接缝）/ `providers/` / `tools.py` / `fake.py`。Home 用 `HomeStore` Protocol，Mobile 用 `MobileStore` Protocol，Web/Music/News 用 `*Seam` 注册表 |
| 限制 | Computer World 只有 `__init__.py`（空壳）；跨 World 无能力协商语义；真机行为 UNKNOWN |
| 为什么调整 | 原则 3（World 独立）必须守住；但"统一约定"指**约定形状**（能力声明 + 观察 + 动作 + 验证 + fake），**不是统一接口类型** |
| 推荐目标 | 保留三种既有形态（Protocol / Seam）；新增"能力声明"字段到 `WorldGroup`（能解决什么类型问题、读/写、前置观察）——只扩展 `/worlds` 投影字段；Computer World 补契约（P3） |
| 迁移成本 | 低（扩展投影字段）；Computer World 契约中 |
| 兼容性风险 | **不可统一 Home 与 Mobile 的 Store 形状**（同步/异步 observe 差异是刻意的，D-043、`mobile/caps.py:7-17`） |
| 可否不调整 | 不改 World 内部实现；只加能力声明字段与验证证据 |

**统一约定清单（建议写进各 World README）**：
1. 声明能力（能看什么、能做什么、危险等级）
2. 观察（`observe()`，形状自定）
3. 动作（写操作前后各观察一次）
4. 验证（独立 verdict / `ActionResult.status` 五态 + 证据）
5. Fake 实现（与契约一致，可离线测）
6. "已验证 / 未验证"状态表（G4）

---

## 8. Mobile Runtime 的边界

| 项 | 内容 |
|---|---|
| 当前实现 | UA 内：Mobile World（`caps.py` + `adb.py` + `verify.py` 等）直接驱动 `AdbMobileStore`；**无独立 Mobile Runtime 实现**。Open-AutoGLM 的审计与设计在 `.iot/mobile_runtime/M2_*`（文档，非代码） |
| 限制 | Open-AutoGLM 76 项能力仅 14 可直接用；无暂停/恢复/步内取消；全局单例；需专用 Python 环境 |
| 为什么调整 | 任务书要求"Mobile World 真实任务闭环"；原则 5 要求它不是第二个 Universal Agent |
| 推荐目标 | 在 Mobile World 下建执行器（候选）：`TaskManager / PolicyEngine / ExecutionController / VerificationEngine / StateStore / OpenAutoGLMAdapter`，**独立进程**，从 `PhoneAgent + step()` 接入，由 UA 的 `MobileStore` 统一对外 |
| 迁移成本 | 高（进程管理 + IPC + 专属环境 + PATH 注入） |
| 兼容性风险 | K1-K6 六条硬约束（`.iot/mobile_runtime/M2_WRAPPER_DESIGN.md`）：依赖缺失、adb 不在 PATH、4 处硬编码 "adb"、模型调用无 timeout、模块级全局、`main.py` 两道硬门槛。**不得引入 Mobilerun，不得重复开发已有 Open-AutoGLM 能力** |
| 可否不调整 | 最小系统可用 adb 直连；但"真实任务闭环"要求可托管的执行器，任务书 P2 明确要求 |

**Mobile Runtime 不是 Universal Agent 的判定标准**：
- 它只接受 UA 下发的结构化任务，按步执行并回传验证证据；
- 它**不做**跨 World 规划、不改 system prompt、不持有 SessionLog；
- 它的状态是执行态（step_count / 快照），不是对话事实。

---

## 9. Host 的职责

| 项 | 内容 |
|---|---|
| 当前实现 | `app/product/` 9 模块；`Runtime.create` 装配一切；CLI / HTTP（FastAPI+SSE）/ Desktop（uvicorn + Edge `--app`）三入口 |
| 限制 | `api.py` 有 Home 专属路由（`/home/action`）；`runtime.py` 有具体设备类型——与未来中台混合的开端 |
| 为什么调整 | Host 是唯一允许知道"这是产品"的层，装配职责正确；但设备专属路由不应向 core/agent 渗透 |
| 推荐目标 | **保持装配层职责**；新增入口统一走 session_id 路由（外部事件按 session 分发，不按 world 名）；Home 专属路由保留但标注为"当前宿主便利入口" |
| 迁移成本 | 低 |
| 兼容性风险 | 外部事件路由若用 world 名会被 `test_inbound` A1-6 判失败；必须用 session_id |
| 可否不调整 | 可不调整（Host 现状已符合原则 2、3） |

---

## 10. Universal Agent 跨 World 协作的边界

| 项 | 内容 |
|---|---|
| 当前实现 | 六 World 工具注册进同一 `ToolRegistry`（runtime.py:213-490），模型凭 schema 自选；`WorldGroup` 只做列/开关；无编排（G3） |
| 限制 | 多 world 任务的进度/失败补偿/汇总全靠模型在上下文里记；长任务一定丢 |
| 为什么调整 | 这是"通用智能体"与"带很多工具的 Agent"的**唯一分界线**（agent_readiness Q8/G3） |
| 推荐目标 | 在 Agent 内做（候选）：①能力目录（扩展 `/worlds` 投影）②任务分发（子任务 → 工具，跟踪 tool_call_id → 结果映射）③跨 World 状态投影（从 todo/tool 事件折出，不引入第二份可变状态）④汇总事件 ⑤部分完成标记（物理世界不可回滚） |
| 迁移成本 | 中-高 |
| 兼容性风险 | **不得让 World 互相 import**；不得引入第二 Planner；失败补偿只标记"部分完成"，不假装回滚 |
| 可否不调整 | 不可——P4 的核心内容 |

**跨 World 协作的三条铁律**：
1. 规划主体只有一个（Universal Agent）；World 只提供能力声明与执行。
2. 状态来自事件投影，不建第二份可变状态（守住"模型可见 ⟺ 已记录"）。
3. 物理世界动作不可回滚，失败时显式标注部分完成，不静默吞掉。

---

## 11. 未来 Control Plane 的独立接入边界（**仅接口，不实现**）

当前项目**有 Host、没有 Control Plane**（目标架构 HTML §note）。四条款是"独立"的全部含义：

| 接口 | 方向 | 当前状态 | 本轮动作 |
|---|---|---|---|
| `EventSource` | CP → Agent | 缺（inbox 内存） | 只定义契约，P5 实现落盘 |
| `DeviceProvider` | CP → Agent（只读查询） | 缺 | 只定义契约；**不负责操作** |
| `ConfigProvider` + `PolicyProvider` | CP → Agent（来源） | 部分（本地 Settings/Policy） | 只定义契约；判定逻辑不动 |
| `ProjectionReader` | Agent → CP（只读） | 部分（ProjectionRegistry） | 只定义契约；不拷贝日志 |

**明确禁止提前做的**：设备台账、账号/组织、统一策略下发执行、集中监控写入、日志集中拷贝。它们属于未来独立进程，接入点是 process boundary，**不是 Agent 内部的新层**。

**UNKNOWN**：目标架构 HTML 引用的 `AGENT_CONTROL_PLANE_BOUNDARY.md`、`AGENT_ARCHITECTURE_AUDIT.md`、`AGENT_DECOUPLING_RECOMMENDATIONS.md` 三份文档在仓库中不存在。本设计只依据 HTML 正文与源码，不依据这三份缺失文档。

---

## 12. 调整清单汇总（按"是否可不调整"排序）

| # | 调整 | 可否不调整 | 优先级 | 批准需求 |
|---|---|---|---|---|
| A1 | stage 生产接线（G6） | 技术可不调，架构风险 | P1 | 否（既有 stage 上挂 handler） |
| A2 | Memory update/forget（G5） | 可不调 | P1 | 否（新工具 + 事件） |
| A3 | token 估算（G7）+ turn/LLM 超时（G10） | 可不调 | P1 | 否 |
| A4 | 完成判定策略可插拔（G8） | 可不调 | P1 | 否（挂 stage） |
| A5 | Mobile Runtime 执行器 | 最小系统可不调 | P2 | **是**（新进程 + IPC，属扩大范围） |
| A6 | 其他 World 真实验证 + Computer 契约 | 可不调 | P3 | 否 |
| A7 | 跨 World 编排（G3） | 不可不调 | P4 | **是**（新协调器，需确认不违反原则 4） |
| A8 | 外部事件落盘（G1） | 不可不调（长期运行前提） | P5 | **是**（扩事件闭集） |
| A9 | pause/checkpoint（G2） | 不可不调 | P5 | **是**（扩事件闭集 + API） |
| A10 | 多进程并发隔离（G9） | 可不调（单 worker 下） | P5 | 是（外置锁） |

**需用户批准的架构调整**：A5、A7、A8、A9（扩大范围 / 新组件 / 扩公共事件闭集）。这些在 [`CHANGE_MANAGEMENT/DECISION_LOG.md`](CHANGE_MANAGEMENT/DECISION_LOG.md) 的「待批准」区登记，**未批准前不得实现**。

**明确不做的调整**（避免过度设计）：
- 不重构 World 契约（Home/Mobile 差异是真实差异）
- 不把 SessionLog 搬去中台
- 不引入 Planner 类替代模型规划
- 不统一 Home/Mobile Store 形状
- 不做 PTC / JS 沙箱（`tools/execute` 钩子未接，且需沙箱）
- 不做 live 测试造假
- 不提前实现 Control Plane 六项能力
