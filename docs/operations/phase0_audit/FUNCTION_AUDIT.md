# FUNCTION_AUDIT — 功能实现情况

> 判定方法（**不看文件名**）：
> 1. `ast` 解析每个模块的顶层类与函数（`.ua/audit/scan.py`）；
> 2. 用 AST 收集"谁真的引用了这个符号"（注释与 docstring 里的名字**不算**）；
> 3. 从 16 个入口点做 import 闭包，判断模块**是否可达**（`.ua/audit/reach.py`）；
> 4. 引用计数为 0 的，逐个打开代码确认是死代码、测试辅助、还是框架回调。
>
> 五档定义：
> **已实现** = 有实现且生产链路可达；**部分** = 主路径通，约定未落地；
> **占位** = 只有 `__init__.py` 的说明；**未实现** = 连位置都没有；
> **未接线** = 实现完整、有测试，但生产代码不调用它。

---

## 1. 总览：15 个坐标的实现状态

| 坐标 | 状态 | 已实现 | 部分 / 未接线 | 占位 |
|---|---|---|---|---|
| `agent/kernel` | **已实现** | `types/`（ids · cancel · goal/todo 契约）· `events/bus.py`（三档派发）· `exceptions/` | — | `contracts/` |
| `agent/intelligence` | **已实现（主路径）** | `contracts/`（types · adapter · fold）· `providers/openai_compat.py` · `routing/`（registry · retry）· `prompting/prompt.py` | `contracts/meter.py` **未接线** | `providers/{deepseek,ollama,openai,qwen}` · `planning/` · `reasoning/` |
| `agent/context` | **已实现（主路径）** | `session/`（log · store · events · surface · commands · goal · export）· `builder/`（builder · compact · agents_md · profiles）· `memory/providers/store.py` | `session/repair.py` **未接线**、`session/projection.py` **未接线**、`surface.fold_surface_detailed` · `builder.group_units` 仅测试 | `knowledge/` · `retrieval/` · `user_context/` · `contracts/` · `memory/strategies/` |
| `agent/runtime` | **已实现（主路径）** | `agent_loop/loop.py`（847 行）· `agent_loop/drift.py` · `agent/inbox.py` · `state/events.py` | `task/jobs.py`（`JobManager`，146 行）**未接线** | `execution/` · `orchestration/` · `planning/` |
| `extensions/capabilities` | **已实现** | `tools/`（registry · executor · stages · spill + `definitions/` 内置工具）· `skills/`（skill · install） | `tools/definitions/` 与 `contracts/` 的边界仍在演化（见 §6） | `workflows/` |
| `extensions/worlds` | **5 个世界已实现，1 个空壳** | `mobile`（20 工具 · 9,081 行）· `home`（7）· `music`（3）· `news`（1）· `web`（2） | — | `computer/`（9 行说明）· `contracts/` |
| `extensions/integrations` | **已实现** | `mcp/client.py`（stdio 客户端）· `external_apis/connector.py`（声明式 HTTP） | — | `device_protocols/` · `contracts/` |
| `security` | **部分**（1/7） | `policy/permission.py`：4 档 + glob 规则 + `Decision` | 审批协议住在 `extensions/capabilities/contracts`，实现住在 `interfaces`（见 §5.3） | `approval/` `audit/` `authorization/` `sandbox/` `identity/` `contracts/` |
| `platform/configuration` | **已实现** | `config.py`（54 个 `UA_*` 键 + 校验） | — | — |
| `platform/infrastructure` | **部分** | `execution/`（本地执行 · 进程组 · 输出截断 · handles）· `logging/` · `observability/`（metrics · summary） | — | `storage/` `database/` `messaging/` `scheduler/` |
| `platform/services` | **未接线** | `registry/container.py`（`ServiceContainer`，156 行） | 生产 0 调用，只有 `tests/unit/test_kernel_container.py` | `resolver/` · `context/` |
| `platform/events` | **占位** | — | **事件总线实际在 `agent/kernel/events/bus.py`** | 整区（8 行） |
| `platform/plugins` | **占位** | — | 插件装配实际由 `platform/bootstrap/application.py` 静态完成 | 整区（7 个 1 行文件） |
| `platform/bootstrap` | **已实现** | `application.py`（1,294 行）：`Runtime.create` · `WorldGroup` · 工具装配 · 会话装配 | — | — |
| `interfaces` | **已实现** | `api/app.py`（1,005 行，SSE + 审批轮询）· `cli/cli.py`（357 行，Typer）· `desktop/desktop.py`（663 行，pywebview） | `api/app.py` 承担了较多业务（见 §5.4） | `voice/` `device_gateway/` `notifications/` |

**一句话**：主链路（对话 · 工具 · 会话 · 权限 · 六个世界 · 三种入口 · 装配）是**真的实现**；
42 个占位包、4 个未接线模块、1 个空壳世界是"位置先占好，实现还没到"。

---

## 2. 已实现的功能（生产可达，有测试）

| 功能 | 证据 | 工具/接口规模 |
|---|---|---|
| 一轮对话循环 | `agent/runtime/agent_loop/loop.py`（`Agent`，27 方法，`_drive` 主循环） | — |
| 输入三通道 + 打断 | `agent/runtime/agent/inbox.py`（`SteeringInbox`，turn/step 两级） | API 4 个端点（send/stream/steer/inject/cancel） |
| 上下文装配与压缩 | `agent/context/builder/builder.py` + `compact.py` + `agents_md.py` | — |
| 会话事实（JSONL） | `agent/context/session/log.py` + `store.py`（`JsonlStore` / `BlobStore`） | — |
| 崩溃后修复 | `agent/context/session/repair.py`（149 行） | **未接线**（见 §3） |
| 跨会话记忆 | `agent/context/memory/providers/store.py`（`MemoryStore`） | 1 工具 `memory` |
| 模型接入 | `agent/intelligence/providers/openai_compat.py` + `routing/{registry,retry}` | 流式 chunk / 重试 / 路由 |
| 工具执行 | `extensions/capabilities/tools/executor/executor.py`（权限 / 超时 / 取消 / 归因 / 大输出落盘） | 54 个 `ToolDefinition` |
| 权限判定 | `security/policy/permission.py`；**真参与执行前检查**：`executor.py:174` 预检、`:329` 执行前二次判定 | 4 档（ask/allow/readonly/deny） |
| 审批 | 协议 `ApprovalRequest`/`ApprovalOutcome`；实现 `interfaces/api/app.py:215` + `interfaces/cli/cli.py` | 2 套实现 |
| Skill | `extensions/capabilities/skills/skill.py` + `install.py`（`SkillRegistry`） | CLI `ua skills` |
| MCP | `extensions/integrations/mcp/client.py`（stdio，分页，非文本内容块保留） | 动态发现工具 |
| Connector | `extensions/integrations/external_apis/connector.py`（声明式 HTTP） | 声明式 |
| 六个世界 | `mobile` 20 · `home` 7 · `news` 1 · `music` 3 · `web` 2 · `computer` 0 | 33 个世界工具 |
| CLI | `interfaces/cli/cli.py`，7 个命令（chat/run/sessions/show/export/tools/skills） | Typer |
| HTTP API | `interfaces/api/app.py`，SSE 帧带类型标签，审批轮询 | FastAPI |
| 桌面窗口 | `interfaces/desktop/desktop.py`（pywebview） | — |
| 事件分发 | `agent/kernel/events/bus.py`（`emit` / `serial` / `waterfall` 三档） | **13 处 emit，4 处订阅** |
| 装配 | `platform/bootstrap/application.py`（`Runtime.create`） | 唯一组合根 |

### 事件机制的真实使用面

| 发布点 | 次数 | 订阅点 | 次数 |
|---|---:|---|---:|
| `agent_loop/loop.py`（turn/step/tool/chunk/retry） | 10 | `interfaces/cli/cli.py`（chunk / tool_start / tool_finish） | 3 |
| `agent/runtime/task/jobs.py` | 2 | `interfaces/api/app.py:532`（SSE 转发） | 1 |
| `interfaces/api/app.py:emit(EVENT_NOTICE)` | 1 | — | — |

> `jobs.py` 那 2 处 emit **永远不会触发**，因为 `JobManager` 没有被装配（见 §3）。

---

## 3. 「实现完整但生产不调用」——4 个模块 + 4 个符号

这是本次审计最重要的功能结论：**代码写完了、测试也过了，但产品里没有任何路径会走到它。**

| 模块/符号 | 行数 | 生产引用 | 测试引用 | 应当是做什么的 |
|---|---:|---|---|---|
| `agent/context/session/repair.py` | 149 | **0** | `tests/integration/test_recovery.py`（8 处） | **崩溃后的日志修复**。`repair(log)` 会补齐缺失的 turn 结束事件、修正半截工具调用 |
| `agent/runtime/task/jobs.py`（`JobManager`） | 146 | **0** | `tests/unit`、`tests/integration` | 后台任务管理（启动 / 查询 / 取消） |
| `platform/services/registry/container.py`（`ServiceContainer`） | 156 | **0** | `tests/unit/test_kernel_container.py`（5 处） | 依赖注入容器（父子作用域） |
| `agent/intelligence/contracts/meter.py`（`TokenMeter`） | 47 | **0** | 1 处 | token 记账 |
| `agent/context/session/projection.py`（`ProjectionRegistry` + `default_registry()`） | 104 | **0** | 1 处 | 会话投影（title / status / message_count） |
| `agent/context/session/surface.py::fold_surface_detailed` | — | **0**（`fold_surface` 才是主用） | 1 处 | 带诊断信息的折叠结果 |
| `agent/context/builder/builder.py::group_units` | — | **0** | 2 处 | 按"消息单元"分组 |
| `extensions/integrations/mcp/client.py::python_server` | — | **0** | 1 处 | 测试辅助：起一个 Python 写的 MCP server（**测试辅助函数住进了生产模块**） |

**注意两件事**：

1. **`repair` 未接线不等于崩溃恢复不可用。** `JsonlStore` 读取时会跳过损坏行（`test_recovery.py` 覆盖），
   但"补齐缺失的 turn 结束事件"这件事**没有任何生产调用点在做**。这是"会话事实层"的一个真实缺口，
   而不是"没有这个功能"。
2. `TokenMeter` 未接线意味着**没有跨调用的 token 累计口径**——用量靠 provider 每次返回的 usage 直接透传。
   `README` 里"记账"这一项目前名不副实。

---

## 4. 占位模块（42 个包，约 60 行）

这些包**有位置、有说明、没有实现**。列出以便 Phase 1 排期，**不代表设计错误**。

| 坐标 | 占位子包 | 说明里的承诺 |
|---|---|---|
| `agent/context` | `knowledge/` `retrieval/` `user_context/` `contracts/` `memory/strategies/` | 知识库 / 检索 / 用户画像 / 上下文契约 / 记忆策略 |
| `agent/intelligence` | `planning/` `reasoning/` 及 4 家 provider 包 | 规划、推理、按厂商拆 provider |
| `agent/kernel` | `contracts/` | kernel 级公共契约 |
| `agent/runtime` | `execution/` `orchestration/` `planning/` | 执行器抽象、多 agent 编排、规划 |
| `extensions/capabilities` | `workflows/` | 工作流 / DAG |
| `extensions/integrations` | `device_protocols/` `contracts/` | 设备协议、集成契约 |
| `extensions/worlds` | `computer/` `contracts/` | 电脑操作世界、World 统一契约 |
| `interfaces` | `voice/` `device_gateway/` `notifications/` | 语音、终端设备接入、通知推送 |
| `platform` | `events/` `plugins/*` `infrastructure/{storage,database,messaging,scheduler}` `services/{resolver,context}` | 事件、插件、存储、数据库、消息、调度、服务解析 |
| `security` | `approval/` `audit/` `authorization/` `sandbox/` `identity/` `contracts/` | 审批通道、审计、授权、沙盒、身份 |

> 其中 **`platform/events/` 与 `platform/plugins/` 的占位最需要澄清**：
> 它们不是"待做的新东西"，而是**已经存在的东西住在别处**——
> 事件总线在 `agent/kernel/events/`，插件装配在 `platform/bootstrap/application.py`。
> 这属于"同一职责两处表达"，见 `DEPENDENCY_AUDIT.md` §5。

---

## 5. 部分实现 / 需要判断的四处

### 5.1 `security` 只有 1/7 有实现

`security/policy/permission.py`（176 行）承担了全部安全判定：4 档模式 + glob 规则 + `Decision`。
其余 6 个子包是占位。**它确实参与了执行前检查**（`executor.py:174`、`:329` 两处 `self._policy.check(...)`），
不是"写了不用的装饰"。

### 5.2 审批协议与实现在三个分区

| 环节 | 位置 |
|---|---|
| 协议（`ApprovalRequest` / `ApprovalOutcome`） | `extensions/capabilities/contracts/types.py` |
| 发起 | `extensions/capabilities/tools/executor/executor.py:355` |
| 实现 1 | `interfaces/api/app.py:215`（`async def approve`，轮询 + 等待表） |
| 实现 2 | `interfaces/cli/cli.py`（`ConsoleApprover`，终端问一句） |
| 声明归属 | `security/approval/__init__.py`：「用户审批通道：预留（当前三处审批实现分散在入口层）」 |

**这是自认的事实，不是审计的新发现**——但它是 Phase 1 的必答题：审批属于安全体系还是交互层。

### 5.3 `platform/infrastructure` 只有 3/7 有实现

`execution/`（1,060 行里的大头）、`logging/`、`observability/` 有实现；
`storage/` `database/` `messaging/` `scheduler/` 是占位。
注意 `storage/` 占位而**会话存储实际在** `agent/context/session/store.py`（`JsonlStore` / `BlobStore`）——
这是"位置与实现分居两处"的又一处。

### 5.4 `interfaces/api/app.py` 1,005 行里混了三件事

- SSE 帧构造与转发（该做的）
- **审批状态机**（`_requests` 字典 + 等待 + 超时，该属于 security）
- **world 开关读写**（`GET/POST /worlds`，`app.py:348-353`，直接 import `home.model.EntityType`）
- **会话列表 / 标题**（与 `agent/context/session/projection.py` 的职责重复，而后者**未被接线**）

---

## 6. 「有实现」但口径需要澄清的三处

| 现象 | 事实 | 影响 |
|---|---|---|
| 4 家 provider 包（deepseek/ollama/openai/qwen）各只有 1 行 `__init__.py` | 真实接入只有 `providers/openai_compat.py` 一个文件 | 四家兼容 OpenAI 协议，**靠 base_url 区分**，不需要各自实现——占位是命名预留 |
| `web` 世界声明 2 个 `ToolDefinition`，文档旧文写 1 个 | 代码是 2（`web_fetch` + `web_search`） | 文档过期，非功能问题 |
| `security` 的 9 个类几乎全在 `policy/permission.py` | 一个文件承担"模式 / 规则 / 决策 / 拒绝理由" | 实现密度高，不是分散 |

---

## 7. 未实现（连位置都没有）

| 功能 | 判据 |
|---|---|
| Knowledge / RAG / 向量检索 | `agent/context/knowledge/` 只有 `__init__.py` |
| Workflow / DAG 编排 | `extensions/capabilities/workflows/` 只有 `__init__.py` |
| 定时 / 延迟任务 | `platform/infrastructure/scheduler/` 只有 `__init__.py`；`JobManager` 未接线 |
| 插件发现与加载 | `platform/plugins/*` 7 个 1 行文件；`pyproject` 的 `entry-points` 为空 |
| 沙盒隔离（容器） | `security/sandbox/` 占位；现状是 `execution` 的路径越界防护 |
| 身份认证 | `security/identity/` 占位 |
| 审计记录 | `security/audit/` 占位；现状由 `SessionLog` 事实层承担 |
| 暂停 / 恢复（pause/resume） | 只有取消，无暂停 |
| 多 agent / subagent | `agent/runtime/orchestration/` 占位 |
| 桌面端以外的通知推送 | `interfaces/notifications/` 占位 |

---

## 8. 逐条核对过的"疑似死代码"清单

`scan.py` 报 12 个公共符号"生产 0 引用"。逐个人工看过，结论如下（**不是所有 0 引用都可删**）：

| 符号 | 定义 | 结论 |
|---|---|---|
| `TokenMeter` | `intelligence/contracts/meter.py` | **真·未接线**，建议接线或删 |
| `default_registry` / `ProjectionRegistry` | `context/session/projection.py` | **真·未接线**（API 自己另算标题） |
| `fold_surface_detailed` | `context/session/surface.py` | 诊断用 API，仅测试。**保留合理**，但要在 docstring 说明"仅诊断" |
| `group_units` | `context/builder/builder.py` | 被 `builder` 内部同类算法取代，仅测试 |
| `python_server` | `integrations/mcp/client.py` | 测试辅助，**不该住在生产模块** |
| `message_text` | `intelligence/contracts/types.py` | 0 引用，且 docstring 声称"用于日志与 CLI 渲染"——**没人在用，注释与现实不符** |
| `event_from_json` | `context/session/events.py` | 0 引用（反序列化走 `model_validate_json`），冗余 |
| `text_message` / `assistant_text` / `user_text` | `intelligence/contracts/types.py` | 一行构造器，`user_text` 被测试用。**保留合理**（对外的便捷 API） |
| `show` / `list_skills` | `interfaces/cli/cli.py` | **不是死代码**：`@app.command()` 由 Typer 调用（`ua show`、`ua skills` 在 `--help` 里可见） |

---

## 9. 本节结论

1. **主链路没有断点**：入口 → 装配 → loop → 工具 → 会话 → 事件 → 渲染，全部有实现且可达。
2. **"写了没接"集中在 4 个模块**：`repair`（崩溃修复）、`jobs`（后台任务）、`container`（DI）、`meter`（记账）。
   它们的共同点是"先写了基础设施，但主链路用更简单的替代方案顶着了"。
3. **42 个占位包不是债务，是排期表**。但其中 4 个（`platform/events`、`platform/plugins`、
   `platform/infrastructure/storage`、`security/approval`）**与已有实现职责重叠**，Phase 1 必须先决定"搬过去还是删掉占位"。
4. **注释与现实不符**的地方已记录（`message_text` 的 docstring、`TokenMeter` 的存在感、`web` 工具数量）。
   这类问题不会让测试变红，只会让下一个人判断错。
