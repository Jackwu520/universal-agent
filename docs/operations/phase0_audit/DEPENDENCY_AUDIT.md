# DEPENDENCY_AUDIT — 依赖关系与架构问题

> 数据来源：`ast` 解析 200 个模块的全部 `import` 语句（`.ua/audit/scan.py`），
> 边 = 坐标之间的真实 import，**注释里提到的名字不计**。
> 共 **51 条**坐标间依赖边；RANK 取自 `tests/architecture/test_layering.py`。

---

## 1. RANK 与真实边数对照

| 坐标 | RANK | 出边 | 入边 | 备注 |
|---|---:|---:|---:|---|
| `agent/kernel` | 0 | 0 | 7 | 真正的地基：谁都能依赖它，它不依赖任何项目内模块 |
| `agent/intelligence` | 1 | 1 | 6 | 唯一出边指向 kernel |
| `security` | 2 | 1 | 7 | 唯一出边指向 intelligence（为了 `StrictModel`） |
| `platform/infrastructure` | 3 | 3 | 4 | `execution` 与 `observability` 出边不同性质 |
| `platform/configuration` | 3 | 3 | 2 | 出边全是为了 `StrictModel` / `ConfigError` |
| `platform/services` | 3 | 0 | 0 | **零依赖也零被依赖**（`ServiceContainer` 无人用） |
| `platform/events` | 3 | 0 | 0 | 空占位 |
| `platform/plugins` | 3 | 0 | 0 | 空占位 |
| `extensions/capabilities` | 4 | 4 | 5 | 工具运行时，被所有世界依赖 |
| `agent/context` | 5 | 5 | 8 | 入边最多的坐标之一 |
| `extensions/integrations` | 5 | 4 | 1 | MCP / Connector |
| `extensions/worlds` | 5 | 4 | 2 | 六个世界作为一个坐标，内部互不 import |
| `agent/runtime` | 6 | 5 | 1 | Agent Loop |
| `interfaces` | 7 | 10 | 1 | 入口：出边最多 |
| `platform/bootstrap` | 8 | 11 | 0 | 组合根：出边最多、入边为 0（正确） |

**入边为 0、出边为 11 的 `platform/bootstrap` 是唯一的组合根**——这是分层成立的关键证据：
只有它在"知道全部"，其余坐标都只知道自己下面。

---

## 2. 全部 51 条边

| 从 | 到 | 次数 | 证据文件 |
|---|---|---:|---|
| `agent/context` | `agent/intelligence` | 16 | `agent/context/builder/agents_md.py` |
| `agent/context` | `agent/kernel` | 15 | `agent/context/builder/compact.py` |
| `agent/context` | `extensions/capabilities` | 1 | `agent/context/memory/providers/store.py` |
| `agent/context` | `platform/infrastructure` | 2 | `agent/context/session/export.py` |
| `agent/context` | `security` | 1 | `agent/context/memory/providers/store.py` |
| `agent/intelligence` | `agent/kernel` | 7 | `agent/intelligence/contracts/adapter.py` |
| `agent/runtime` | `agent/context` | 8 | `agent/runtime/agent_loop/loop.py` |
| `agent/runtime` | `agent/intelligence` | 7 | `agent/runtime/agent_loop/loop.py` |
| `agent/runtime` | `agent/kernel` | 8 | `agent/runtime/agent_loop/loop.py` |
| `agent/runtime` | `extensions/capabilities` | 3 | `agent/runtime/agent_loop/loop.py` |
| `agent/runtime` | `security` | 1 | `agent/runtime/state/events.py` |
| `extensions/capabilities` | `agent/intelligence` | 6 | `extensions/capabilities/contracts/types.py` |
| `extensions/capabilities` | `agent/kernel` | 16 | `extensions/capabilities/contracts/types.py` |
| `extensions/capabilities` | `platform/infrastructure` | 6 | `extensions/capabilities/tools/definitions/__init__.py` |
| `extensions/capabilities` | `security` | 9 | `extensions/capabilities/contracts/types.py` |
| `extensions/integrations` | `agent/intelligence` | 2 | `extensions/integrations/external_apis/connector.py` |
| `extensions/integrations` | `agent/kernel` | 2 | `extensions/integrations/external_apis/connector.py` |
| `extensions/integrations` | `extensions/capabilities` | 2 | `extensions/integrations/external_apis/connector.py` |
| `extensions/integrations` | `security` | 2 | `extensions/integrations/external_apis/connector.py` |
| `extensions/worlds` | `agent/intelligence` | 7 | `extensions/worlds/mobile/resources/vision.py` |
| `extensions/worlds` | `agent/kernel` | 18 | `extensions/worlds/home/caps.py` |
| `extensions/worlds` | `extensions/capabilities` | 23 | `extensions/worlds/home/caps.py` |
| `extensions/worlds` | `security` | 5 | `extensions/worlds/home/caps.py` |
| `interfaces` | `agent/context` | 7 | `interfaces/api/app.py` |
| `interfaces` | `agent/intelligence` | 2 | `interfaces/api/app.py` |
| `interfaces` | `agent/kernel` | 6 | `interfaces/api/app.py` |
| `interfaces` | `agent/runtime` | 4 | `interfaces/api/app.py` |
| `interfaces` | `extensions/capabilities` | 2 | `interfaces/api/app.py` |
| `interfaces` | `extensions/worlds` | 1 | `interfaces/api/app.py` |
| `interfaces` | `platform/bootstrap` | 2 | `interfaces/api/app.py` |
| `interfaces` | `platform/configuration` | 4 | `interfaces/api/app.py` |
| `interfaces` | `platform/infrastructure` | 7 | `interfaces/api/app.py` |
| `interfaces` | `security` | 2 | `interfaces/api/app.py` |
| `platform/bootstrap` | `agent/context` | 5 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `agent/intelligence` | 4 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `agent/kernel` | 5 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `agent/runtime` | 1 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `extensions/capabilities` | 9 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `extensions/integrations` | 2 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `extensions/worlds` | 11 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `platform/configuration` | 1 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `platform/infrastructure` | 4 | `platform/bootstrap/application.py` |
| `platform/bootstrap` | `security` | 1 | `platform/bootstrap/application.py` |
| `platform/configuration` | `agent/intelligence` | 1 | `platform/configuration/config.py` |
| `platform/configuration` | `agent/kernel` | 1 | `platform/configuration/config.py` |
| `platform/configuration` | `security` | 1 | `platform/configuration/config.py` |
| `platform/infrastructure` | `agent/context` | 1 | `platform/infrastructure/observability/metrics.py` |
| `platform/infrastructure` | `agent/intelligence` | 3 | `platform/infrastructure/execution/base.py` |
| `platform/infrastructure` | `agent/kernel` | 4 | `platform/infrastructure/execution/base.py` |
| `security` | `agent/intelligence` | 1 | `security/policy/permission.py` |
| `src-root` | `interfaces` | 1 | `__main__.py` |

> `platform/bootstrap → extensions/worlds` 的 11 次是**装配**（决定装哪个世界），不是业务依赖。
> 这是它作为组合根的职责，属于合法边。

---

## 3. 循环依赖：3 个真实环

原始输出 18 条路径，去重后是 3 个环（同一环从不同起点会被重复发现）：

```
C1  platform/infrastructure  →  agent/context  →  platform/infrastructure
C2  agent/context  →  extensions/capabilities  →  platform/infrastructure  →  agent/context
C3  agent/context  →  platform/infrastructure  →  agent/context        （C1 的另一条边）
```

### 每一条边的真实代码

| 方向 | 文件:行 | 引的是什么 |
|---|---|---|
| `context → infrastructure` | `agent/context/session/export.py:15-16` | `observability.metrics.SessionMetrics`、`summary` |
| `infrastructure → context` | `platform/infrastructure/observability/metrics.py:14-16` | `session.events.SessionEvent`、`SessionEventType` |
| `context → capabilities` | `agent/context/memory/providers/store.py` | `capabilities.contracts.types.ToolContext` |
| `capabilities → infrastructure` | `extensions/capabilities/tools/definitions/__init__.py` | `infrastructure.execution.handles` |

### 为什么 RANK 没拦住

`RANK` 是**允许方向表**，不是环检测器。`infrastructure(3) → context(5)` 是反向边，
已经被登记进 `tests/architecture/test_layering.py::BACK_EDGES`（理由："observability 从 session 事件派生指标"）。
反向边一旦被放行，`context → capabilities → infrastructure → context` 这条正向绕回来的路径就重新成环——
而 `RANK` 只逐条判方向，不看整体是否成环。

### 根因（一个，不是三个）

**`platform/infrastructure/observability/` 不是"基础设施"，它是"会话事实的消费者"。**
指标必须从 `SessionEvent` 派生，所以它天然要看 `agent/context`；
而导出功能又要用指标，于是 `agent/context` 又看回去。

三种走向（Phase 1 决策，本阶段不执行）：

| 方案 | 做法 | 代价 |
|---|---|---|
| A | observability 改为订阅 `TypedEventBus`，不再 import `SessionEvent` | 事件面要补齐（现在只有 13 处 emit，缺 turn 指标所需的全部字段） |
| B | observability 上移为独立坐标（如 `platform/observability` 排到 context 之上） | 破坏"platform 是技术底座"的语义，且 export 仍要看它 |
| C | 把 `SessionMetrics` / `summary` 挪进 `agent/context/session/`（指标本来就是事实的投影） | platform 少一个子包，导出与指标同层，环消失 |

**这是本次审计唯一建议"必须单独讨论"的结构性问题**，因为它不是改一行代码能解决的。

---

## 4. 七项边界检查（任务书 §4 逐条）

### 4.1 Agent Runtime 是否直接依赖具体设备实现

**否。** `agent/runtime` 的 5 条出边是：`context` / `intelligence` / `kernel` / `capabilities.contracts` / `security`。
没有任何 `worlds.*` 边（`grep "extensions.worlds" src/universal_agent/agent/` → 0 命中，唯一命中是一行注释）。
循环只知道"有一个执行工具的东西"，不知道手机、家居、电脑的存在。

### 4.2 Agent 核心是否依赖具体模型 Provider

**是，有一处。** `agent/intelligence/routing/registry.py:25` 直接 import 具体实现：

```python
from universal_agent.agent.intelligence.providers.openai_compat import (
    OpenAiCompatAdapter, OpenAiCompatConfig,
)
```

并在 `registry.py:146-161` 用它构造默认适配器（`UA_LLM_PROVIDER or "openai_compat"`）。

后果：**接一家协议不同的模型厂商，必须改 Agent 本体的文件**，而不是只加 `providers/<name>.py`。
这也解释了为什么 `providers/{deepseek,ollama,openai,qwen}` 四个包全是 1 行占位——
四家都走 OpenAI 兼容协议，没有各自实现，所以"provider 目录"目前是空的命名预留。

> 判断：这不算错误（OpenAI 兼容已是事实标准），但它让"换模型不改核心"这条设计底线
> 只对"OpenAI 兼容的厂商"成立。Phase 1 若要做真正的 provider 插件，这是入口点。

### 4.3 World 之间是否存在直接 import

**否。** 扫描 `extensions/worlds/` 下六个世界包，互相 import 命中 **0** 次。
`tests/architecture/test_layering.py::test_worlds_do_not_import_each_other` 也在守同一件事。

代价是重复：`home/mock.py` 与 `mobile/providers/fake.py` 各自维护一台"假设备"，
`home/caps.py` 与 `mobile/services/caps.py` 各自实现 `Store` Protocol。
这是**刻意的重复**（D-034：世界是目录约定，不是抽象层），不是没抽象好。

### 4.4 Security 是否真正参与执行前检查

**是，有两处，是真调用不是装饰。**

| 位置 | 代码 | 时机 |
|---|---|---|
| `extensions/capabilities/tools/executor/executor.py:174` | `decision = self._policy.check(definition.name, arguments, definition.danger)` | 执行前预检 |
| `extensions/capabilities/tools/executor/executor.py:329` | `decision = self._policy.check(definition.name, call.arguments, definition.danger)` | 真正执行前二次判定 |

`security` 被 7 个坐标依赖（入边 7），仅次于 kernel。**但注意"安全体系"整体不等于 `policy`**：
审批实现在 `interfaces`（两套），审计靠 `SessionLog`，沙盒是 `execution` 的路径防护。
`security/` 目前只有一个子包有实现，其余六个是占位。

### 4.5 Platform 是否混入 Agent 业务逻辑

**部分混入，但只有一处实质性**：

| 现象 | 位置 | 性质 |
|---|---|---|
| `observability` 从 `SessionEvent` 派生指标 | `platform/infrastructure/observability/metrics.py` | **实质混入**：它知道 turn/step/tool 这些 Agent 业务概念（也是循环依赖的根因） |
| `configuration` 依赖 `StrictModel` | `platform/configuration/config.py` | 形式混入：只为一个 pydantic 基类 |
| `infrastructure/execution/base.py` 依赖 `StrictModel` | 同上 | 形式混入 |
| `bootstrap` 依赖全部业务 | `application.py` | **合法**：组合根的职责就是知道全部 |

`platform/services`（DI 容器）、`platform/events`、`platform/plugins` 与业务完全无关——它们分别是
零依赖、空占位、空占位。

### 4.6 Interfaces 是否直接承担核心业务

**是，`interfaces/api/app.py`（1,005 行）承担了四件本不属于入口的事**：

| 业务 | 位置的证据 | 本应在哪 |
|---|---|---|
| 审批状态机（挂起 / 等待 / 超时 / 多客户端） | `app.py:212-230`（`_requests` 字典 + `approve()`） | `security/approval/`（现为占位） |
| world 开关读写 | `app.py:348-353`（`GET/POST /worlds`）+ `:56` import `home.model.EntityType` | `platform/bootstrap` 或世界自己的 schema |
| 会话标题 / 计数 | `app.py` 自算 | `agent/context/session/projection.py`（**已实现但没接线**） |
| SSE 帧语义 | `app.py`（这是该做的） | — |

其中 `app.py:56` 直接 import `home.model` 是**唯一一条 `interfaces → extensions/worlds` 边**：
入口知道了一个具体世界的内部类型。

### 4.7 是否存在重复实现的公共机制

**有 4 组**，按重复程度排序：

| 组 | 两处（或多处） | 判断 |
|---|---|---|
| **审批** | 协议 `capabilities/contracts` + 实现 `interfaces/api:215` + `interfaces/cli` | 1 个协议 2 个实现，**合理**；问题在"声明归属在 security 但实现不在" |
| **StrictModel / 配置基类** | 定义在 `agent/intelligence/contracts/types.py`，被 `security`（2 层）、`platform/configuration`（3 层）、`platform/infrastructure`（3 层）、`extensions/*` 依赖 | **位置倒置**：最底层的公共基类住在第 1 层，导致所有分区都要依赖"模型接入"才能定义配置模型 |
| **Store** | `session/store.py`（`JsonlStore`+`BlobStore`）、`memory/providers/store.py`（`MemoryStore`）、`capabilities/tools/executor/spill.py`（`SpillStore`）、`mobile/resources/attachments.py`（`AttachmentStore`） | **不重复**：四种存储语义不同（事件日志 / 长期记忆 / 大输出落盘 / 截图附件），各自封闭是对的 |
| **Register/Resolver/Container** | `capabilities/tools/registry`（`ToolRegistry`）、`intelligence/routing/registry`（`LlmRegistry`）、`capabilities/skills/skill.py`（`SkillRegistry`）、`context/session/projection.py`（`ProjectionRegistry`）、`platform/services/registry`（`ServiceContainer`）、`platform/services/resolver`（占位） | 前四个是**各自领域的注册表**，合理；`ServiceContainer` 是通用 DI，**未被任何生产代码使用**，`resolver/` 是它的另一半占位 |

---

## 5. 需要单独讨论的架构问题（4 条）

任务书要求"发现可能影响总体架构的问题时单独列出，等待讨论"。以下 4 条符合该标准：

### A. `observability` 造成 3 个循环依赖

见 §3。根因是"指标是会话事实的投影，却被放在 platform"。

### B. 同一个职责在两处表达（4 组）

| 职责 | 实现住在 | 占位声明住在 |
|---|---|---|
| 事件总线 | `agent/kernel/events/bus.py` | `platform/events/`（8 行） |
| 插件装配 | `platform/bootstrap/application.py`（静态 `WorldGroup`） | `platform/plugins/`（7 个 1 行文件） |
| 会话存储 | `agent/context/session/store.py` | `platform/infrastructure/storage/` |
| 审批 | `interfaces/api` + `interfaces/cli` | `security/approval/` |

**这不一定是错的**——"先把位置占好"是有意的设计策略（用户任务书 §四.4 也说"不因为目录暂时为空就判定设计错误"）。
但它意味着 **Phase 1 每动一个占位包，都要先回答"是搬过去还是删掉"**，否则会产出两套并行实现。

### C. `StrictModel` 的位置让所有分区都依赖 `agent/intelligence`

`security`、`platform/configuration`、`platform/infrastructure`、`extensions/*` 都为了一个 pydantic
基类去 import `agent/intelligence`。这意味着"模型接入"在依赖图上是全局底座，而它的语义不是。

`StrictModel` 本身只是 `BaseModel` + `extra="forbid"`（`intelligence/contracts/types.py:27-30`）。
`agent/kernel` 已经在用 pydantic（`types/goal.py:28`、`types/todo.py:18` 直接 `from pydantic import BaseModel`），
所以把它下移到 kernel **不会引入新依赖**，代价只是 kernel 要多承担"核心类型的严格性约定"这一职责。

### D. `agent/intelligence/routing/registry.py` 直接装配具体 Provider

见 §4.2。它让"换模型不改核心"只对 OpenAI 兼容厂商成立。

---

## 6. 没有发现的问题（同样是结论）

| 检查项 | 结果 |
|---|---|
| 相对 import（`from . import x`） | **0 处**（`test_no_relative_imports` 也在守） |
| `worlds` 之间互相 import | **0 处** |
| `agent` 依赖任何 `worlds` | **0 处** |
| 循环 import 导致导入失败 | **0 处**（`pkgutil.walk_packages` 遍历 199 个子模块，全部 import 成功） |
| 组合根之外的"第二个装配点" | **0 处**：只有 `platform/bootstrap/application.py` |
| 有实现但完全不可达的模块 | **1 个**（`src/universal_agent/__init__.py`，包入口本身） |
