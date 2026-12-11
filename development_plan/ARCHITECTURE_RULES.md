# 架构规则（不可违反的不变量与分层）

> 源码快照 2026-12-11。所有规则均标注**来源**：源码文件/测试/决策编号。
> 任何调整必须先提出方案并经用户批准（原则 10）；本文件只记录现状与建议，不授权改代码。

---

## 1. 十条架构原则 → 落地形态

| # | 原则 | 当前落地（源码证据） | 状态 |
|---|---|---|---|
| 1 | Core 不依赖具体 Agent / World | `core/*` 无 `from universal_agent.agent` / `from universal_agent.app`；`test_layering.py::ALLOWED` 中 kernel/llm/policy/session/execution/observability 均不含 agent 层包 | VERIFIED |
| 2 | Agent 不依赖具体产品 Host | `agent/*` 无 `from universal_agent.app`；`test_layering.py` 禁止 `runtime -> product`、`runtime -> extensions`、`runtime -> memory` | VERIFIED |
| 3 | World 之间保持独立 | `test_worlds_do_not_import_each_other`（AST 扫描）；六个 world 互不 import | VERIFIED |
| 4 | Universal Agent 是唯一跨 World 规划主体 | `Agent._drive`（agent.py:514）单一 loop；world 只注册工具。跨 World 编排能力**尚缺**（G3） | PARTIAL（唯一性成立，能力缺） |
| 5 | Mobile Runtime 不是第二个 Universal Agent | 当前仓库**无 Mobile Runtime 实现**；`.iot/mobile_runtime/M2_*` 仅为设计/审计文档；UA 内 Mobile 由 `AdbMobileStore` + `build_mobile_tools` 承担 | UNKNOWN（实现未落地） |
| 6 | 权限检查独立于模型执行决策 | `Policy.check`（permission.py:126）唯一判定口；`ToolExecutor.run` 在 `_pre_execute` 之后、`_execute` 之前调用；`test_policy.py` 8 项 | VERIFIED |
| 7 | 真实执行结果必须有独立验证证据 | Home `_success`/`_mismatch`（caps.py:128/161）；Mobile `verify.py` 三轴判定 + `ActionResult.status` 五态 | PARTIAL（Fake VERIFIED，真机 UNKNOWN） |
| 8 | SessionLog 是 Agent 事实层，不迁往 Control Plane | `SessionLog.append`（log.py:134）唯一写入口；`JsonlStore` 本地 JSONL；`ProjectionRegistry` 是只读派生视图 | VERIFIED |
| 9 | 优先复用现有代码 | 全部调整方案以"KEEP/MODIFY"为主，`ADD` 均为候选且给出理由 | 设计约束（本任务书遵守） |
| 10 | 架构调整先批准 | `DECISIONS.md` D-001~D-054 记录既有决策；新调整进 `CHANGE_MANAGEMENT/DECISION_LOG.md` 待批准 | 流程约束 |

---

## 2. 五条既有不变量（`docs/MAP.md` §4）

1. **依赖单向**。由 `tests/test_layering.py` 强制，反向即错；顶层不许冒出第 14 个包。
2. **会话日志是唯一事实来源**。模型看到的永远是 `surface` 的投影，不是被改过的历史。
   - 已守住：`system/message` 入院（D-2.1）、预算裁剪记 `context/trimmed`（D-2.3）、压缩记 `compaction` + `surface.replace`。
   - 破口：`inject` 入内存 deque 不落盘（G1）；外部事件无 `external/event` 类型。
3. **一切副作用只能从 `execution/` 出去**。`tools` 不知道是本地、容器还是远端（`core/execution/base.py` 的 `ShellRunner` / `FileSystem` Protocol；`LocalExecution` 路径监狱）。
4. **world 开关只影响模型可见性，不碰后台连接**。关掉不等于断电（`Runtime.set_world_enabled`，runtime.py:726）。
5. **专有目录只允许专有工具写**。`.ua/` 下的技能、日志、补丁不许 `edit_file` 碰。

---

## 3. 分层矩阵（`tests/test_layering.py::ALLOWED`，源码核实）

分组：`core = {kernel, llm, policy, session, execution, observability}` · `agent = {tools, memory, extensions, runtime}` · `app = {worlds, visual, product}`。

| 层 | 允许依赖（含自身） | 关键禁止 |
|---|---|---|
| `kernel` | kernel | 项目内任何其他包 |
| `llm` | kernel, llm | session / tool / agent |
| `session` | kernel, llm, session | runtime / tools / policy |
| `policy` | kernel, llm, policy | tools |
| `execution` | kernel, llm, execution | tools |
| `tools` | kernel, llm, policy, execution, tools | runtime |
| `extensions` | kernel, llm, policy, execution, tools, runtime, extensions | product / worlds |
| `memory` | kernel, llm, policy, execution, tools, runtime, memory | product |
| `observability` | kernel, llm, session, observability | runtime / product |
| `worlds` | kernel, llm, policy, execution, tools, worlds | runtime / session / product / 其他 world |
| `visual` | kernel, llm, policy, execution, tools, visual | runtime / session / product |
| `runtime` | kernel, llm, session, policy, execution, tools, runtime | extensions / memory / product |
| `product` | **全部 13 层** | （无，装配层在顶端） |

**注意**：`extensions` / `memory` 依赖 `runtime` 的唯一理由是 `runtime.prompt.ContextSource` 协议——它们实现/使用这个协议，不是 Agent Loop。runtime **绝不反向依赖**它们（守卫见 test_layering.py:63-64、92-93）。

**FORBIDDEN_EXAMPLES**（抽查守卫，test_layering.py:86-102）：
`session→runtime`、`tools→runtime`、`execution→tools`、`llm→tools`、`policy→tools`、`runtime→extensions`、`runtime→memory`、`runtime→product`、`session→tools`、`worlds→runtime`、`worlds→session`、`worlds→product`、`visual→runtime`、`visual→session`、`visual→product`。

---

## 4. 目录与结构约束

- 顶层只允许 `core/` `agent/` `app/` 三个分组目录（`test_only_grouped_packages_at_top_level`）。
- **不得新增第 14 个包**，也不得新增第四个分组目录。新能力优先落在既有包的模块内。
- 加/删/重命名任何模块，同一次提交必须同步 `docs/MAP.md`（`test_docs_layout.py` 守）与 `docs/ARCHITECTURE.html` 数据块（`test_arch_diagram.py` 守）。**本轮只记录差异，不修改旧文档**。

---

## 5. 运行时契约（行为不变量，源码核实）

| 契约 | 位置 | 说明 |
|---|---|---|
| 先落盘再执行 | `Agent._run_tools`（agent.py:700）：先写 `tool/call` + `tool/start` 并 `flush(durable=True)`，再 `run_batch()` | 崩溃后能判断"这个调用到底跑没跑" |
| assistant 必落盘 | `Agent._drive`（agent.py:514）：`fold_chunks` 后立即 `log.assistant_message()` | 模型说过的每句话都是事实 |
| turn/end 必写 | `Agent._run_turn`（agent.py:331）`try/finally` 与 `except Cancelled` 两条路径都写 `turn_end` | 不变量：任何路径落到 `turn/end` |
| 取消是 BaseException | `Cancelled(BaseException)`（cancel.py:31） | 不被 `except Exception` 吞掉 |
| 一次令牌一次性 | `Agent.run_turn`（agent.py:312-324）：已用过的取消令牌换新 | "取消过一次，会话从此跑不动"被修掉 |
| 授权记忆按 turn 清 | `Agent._run_turn:347` → `executor.begin_turn(turn)` | 上一轮批准开灯不代表这一轮批准 |
| system 单例固定队首 | `fold_surface_nodes`（surface.py:42）、`_admit_system`（agent.py:878） | 压缩不会遮掉规则；前缀缓存可命中 |
| 裁剪单位=消息组 | `ContextBuilder.group_node_units`（context.py:52） | 不切工具对、不丢最后一条 user |
| post-execute 崩溃按原样返回 | `ToolExecutor._post_execute`（executor.py:264） | 副作用已发生，报 error 会诱导模型重试真实动作 |
| pre-execute 在策略之前 | `ToolExecutor.run`（executor.py:131）流水线顺序 | 沙箱改出的路径必须重新判定权限 |
| 并发全或无 | `ToolExecutor.run_batch`（executor.py:303） | 全部 `concurrency_safe` 且全部自动放行才并行（fail-closed，D-020） |
| 删除会话进 `_trash/` | `JsonlStore._delete_sync`（store.py:242，D-027） | 不 `rmtree` |

---

## 6. 与未来 Control Plane 的接入边界（**仅接口，不实现**）

当前项目**有 Host**（CLI / HTTP / Desktop + 装配层 `Runtime`），**没有 Control Plane**。

四条唯一允许的虚线接口（来源：`docs/AGENT_TARGET_ARCHITECTURE.html`；注意其引用的三份边界文档在仓库中不存在，记为 UNKNOWN）：

| 接口 | 职责 | 当前状态 |
|---|---|---|
| `EventSource` | 外部告警/定时/审批结果推进 Agent → 落盘为 `external/event` → 决定唤醒哪个 session | 缺：`inbox.py` 只是内存 deque（G1） |
| `DeviceProvider` | 回答"有什么设备、在哪、是否在线"；**不负责操作**（操作仍由 HomeStore/MobileStore 承担） | 缺：设备类型硬编码在 `Runtime.create` |
| `ConfigProvider` + `PolicyProvider` | 提供配置与策略的**来源**；判定逻辑/prompt/World 契约不变 | 部分：`Settings.load` / `Policy(mode, rules)` 本地来源 |
| `ProjectionReader` | 读 Agent 派生视图（会话状态/用量/计划），不拷贝日志、不反向写入 | 部分：`ProjectionRegistry` + `/worlds` + `/usage` 已具备只读投影雏形 |

**禁止提前实现**：设备台账、账号/组织、统一策略下发执行、集中监控写入、日志集中拷贝。这些属于未来独立进程。

混合点现状：宿主层 `runtime.py`（具体设备类型）、`api.py`（Home 专属路由）。`core/` 与 `agent/runtime/` 已被机器守门禁止依赖它们——这是对未来最有利的位置，**不要挪动这个边界**。

---

## 7. 允许的架构变化 vs 禁止范围

| 变化 | 允许？ | 条件 |
|---|---|---|
| 在既有包内新增模块（如 `agent/runtime/pause.py`） | 允许 | 同步 MAP + ARCHITECTURE.html；通过 test_layering |
| 给 `InboxItem` 加结构化 payload | 允许（P5） | 先评审事件类型闭集扩展；不改 loop 对外签名 |
| 新增 `external/event` / `agent/paused` 事件类型 | 允许（P5） | 扩展闭集需评审；`repair.py` 同步处理 |
| 新增跨 World 编排（能力目录/分发/汇总） | 允许（P4） | 不引入第二 Planner；不改 World Protocol；不 import 彼此 |
| 让 World 直接 import Agent / session / product | **禁止** | test_layering 会红 |
| 把 SessionLog 迁到中台 | **禁止** | 原则 8 |
| 引入 Mobilerun / 第二个 Universal Agent | **禁止** | 原则 5、约束 8 |
| 统一 Home/Mobile Store 接口形状 | **禁止** | 有意差异（D-043、`mobile/caps.py:7-17`） |
| 修改既有公共接口签名 | 需批准 | 进 DECISION_LOG 评审 |
| 降低现有测试断言 | **禁止** | agent_readiness 通用门槛 |

---

## 8. 变更流程

1. 任何架构调整先写进 [`CHANGE_MANAGEMENT/DECISION_LOG.md`](CHANGE_MANAGEMENT/DECISION_LOG.md) 的「待批准」区。
2. 用户批准后，在对应 `TASKS/` 任务中登记依赖与回滚方案。
3. 实施时保持本文件的规则表与 `tests/test_layering.py` 同步；**不得为了让代码过而放宽守门**。
4. 实施状态登记到 [`CHANGE_MANAGEMENT/IMPLEMENTATION_STATUS.md`](CHANGE_MANAGEMENT/IMPLEMENTATION_STATUS.md)。
