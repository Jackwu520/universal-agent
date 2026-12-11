# Universal Agent 工程架构改造方案

**任务代号**：UNIVERSAL-AGENT-ARCHITECTURE-REDESIGN
**唯一交付物**：`UNIVERSAL_AGENT_REFACTOR_PLAN.md`（本文件）
**生成时间**：2026-12-11
**性质**：现有代码分析 + 目标架构设计 + 渐进式改造方案。**本文件不含任何源码改动。**

---

## 关于证据与方法（先读这一节）

本文所有结论来自三个来源，不来自目录名推测：

| 来源 | 做了什么 | 规模 |
|---|---|---|
| AST 全量提取 | 遍历 `src/universal_agent/` 全部 `.py`，取类、基类、方法、签名、顶层函数、行号、import 语句 | **122 个文件 / 28,948 行 / 326 个类 / 651 个方法 / 400 个模块级函数 / 1,175 个函数节点** |
| 依赖图实测 | 从 import 语句构造 文件级 → 包级依赖图，DFS 检环 | 跨包边 **68 条**，文件级环 **0 个** |
| 关键文件核读 | 逐行读了 `runtime.py`、`api.py`、`config.py`、`agent.py`、`executor.py`、`errors.py`、`logging.py`、三套 `seam.py`、两个 `caps.py`、`registry.py`、`test_layering.py` 等 | 约 4,000 行 |
| 机器守门实测 | `.venv/Scripts/python.exe -m pytest tests/test_layering.py -q` | **9 passed**（分层约束当前是绿的） |

**状态口径**（全文统一使用这五个词，不混用）：

- **已实现**：有代码、有测试、能在真实路径上跑通。
- **部分实现**：有代码，但只覆盖了一部分场景，或只有 Fake 覆盖。
- **未实现**：文档/注释提到，代码里找不到。
- **设计不合理**：能跑，但位置、形状或职责放错了。
- **未来能力**：现在没有，也不该现在做。

**一条纪律**：本文里凡是写"未知"的地方，都是我真没确认的，没有拿推测补齐。

> **任务书截断声明**：收到的任务书在 §9「…不允许绕过权限与」处中断，第六部分之后的段落（若存在）未收到。本文按可见的六部分结构完整交付。若被截断部分还有额外约束（例如交付格式、禁止清单的续写），请补发，我按增量修订，不重写。

---

# 第 0 部分　结论摘要（先给答案）

## 0.1 一句话诊断

**这个项目的问题不是"整体杂乱"，而是"两层成熟度差了一代"。**

`core/`（5,111 行）和 `agent/`（6,032 行）合计 38% 的代码，已经是一个**规范程度相当高**的 Python 工程：14 个 `Protocol` 接口、0 个 ABC、异常码闭集、事件总线有明确的三档派发、13 层依赖矩阵由 `tests/test_layering.py` 机器强制（实测 9 passed）、67 个测试文件。

`app/`（17,805 行，占 62%）承担了全部业务，却停在"能跑"的手工装配阶段：没有统一装配契约、DTO 基类寄生在 llm 包里、Provider 接缝复制了三份、最大的单个函数 **1,880 行**。

所以用户"不知道有什么"的感受是真实的，但根因不是"没设计"，而是 **`app/` 缺一张类型化的清单与一套装配契约**——`core/` 和 `agent/` 早就有清单了（14 个 Protocol 摆在那里）。

**改造的重点因此不是重构全局，而是把 `app/` 拉齐到 `core/` 已有的规范水平。**

## 0.2 现状的真实强项（这些不要动）

| # | 强项 | 证据 | 结论 |
|---|---|---|---|
| S-1 | 分层是机器强制的，不是靠自觉 | `tests/test_layering.py:70-99` 13 层 `ALLOWED` + 15 条 `FORBIDDEN_EXAMPLES`；实测 9 passed | **保留。这是本项目最值钱的资产** |
| S-2 | 接口用 `Protocol` 而非 ABC，鸭子类型 + 结构化契约 | 14 个 `Protocol`，`ABC` **0 个**（`core/policy/permission.py:102`、`core/session/store.py:55` 等） | **保留。不要为"企业级"引入 ABC 继承树** |
| S-3 | 错误码是闭集，异常可序列化进事件 | `core/kernel/errors.py:19-71` `ErrorCode` 33 个码 + `AgentError.to_json()` | **保留。这是干净的设计** |
| S-4 | 取消不是错误 | `core/kernel/cancel.py:31` `Cancelled(BaseException)` | **保留。`except Exception` 吞不掉它** |
| S-5 | 事件双轨且边界清楚 | 事实：`core/session/events.py` 20 个事件类；广播：`core/kernel/events.py:38` `TypedEventBus` 三档派发 | **保留。只需治理常量散落（P-09）** |
| S-6 | 工具定义统一返回 `list[ToolDefinition]` | 13 个 `build_*_tools()` 全部同签名（见 §1.4.4） | **保留并正式化为契约** |
| S-7 | 依赖图零环、零越层 | 实测 68 条跨包边，DFS 检环 0 组 | **保留** |
| S-8 | 中文注释解释「为什么」而非「做什么」 | 几乎每个模块头部都有决策理由（如 `runtime.py:1-12`、`mobile/__init__.py:1-60`） | **保留。这是 AI 协作的稀缺资产** |

## 0.3 十二个真实结构问题（按"改动收益 / 改动成本"排序）

| 编号 | 问题 | 一句话证据 | 代价 |
|---|---|---|---|
| **P-01** | DTO 基类寄生在 LLM 包里 | `StrictModel` 定义在 `core/llm/types.py:27`，被 **18 个文件、跨 11 个包** import；`core/policy/permission.py` 为了拿基类而依赖 `core/llm` | 想换序列化方案要动 18 处；policy 平白多一条不该有的依赖 |
| **P-02** | 没有装配契约，装配靠一个 335 行函数里的 if/elif | `app/product/runtime.py:181-515` `Runtime.create`；`ServiceContainer`（`core/kernel/container.py:44`）**生产代码 0 使用，只有测试用** | 新增一个世界 = 改 `runtime.py`；`Container` 是死的基础设施 |
| **P-03** | 三套 Provider 接缝逐字重复 | `MusicSeam` / `NewsSeam` / `WebSeam` 的 `register/extend/has/names/_pick` 几乎逐字相同，各 ~40 行；`XxxError(Exception)` 形状重复 5 份 | 改一处要改三处；第 4 个世界会复制第 4 份 |
| **P-04** | 超长函数集中了全部业务描述 | `build_mobile_tools` **1,880 行**（`app/worlds/mobile/caps.py:1505`）、`create_app` 676 行（`api.py:254`）、`build_home_tools` 260 行、`build_shell_tools` 211 行；16 个函数 >100 行 | 无法单测单个能力；改动风险集中在巨型函数 |
| **P-05** | 配置是 55 字段的扁平类，且世界选择用裸字符串 | `app/product/config.py:78` `Settings` 55 个字段；`settings.home_world == "mock"/"mqtt"/"ha"` 在 `runtime.py` 里串成 if/elif；`home_world: str = "mock"` 而非 `StrEnum` | 拼错只在启动时 `ValueError`；配置项没有归属，看不出"哪一项属于哪个世界" |
| **P-06** | 异常体系双轨 | `AgentError` 族 12 个（`errors.py`），但 5 个世界异常直接继承 `Exception`：`HomeError`/`MobileError`/`MusicError`/`NewsError`/`WebError`；`ToolError(Exception)`（`agent/tools/types.py:206`） | 世界层错误丢失 `code`/`retryable`/`to_json`，无法统一进 API 响应 |
| **P-07** | 存储抽象有壳无位 | `SessionStore` Protocol（`core/session/store.py:55`）**只有 `JsonlStore` 一个实现**，且 `Runtime.create` 直接 `JsonlStore(settings.session_dir)` 硬编码；`MemoryStore`/`SpillStore`/`AttachmentStore` 无 Protocol | "换存储后端"这条路名义上开着，实际上没人走得过 |
| **P-08** | World 契约形状刻意不统一，但缺模板 | Home `observe()` 同步、Mobile `observe()` 异步（`mobile/caps.py:7-17` 已记录 D-043）；home/mobile 用 Store Protocol，music/news/web 用 Seam+Provider；`computer/__init__.py` 9 行空壳 | 新增第 7 个世界只能"照抄最近的那个"，抄错形状没人拦 |
| **P-09** | 广播事件名是散落的字符串字面量 | 15 个 `EVENT_*` 分散在 `agent/runtime/events.py:136-148`、`jobs.py:26-27`、`tools/stages.py:28-29` | 拼错不报错，静默不触发；没有命名空间总表 |
| **P-10** | Host 层无分层，Controller 与业务混在一起 | `api.py` 1,000 行：`create_app` 676 行内嵌 **30 条路由** + `AppState` + `ApprovalBroker` + SSE；`desktop.py` 662 行 25 个顶层函数 | 加一个接口要改 676 行函数；路由层直接操作 `Agent`/`SessionLog` |
| **P-11** | 无统一生命周期协议 | 15 处 `close/aclose/shutdown` 定义，各管各的；`Runtime.close`（`runtime.py:1055`）手工逐个收；`JobManager.shutdown` 定义了但**全项目 0 调用** | 新增组件容易漏关；后台线程/子进程泄漏难查 |
| **P-12** | 辅助函数在各世界各写一份 | `_success`/`_failure`/`_mismatch` 在 `home/caps.py:128/146/161` 与 `mobile/caps.py:844` 各有一套；400 个顶层函数中 `verify.py` 37 个、`desktop.py` 25 个、`caps.py` 25 个 | 同一个"把失败变成 ToolOutcome"的逻辑有两套判定口径 |

## 0.4 六项改造（不做第七项）

| 代号 | 改造 | 解决的问题 | 风险 |
|---|---|---|---|
| **M1** | 把 `StrictModel` 从 `core/llm/types.py` 提到 `core/kernel/dto.py`，llm 侧保留 re-export | P-01 | 极低（纯搬移 + 别名） |
| **M2** | 抽 `ProviderRegistry[T]` 到 `core/kernel/providers.py`，三个 Seam 改为组合它 | P-03 | 低（行为不变，测试全绿） |
| **M3** | 定义 `WorldPlugin` Protocol（`name`/`label`/`build_tools()`），装配层接受 `Sequence[WorldPlugin]` | P-02、P-08 | 中（要改 `Runtime.create`） |
| **M4** | 拆 `app/product/wiring/`：一个世界一个 `_build_*` 函数，`Runtime.create` 降到 ~60 行 | P-02、P-04、P-05 | 中（纯搬移，但面广） |
| **M5** | `Settings` 嵌套分组（`home`/`mobile`/`web`/`music`/`news`/`llm`/`loop`），旧字段名用 `@property` 垫片过渡 | P-05 | 低（垫片保证零破坏） |
| **M6** | 五个世界异常改为继承 `AgentError`（固定各自的 code），保留 `.status` | P-06 | 低（10 行/文件） |

**明确不做的四件事**（避免过度设计）：

1. **不引入 ABC 继承树**。已有 14 个 `Protocol` 工作良好，ABC 只会让"实现一个接口"变成"必须 import 一个基类"。
2. **不拆 `Agent` 类**。984 行 / 27 方法看着大，但方法围绕"一轮怎么跑"高度内聚（`run_turn` → `_run_turn` → `_drive`），拆开会产生跨对象的隐式状态传递。**判为设计合理，保留**。
3. **不给 `ToolRegistry` 套泛型 Registry 基类**。它是 `name → ToolDefinition` + schema 生成，语义和 Provider 注册表不同，硬合并得不偿失。
4. **不把 `computer/` 空壳补成第六个世界**。当前空壳是诚实的（9 行，无假实现）。

## 0.5 建议阶段（详见第五部分）

| 阶段 | 主题 | 触及文件 | 风险 | 可否独立交付 |
|---|---|---|---|---|
| R0 | 基线固化（只加不删） | 2 新增，0 修改 | 无 | 是 |
| R1 | DTO 与异常统一（M1、M6） | 6 改，1 增 | 极低 | 是 |
| R2 | Provider 接缝去重（M2） | 3 改，1 增 | 低 | 是 |
| R3 | 装配分层（M3、M4、M5） | 1 大改，6 增 | 中 | 是（最大的一块） |
| R4 | 巨型函数拆分（P-04） | 2 拆，2 改 | 中 | 是 |
| R5 | Host 层分层（P-10） | 1 拆 7 | 中高 | 是 |
| R6 | 生命周期与事件治理（P-09、P-11） | 5 改 | 中 | 是 |
| R7 | 架构约束自动化（把新规范变成测试） | 2 增 | 低 | 是 |

顺序理由：**先统一"词汇"（DTO/异常），再统一"零件"（Provider），最后动"装配"（Runtime）**。反过来做的话，装配层重构时底下还在改，等于一边搬家具一边改户型。

---

# 第一部分　现有架构完整分析

## 1.1 规模与形态基线

| 指标 | 数值 | 说明 |
|---|---|---|
| Python 文件 | 122 | `src/universal_agent/` 下（不含 `__pycache__`） |
| 总行数 | 28,948 | 空行与注释计入 |
| 类 | 326 | — |
| 方法 | 651 | — |
| 模块级函数 | 400 | 另有嵌套函数计入 1,175 个函数节点 |
| 测试文件 | 67 | `tests/test_*.py` |
| 最大单文件 | 3,401 行 | `app/worlds/mobile/caps.py` |
| 最大单函数 | 1,880 行 | `app/worlds/mobile/caps.py:1505 build_mobile_tools` |
| 函数 >100 行 | 16 个 | 见 §1.4.3 |
| 依赖环 | **0** | 文件级 DFS 检测 |

**三层代码占比**（这是全文最重要的一张表）：

| 分组 | 文件 | 行数 | 占比 | 类 | 一句话评价 |
|---|---|---|---|---|---|
| `core/` | 38 | 5,111 | 17.7% | 118 | **规范**。接口、端口、错误、事件、会话都在正确位置 |
| `agent/` | 30 | 6,032 | 20.8% | 88 | **基本规范**。Agent Loop 与工具流水线清晰 |
| `app/` | 54 | 17,805 | 61.5% | 120 | **能跑但缺契约**。业务量大、装配手工、巨函数集中 |

`app/worlds/` 一家就占 **13,315 行（46%）**，其中 `mobile/` 单独 **9,071 行（31%）**。换句话说：**这个项目三分之一的代码是"操作一台安卓手机"**。这决定了改造必须保护 mobile 的可用性，不能为了整齐而挪动它的内核逻辑。

## 1.2 目录与模块职责

### 1.2.1 分层结构（现状，已由测试固化）

```
src/universal_agent/
├── core/                      # 内核：不知道 agent 的存在
│   ├── kernel/                #   时钟、取消、错误、事件总线、容器、目标、待办
│   ├── llm/                   #   模型类型、适配器、注册表、重试、计量
│   ├── policy/                #   权限判定与审批
│   ├── session/               #   会话事实层（事件、日志、存储、投影）
│   ├── execution/             #   副作用出口（文件/进程/句柄）
│   └── observability/         #   日志格式与指标派生
├── agent/                     # 智能体能力：不知道具体世界与产品
│   ├── runtime/               #   Agent Loop、上下文、压缩、漂移、收件箱
│   ├── tools/                 #   工具类型、注册表、执行器、落盘、阶段钩子
│   ├── memory/                #   记忆存储与上下文源
│   └── extensions/            #   MCP、Skill、HTTP Connector
└── app/                       # 应用：世界、视觉、产品装配
    ├── worlds/{home,mobile,music,news,web,computer}/
    ├── visual/                #   图表渲染契约
    └── product/               #   Runtime 装配、CLI、HTTP API、桌面壳、配置
```

### 1.2.2 逐目录职责与判定

| 目录 | 文件 | 行数 | 核心职责（读代码得出，非目录名推测） | 依赖方向 | 判定 |
|---|---|---|---|---|---|
| `core/kernel` | 9 | 919 | `Clock`/`CancelToken`/`ErrorCode`+`AgentError`/`TypedEventBus`/`ServiceContainer`/`Goal`/`Todo`/`SessionId` | 无内部依赖 | **保留**。除 `ServiceContainer` 未被使用（P-02）与 `container.py` 只有测试覆盖，全部在用 |
| `core/llm` | 8 | 1,387 | `StrictModel` 等消息类型、`LlmRegistry` 多供应商注册、`OpenAiCompatAdapter` 流式解析、`stream_with_retry`、`TokenMeter`、`fold_chunks` | → kernel | **调整**：`StrictModel` 位置错（P-01）；其余良好 |
| `core/policy` | 2 | 176 | `DangerLevel`/`PermissionMode`/`Rule`/`Policy.check`/`Approver` Protocol | → kernel, **llm（仅为 StrictModel）** | **调整**：依赖 llm 无业务理由（P-01 的连带后果） |
| `core/session` | 9 | 1,735 | 20 个事实事件、`SessionLog`（唯一写入口，30 方法）、`JsonlStore`、投影、修复、命令解析、surface 折叠 | → kernel, llm | **保留**。事实层设计干净，唯一事实来源这一条守住了 |
| `core/execution` | 6 | 730 | `LocalExecution`（文件+进程+glob）、`ExecHandle` 后台进程流、`ExecRegistry` 上限与回收、`Workspace` 越界解析 | → kernel, llm | **保留**。副作用唯一出口这条守住了 |
| `core/observability` | 3 | 143 | `JsonFormatter`/`HumanFormatter`/`setup_logging`；`SessionMetrics.from_events`（纯函数从事件流派生） | → kernel, **llm**, **session** | **保留**。"埋点会漏，指标从事实派生"是好设计；143 行也确实薄 |
| `agent/runtime` | 10 | 2,298 | `Agent` 主循环、`ContextBuilder` 预算裁剪、`Compactor` 摘要、`DriftDetector` 重复/停滞、`SteeringInbox` 三通道、`JobManager`（**未使用**）、`PromptBuilder`+`ContextSource` | → kernel, llm, session, policy, tools | **保留**。`JobManager` 判为死代码（P-11） |
| `agent/tools` | 12 | 2,161 | `ToolDefinition`/`ToolOutcome`/`ActionResult`、`ToolRegistry`、`ToolExecutor` 10 步流水线、`SpillStore` 落盘、`ToolCallStage` 钩子、5 组内置工具 | → kernel, llm, policy, execution | **保留**。执行器是本项目质量最高的文件之一 |
| `agent/memory` | 2 | 181 | `MemoryStore`（JSONL + 词重叠打分，**无更新/删除**）、`MemorySource` 上下文注入 | → runtime(ContextSource), tools, llm, policy | **部分实现**。够用但不可维护（G5 已知缺口） |
| `agent/extensions` | 5 | 1,372 | `McpStdioClient` JSON-RPC 子进程、`SkillRegistry` 目录扫描+热加载、`HttpConnector` | → kernel, llm, policy, tools, runtime | **保留**。MCP 客户端 677 行是重量级但必要 |
| `app/worlds/home` | 6 | 1,453 | 6 个 capability + `HomeStore` Protocol（6 动作）+ 3 实现（mock/mqtt/ha） | → tools, policy, kernel, worlds | **保留**。**这是六个世界里契约最干净的一个**，应作为模板 |
| `app/worlds/mobile` | 12 | 9,071 | 20 个 capability + `MobileStore` Protocol（16 动作）+ adb 实现 + 判定树 + 假手机 + 视觉定位 | → tools, policy, kernel, llm, worlds | **保留但拆分**。能力正确、判定严谨，问题只在 `build_mobile_tools` 1,880 行（P-04） |
| `app/worlds/music` | 5 | 782 | `MusicSeam` + `MusicProvider` Protocol + 酷狗/假实现 + 3 capability | → tools, worlds | **调整**：Seam 与 news/web 重复（P-03） |
| `app/worlds/news` | 5 | 944 | `NewsSeam` + RSS 聚合（8 源、多源同题置顶）+ 假实现 + 1 capability | → tools, worlds | **调整**：同上 |
| `app/worlds/web` | 6 | 637 | `WebSeam` + `WebProvider` Protocol + httpx 抓取 + 正文提取 + 2 capability | → tools, worlds | **调整**：同上 |
| `app/worlds/computer` | 1 | 9 | **空壳**，仅注释说明边界 | — | **未实现**（诚实，不动） |
| `app/visual` | 3 | 338 | 4 个图表 capability + HTML 契约校验（`_Inspector` 用 HTMLParser 白名单） | → tools, policy, kernel, llm | **保留** |
| `app/product` | 9 | 4,135 | `Runtime` 装配（1,265 行）、FastAPI（1,000 行）、桌面壳（662）、CLI（349）、配置（472）、导出、摘要、profile | → 全部 | **重点调整**：P-02/P-04/P-05/P-10 都在这 |

### 1.2.3 职责混杂与文件组织问题（逐个点名）

| # | 位置 | 现象 | 判定 |
|---|---|---|---|
| 1 | `app/product/api.py` | 1,000 行里同时有：FastAPI 装配、30 条路由、`AppState`（会话锁）、`ApprovalBroker`（审批）、`StreamingResponse` SSE 编码、静态文件挂载、home 世界的 REST 代理 | **职责混杂**。这是 6 种职责挤在一个文件 |
| 2 | `app/product/runtime.py` | 1,265 行 = 装配工厂 + 运行时开关 + 会话管理 + 子代理 spawner + 环境变量读写 + 远程配额查询 + `.env` 回写 | **职责混杂**。"装配"与"运行时管理"是两件事 |
| 3 | `app/product/config.py` | 472 行 = `Settings`（55 字段）+ `.env` 解析 + `.env` 回写（`update_env_file`） | **部分混杂**。读写配置放一起尚可，但 55 字段无分组（P-05） |
| 4 | `agent/runtime/jobs.py` | `JobManager` 146 行，**src 内 0 调用**（只有自己的 `__all__`） | **死代码**（P-11） |
| 5 | `core/kernel/container.py` | `ServiceContainer` 156 行，**src 内 0 调用**（只有 `test_kernel_container.py` 8 个用例） | **死代码**（P-02） |
| 6 | `app/worlds/home/caps.py` 与 `mobile/caps.py` | 各有一套 `_success`/`_failure`/`_mismatch` | **重复实现**（P-12） |
| 7 | `app/product/desktop.py` | 662 行 / 25 个顶层函数 / **0 个类** | **函数式堆叠**，可接受（它是一次性启动壳），但 25 个函数无分组 |

## 1.3 分层与依赖实测

### 1.3.1 实测依赖边（跨包，按次数排序，取前 20）

| 从 → 到 | 条数 | 是否在 `ALLOWED` 内 | 说明 |
|---|---|---|---|
| `app/worlds/mobile` → `app/worlds` | 26 | ✅（worlds→worlds） | 引用 `app/worlds/__init__` 与 mobile 自身子模块 |
| `core/session` → `core/kernel` | 13 | ✅ | — |
| `agent/runtime` → `core/llm` | 12 | ✅ | 消息类型与注册表 |
| `app/product` → `app/worlds` | 12 | ✅（product 全允许） | 装配层唯一合法入口 |
| `app/product` → `core/kernel` | 12 | ✅ | — |
| `agent/runtime` → `core/kernel` | 10 | ✅ | — |
| `app/product` → `core/session` | 9 | ✅ | 会话管理 |
| `app/worlds/mobile` → `agent/tools` | 9 | ✅ | 定义 capability |
| `app/product` → `core/llm` | 8 | ✅ | — |
| `app/product` → `agent/runtime` | 8 | ✅ | — |
| `core/llm` → `core/kernel` | 7 | ✅ | 错误与取消 |
| `app/product` → `agent/tools` | 7 | ✅ | — |
| `app/worlds/news` → `app/worlds` | 7 | ✅ | — |
| `agent/tools/builtin` → `core/kernel` | 7 | ✅ | — |
| `core/session` → `core/llm` | 6 | ✅ | `SessionEvent` 用 llm 的消息类型 |
| `agent/tools` → `core/kernel` | 6 | ✅ | — |
| `agent/runtime` → `core/session` | 6 | ✅ | 事实层 |
| `app/worlds/web` → `app/worlds` | 6 | ✅ | — |
| `agent/tools/builtin` → `core/execution` | 6 | ✅ | 文件与 shell 工具 |
| `core/execution` → `core/kernel` | 4 | ✅ | — |

**结论**：

- **依赖环 0 个**（文件级 DFS，68 条边全检）。
- **越层 0 处**（`test_layering.py` 9 个用例实测通过）。
- `core/execution` **没有** import `agent/tools`（`FORBIDDEN_EXAMPLES` 里点名的那条守住了）。
- `session` **没有** import `runtime`/`tools`（同上）。
- `worlds` **没有** import `runtime`/`session`/`product`（同上）。

### 1.3.2 两条"合法但语义错"的边

| 边 | 位置 | 为什么合法 | 为什么仍然错 |
|---|---|---|---|
| `core/policy` → `core/llm` | `core/policy/permission.py` `from ...core.llm.types import StrictModel` | `ALLOWED["policy"] = {kernel, llm, policy}` | **权限判定不该知道"模型"存在**。它只需要一个"可校验的不可变记录"，而那个基类恰好在 llm 包里。这是 P-01 的直接后果 |
| `core/observability` → `core/session` | `core/observability/metrics.py:13-14` import `SessionEvent`/`SessionEventType` | `ALLOWED["observability"] = {kernel, llm, session, observability}` | 这条**是对的**：指标从事实流派生，必须认识事件类型。**不建议改** |

**因此 P-01 的修复会顺带删掉一条不该存在的边**，这是 M1 的真实价值——不是为了整齐，是为了让"权限独立于模型"这条原则在依赖图上也是真的。

### 1.3.3 依赖方向图（现状）

```mermaid
graph TD
    subgraph CORE["core/ (5,111 行)"]
        K[kernel<br/>919]
        L[llm<br/>1,387]
        P[policy<br/>176]
        S[session<br/>1,735]
        E[execution<br/>730]
        O[observability<br/>143]
    end
    subgraph AGENT["agent/ (6,032 行)"]
        T[tools<br/>2,161]
        R[runtime<br/>2,298]
        M[memory<br/>181]
        X[extensions<br/>1,372]
    end
    subgraph APP["app/ (17,805 行)"]
        W[worlds<br/>13,315]
        V[visual<br/>338]
        PR[product<br/>4,135]
    end

    L --> K
    S --> K
    S --> L
    P --> K
    P -.->|仅 StrictModel P-01| L
    E --> K
    E --> L
    O --> K
    O --> L
    O --> S

    T --> K
    T --> L
    T --> P
    T --> E
    R --> K
    R --> L
    R --> S
    R --> P
    R --> T
    M --> R
    M --> T
    M --> L
    M --> P
    X --> K
    X --> L
    X --> P
    X --> T
    X --> R

    W --> T
    W --> P
    W --> K
    W --> L
    V --> T
    V --> P
    V --> K
    V --> L
    PR --> W
    PR --> V
    PR --> R
    PR --> T
    PR --> M
    PR --> X
    PR --> K
    PR --> L
    PR --> S
    PR --> E
    PR --> O

    style PR fill:#fde68a,stroke:#b45309
    style W fill:#fde68a,stroke:#b45309
    style K fill:#d1fae5,stroke:#047857
```

**读图要点**：绿框（kernel）没有任何指向内部的箭头，这是好形态；黄框（product / worlds）是全部复杂度的落点。

## 1.4 类与函数设计

### 1.4.1 类型分布（326 个类）

| 类型 | 数量 | 占比 | 典型 |
|---|---|---|---|
| pydantic 模型（`StrictModel`/`BaseModel`） | 77 | 23.6% | `ToolOutcome`、`SessionEvent`、`UiNode`、`Track` |
| 普通类（无基类） | 188 | 57.7% | `SessionLog`、`ToolExecutor`、`AdbMobileStore`、`Runtime` |
| 枚举（`StrEnum`/`Enum`） | 19 | 5.8% | `ErrorCode`、`ActionStatus`、`PermissionMode`、`SessionEventType` |
| 异常类 | 28 | 8.6% | `AgentError` 族 12 + 世界异常 5 + 内部 2 + 其它 9 |
| `Protocol` 接口 | 14 | 4.3% | `SessionStore`、`Approver`、`LlmAdapter`、`MobileStore` |
| `ABC` 抽象基类 | **0** | 0% | —（刻意不用，见 S-2） |

### 1.4.2 核心类清单（按重要性，30 条）

| 类 | 文件:行 | 方法 | 基类 | 当前职责 | 判定 |
|---|---|---|---|---|---|
| `Agent` | `agent/runtime/agent.py:163` | 27 | — | 一轮对话的主循环：落盘→组上下文→调模型→跑工具→判完成 | **保留**（内聚，不拆） |
| `ToolExecutor` | `agent/tools/executor.py:80` | 16 | — | 10 步流水线：校验→改参→判权限→审批→执行→验输出→落盘 | **保留**（质量最高） |
| `ToolRegistry` | `agent/tools/registry.py:35` | 10 | — | 名字→定义注册表 + schema 生成 + 名字净化 | **保留** |
| `SessionLog` | `core/session/log.py:62` | 30 | — | 事实层唯一写入口，append-only | **保留**（不变量载体） |
| `JsonlStore` | `core/session/store.py:77` | 20 | — | JSONL 落盘、fsync、断裂恢复 | **保留**；应显式声明实现 `SessionStore` |
| `SessionEvent` | `core/session/events.py:93` | 4 | `StrictModel` | 20 类事实事件的统一外壳（type + data + seq + ts） | **保留** |
| `TypedEventBus` | `core/kernel/events.py:38` | 11 | — | 按类型派发：`emit`/`serial`/`waterfall` 三档 | **保留** |
| `Policy` | `core/policy/permission.py:108` | 5 | — | 模式 + 规则 → 决策（allow/deny/ask） | **保留** |
| `CancelToken` | `core/kernel/cancel.py:47` | 9 | — | 父子取消传播、原因、等待 | **保留** |
| `AgentError` | `core/kernel/errors.py:71` | 3 | `Exception` | 闭集错误码 + 可序列化 | **保留**（典范） |
| `LlmRegistry` | `core/llm/registry.py:37` | 9 | — | 多供应商注册、默认选择、按名取适配器、`from_env` | **保留** |
| `OpenAiCompatAdapter` | `core/llm/openai_compat.py:89` | 6 | — | 流式 SSE 解析 → 类型化 chunk，含图片/工具调用/思维链 | **保留** |
| `TokenMeter` | `core/llm/meter.py:23` | 4 | — | token 启发式估算 + usage 锚点校正 | **保留**（薄，47 行） |
| `ContextBuilder` | `agent/runtime/context.py:139` | 3 | — | 预算裁剪、图片保留策略 | **保留** |
| `Compactor` | `agent/runtime/compact.py:112` | 5 | — | 压缩计划、渲染、摘要调用 | **保留** |
| `DriftDetector` | `agent/runtime/drift.py:51` | 6 | — | 重复调用/停滞检测 | **保留** |
| `SteeringInbox` | `agent/runtime/inbox.py:37` | 9 | — | send/steer/inject 三通道，turn/step 两级领取 | **保留** |
| `ContextSource` | `agent/runtime/prompt.py:53` | 3 | — | 上下文片段协议（`observe`/`contribute`/`filter_tools`） | **保留**（扩展点典范） |
| `LocalExecution` | `core/execution/local.py:86` | 9 | — | 文件读写/glob/起进程；工作区越界拦截 | **保留** |
| `ExecRegistry` | `core/execution/handles.py:292` | 10 | — | 后台命令上限、回收、批量关闭 | **保留** |
| `McpStdioClient` | `agent/extensions/mcp.py:140` | 14 | — | JSON-RPC over stdio：握手、列工具、调用、读循环 | **保留** |
| `SkillRegistry` | `agent/extensions/skill.py:132` | 11 | — | 目录扫描、frontmatter 解析、热加载、按需激活 | **保留** |
| `MemoryStore` | `agent/memory/store.py:47` | 7 | — | JSONL 记忆 + 词重叠检索；**无 update/delete** | **部分实现** |
| `HomeStore` | `app/worlds/home/caps.py:44` | 6 | `Protocol` | 家居六动作契约（**同步 observe**） | **保留**（世界契约模板） |
| `MobileStore` | `app/worlds/mobile/caps.py:124` | 16 | `Protocol` | 手机十六动作契约（**异步 observe**） | **保留** |
| `AdbMobileStore` | `app/worlds/mobile/adb.py:190` | 35 | — | `MobileStore` 的 adb 实现；唯一碰 subprocess 处 | **保留**（35 方法偏多但同域） |
| `FakeMobileStore` | `app/worlds/mobile/fake.py:214` | 32 | — | 假手机：可注入离线/超时/不稳定/滚动行为 | **保留**（32 个 setter 是刻意为了测试） |
| `Runtime` | `app/product/runtime.py:129` | 21 | — | **装配 + 运行时管理**（两件事） | **拆**（P-02） |
| `MusicSeam`/`NewsSeam`/`WebSeam` | 各自 `seam.py:71/56/57` | 10/10/10 | — | provider 注册 + 上限裁剪 + 统一入口 | **去重**（P-03） |

### 1.4.3 超大类与超长函数

**超大类**（按方法数）：

| 类 | 方法 | 行数上下文 | 判定 |
|---|---|---|---|
| `AdbMobileStore` | 35 | `adb.py` 1,231 行 | **可接受**。单设备操作域内聚；但建议按 `device/touch/input/apps/media` 分组注释 |
| `FakeMobileStore` | 32 | `fake.py` 666 行 | **可接受**。假实现需要覆盖真实现的每个失败分支 |
| `SessionLog` | 30 | `log.py` 398 行 | **可接受**。事实层的 append + 便捷构造器，方法都短 |
| `Agent` | 27 | `agent.py` 984 行 | **可接受**。见 0.4 第 2 条 |
| `Runtime` | 21 | `runtime.py` 1,265 行 | **应拆**。混合装配与运行时管理 |

**超长函数**（>100 行，全部 16 个）：

| 行数 | 位置 | 函数 | 判定 |
|---|---|---|---|
| **1,880** | `app/worlds/mobile/caps.py:1505` | `build_mobile_tools` | **必须拆**。20 个能力全在一个函数里，闭包变量共享，无法单测单个能力 |
| **676** | `app/product/api.py:254` | `create_app` | **必须拆**。30 条路由定义在函数内 |
| **335** | `app/product/runtime.py:181` | `Runtime.create` | **必须拆**。6 个世界 + MCP + Connector + Skill 全在这里 if/elif |
| 260 | `app/worlds/home/caps.py:184` | `build_home_tools` | 建议拆（6 个能力，尚可忍） |
| 211 | `agent/tools/builtin/shell.py:218` | `build_shell_tools` | 建议拆（3 个工具，但权限规则内嵌） |
| 210 | `app/worlds/mobile/verify.py:941` | `verify_swipe` | 保留（判定树的单个分支，拆开反而难读） |
| 203 | `app/worlds/mobile/caps.py:2389` | `set_wheel` | 保留（单能力，内聚） |
| 183 | `agent/runtime/agent.py:514` | `_drive` | **保留**。主循环拆开就是自找麻烦 |
| 174 | `app/worlds/mobile/caps.py:2593` | `scroll_to` | 保留 |
| 154 | `app/worlds/mobile/caps.py:2768` | `swipe_page` | 保留 |
| 124 | `app/worlds/mobile/caps.py:1766` | `locate` | 保留 |
| 121 | `agent/tools/builtin/files.py:73` | `build_file_tools` | 建议拆（6 个工具） |
| 114 | `app/worlds/music/tools.py:155` | `build_music_tools` | 保留 |
| 114 | `app/product/config.py:228` | `Settings.load` | 保留（env 解析，直线逻辑） |
| 112 | `app/worlds/mobile/caps.py:2246` | `batch` | 保留 |
| 106 | `app/product/desktop.py:553` | `main` | 保留（启动壳） |

**判定口径说明**：长函数不必然是坏函数。"单个能力 + 直线逻辑 + 无共享闭包"（如 `verify_swipe`）拆开只会增加跳转成本；**判为"必须拆"的三个都有同一个特征：它们不是"做一件事"，而是"在一个函数里登记一堆同类东西"**。

### 1.4.4 一个被低估的既有契约

13 个 `build_*_tools()` **全部同签名**，这是项目里已经存在的、但没被写进任何规范的事实契约：

| 函数 | 位置 | 签名 |
|---|---|---|
| `build_default_tools` | `agent/tools/builtin/__init__.py:16` | `(execution, *, jobs) -> list[ToolDefinition]` |
| `build_file_tools` | `agent/tools/builtin/files.py:73` | `(execution) -> list[ToolDefinition]` |
| `build_shell_tools` | `agent/tools/builtin/shell.py:218` | `(execution, jobs, *, sim?) -> list[ToolDefinition]` |
| `build_goal_tools` | `agent/tools/builtin/goal.py:85` | `() -> list[ToolDefinition]` |
| `build_memory_tools` | `agent/memory/store.py:132` | `(store) -> list[ToolDefinition]` |
| `build_home_tools` | `app/worlds/home/caps.py:184` | `(store, *, simulated=False) -> list[ToolDefinition]` |
| `build_mock_home_tools` | `app/worlds/home/mock.py:157` | `() -> list[ToolDefinition]` |
| `build_mobile_tools` | `app/worlds/mobile/caps.py:1505` | `(store, *, vision, attachments, auto_vision, view_by_default) -> list[ToolDefinition]` |
| `build_fake_mobile_tools` | `app/worlds/mobile/fake.py:646` | `(attachments, *, view_by_default) -> list[ToolDefinition]` |
| `build_music_tools` | `app/worlds/music/tools.py:155` | `(seam) -> list[ToolDefinition]` |
| `build_news_tools` | `app/worlds/news/tools.py:143` | `(seam) -> list[ToolDefinition]` |
| `build_web_tools` | `app/worlds/web/tools.py:80` | `(seam) -> list[ToolDefinition]` |
| `build_visual_tools` | `app/visual/charts.py:170` | `() -> list[ToolDefinition]` |

**结论**：目标架构不需要"发明"工具扩展机制，只需要把这个既成事实**升格成 `WorldPlugin` 契约**并让装配层按契约遍历。这是 M3 的全部内容——**零新概念，只给已有的东西命名**。

## 1.5 现有抽象体系（16 种工程角色逐项）

| 角色 | 是否存在 | 当前如何实现 | 是否多套 | 建议 | 职责边界 |
|---|---|---|---|---|---|
| **Entity** | **部分** | 没有"实体"抽象；`Entity`（`home/model.py:58`）只是家居设备的数据模型（pydantic），无身份+生命周期语义 | 无 | **不新增**。Python 侧用"带 id 字段的 pydantic 模型"即可，不必造 `Entity` 基类 | 有稳定 id 的领域对象 |
| **Model** | **已实现** | `StrictModel`（`core/llm/types.py:27`，`extra="forbid"`）+ 77 个模型 | **是**：77 用 `StrictModel`，另有部分用裸 `BaseModel`（`McpToolArgs`, `ReadFileArgs` 等约 15 个） | **统一到 `StrictModel`** | 结构化数据 |
| **DTO** | **部分** | 无独立 DTO 层；API 入参模型（`app/product/api.py:132-189` 9 个）就地定义 | 无 | **新增 `app/product/api/schemas.py`**（仅 api 层） | 模块边界的请求/响应 |
| **Protocol** | **已实现（14 个）** | `typing.Protocol`，部分 `@runtime_checkable` | 否 | **保留，并补齐缺的**（`MemoryBackend`、`SpillBackend`、`BlobBackend`） | 行为契约 |
| **ABC** | **刻意无** | 0 个 | — | **不新增** | — |
| **Base Class** | **已实现（2 个）** | `StrictModel`（数据）、`AgentError`（异常） | 否 | 保留 | 只有这两个值得继承 |
| **Service** | **部分** | `SessionGoalService`（`session/goal.py:47`）是唯一显式 Service | 否 | **慎用**。只在"有状态 + 多入口"时用 | 领域操作编排 |
| **Repository** | **部分** | `SessionStore` Protocol（1 实现）、`BlobStore`、`MemoryStore`（无 Protocol）、`SpillStore`（无 Protocol） | 是（存储职责 6 个类，形状各异） | **补 Protocol，不强制统一实现** | 持久化边界 |
| **Manager** | **已实现（2 个）** | `JobManager`（**未使用**）、`AttachmentStore`（名字是 Store 实际是 Manager） | 否 | **删除 `JobManager`** | 生命周期管理 |
| **Registry** | **已实现（6 个）** | `ToolRegistry`、`LlmRegistry`、`ExecRegistry`、`ProjectionRegistry`、`SkillRegistry`、三套 Seam 的 `_providers` | **是**（3 个 Seam 各写一份 `register/extend/has/names/_pick`） | **抽 `ProviderRegistry[T]`** | 名字→实例 |
| **Factory** | **部分** | 无 Factory 角色；`Runtime.create`（335 行）实际是"上帝工厂"；13 个 `build_*_tools()` 是局部工厂 | 是 | **拆 `wiring/`，一世界一工厂函数** | 组装对象图 |
| **Controller** | **部分** | FastAPI 路由内嵌在 `create_app`；CLI 在 `cli.py`；桌面在 `desktop.py` | 是（3 个入口各自处理请求→Runtime 的映射） | **抽 `api/routes/`** | 传输层适配 |
| **Adapter** | **已实现** | `LlmAdapter` Protocol + `OpenAiCompatAdapter`；世界侧叫 `*Store`/`*Provider`（同义不同名） | 命名不统一 | **保留两套命名，在规范里写明对应关系** | 外部系统适配 |
| **Runtime** | **已实现（2 个含义）** | ① `agent/runtime/`（Agent Loop 所在层）② `app/product/runtime.py::Runtime`（装配+运行时管理） | **概念撞名** | **改 `Runtime` → `AppRuntime`（或 `Container`）**，消除歧义 | 进程级运行时 |
| **Scheduler** | **未实现** | 无定时/延迟调度；`JobManager` 是后台任务但未接线 | — | **未来能力**（长期运行需要，但当前不做） | — |
| **Event** | **已实现（双轨）** | ① 事实事件 `SessionEvent` 20 类（落盘）② 广播 `TypedEventBus` + 15 个字符串常量 | 否（两轨是刻意的） | **保留双轨；把 15 个常量收进 `EventName`** | 见 §2.2.5 |
| **Exception** | **已实现（但不统一）** | `AgentError` + `ErrorCode` 闭集（好）；5 个世界异常直接继承 `Exception`（P-06） | **是（两轨）** | **世界异常改继承 `AgentError`** | 见 §2.2.6 |

**一句话总结角色体系**：**这个项目并不缺抽象，缺的是"同一种职责只有一种名字"**。`Store`/`Provider`/`Seam`/`Adapter`/`Source`/`Manager` 六个词都在表达"某物的可替换实现"，其中前四个各有明确内涵，`Manager` 是多余的。

## 1.6 现有基础设施（12 项）

| # | 能力 | 现状 | 位置 | 判定 | 缺口 |
|---|---|---|---|---|---|
| 1 | **配置管理** | `Settings`（pydantic，55 字段）+ `.env` 解析 + `.env` 回写（原子替换） | `app/product/config.py:78` | **可用，结构不合理** | 无分组（P-05）；世界选择用裸 `str` 而非 `StrEnum`；`Settings.load` 114 行 |
| 2 | **日志管理** | `setup_logging(level, json_output)` 幂等替换 handler；`JsonFormatter` 输出 `ts/level/logger/message` + 5 个上下文字段（`session_id`/`turn`/`step`/`tool`/`job_id`）；httpx 降噪 | `core/observability/logging.py:17-57` | **已实现，够用** | 无 trace/correlation id 贯穿工具→子进程；无日志分级采样 |
| 3 | **异常体系** | `ErrorCode` 33 码闭集 + `AgentError`（`code`/`retryable`/`details`/`cause`/`to_json`）+ `as_agent_error`；`Cancelled(BaseException)` | `core/kernel/errors.py` | **优秀** | 世界层 5 个异常未接入（P-06） |
| 4 | **数据模型** | `StrictModel`（`extra="forbid"`，禁止静默丢字段） | `core/llm/types.py:27` | **位置错**（P-01） | 无统一的 `Result[T]`/分页/错误信封 |
| 5 | **依赖注入** | **无**。`Runtime.create` 手工 new 出全部对象并传构造参数；`ServiceContainer` 存在但 0 使用 | `app/product/runtime.py:181` | **未实现** | 见 M3/M4 |
| 6 | **组件注册** | `ToolRegistry`（工具）、`LlmRegistry`（模型）、三套 Seam（Provider） | 各自模块内 | **已实现但三套形状** | 无统一 `ComponentRegistry`；无"世界里有哪些能力"的自省接口 |
| 7 | **生命周期管理** | 散落：`Runtime.close()`（手工逐个）、`McpStdioClient.close()`、`HttpConnector.aclose()`、`ExecRegistry.close_all()`、`JobManager.shutdown()`（未用） | 15 处 `close/aclose/shutdown` | **未统一**（P-11） | 无 `Lifecycle` 协议；无 `AsyncExitStack` 收口；关闭顺序靠人记 |
| 8 | **事件总线** | `TypedEventBus`：`emit`（广播，异常吞掉）/`serial`（顺序，阻塞）/`waterfall`（可改写结果）三档 + `DispatchFailure` 记录 | `core/kernel/events.py:38` | **已实现，设计清楚** | 常量散落（P-09）；无事件 schema 版本 |
| 9 | **数据访问** | `JsonlStore`（会话，带 fsync + 断裂恢复）、`BlobStore`（内容寻址）、`MemoryStore`（JSONL）、`SpillStore`（大结果落盘）、`AttachmentStore`（哈希命名 + 原子替换） | 5 处 | **能用但不统一** | 6 种持久化各自处理路径/原子性/损坏恢复；`SessionStore` 只 1 实现 |
| 10 | **权限管理** | `DangerLevel`（READ/WRITE/DANGEROUS）+ `PermissionMode`（ASK/…) + `Rule.matches` + `Policy.check` + `Approver` Protocol；`ToolExecutor` 在**改参后**判权限 | `core/policy/permission.py` | **优秀** | `ApprovalBroker`（真实审批通道）在 api 层实现（`api.py:203`），不在 policy 层 |
| 11 | **测试体系** | 67 文件，含：分层守门、会话恢复、取消、容器、事件、压缩、漂移、20 个 mobile 测试、5 个 world 测试、live 标记（默认不跑） | `tests/` | **良好** | 无覆盖率门槛；无 `architecture test` 检查"世界契约形状"（只查 import 方向） |
| 12 | **模型管理** | `LlmRegistry`（注册 + 默认 + `from_env`）+ `ModelSelection`/`CallSpec` + `TokenMeter`（启发式 + usage 锚点） | `core/llm/registry.py`、`meter.py` | **已实现** | 无"事前 token 估算"（G7 已知缺口）；无模型能力矩阵（哪些支持图片/工具） |

## 1.7 现有架构问题清单（证据 + 影响 + 归属）

> 每条都可复现：`文件:行` 直接可跳。**不含"我觉得"型判断。**

### P-01　DTO 基类寄生在 LLM 包

**证据**

- 定义：`core/llm/types.py:27` `class StrictModel(BaseModel)`。
- 使用：`grep "from universal_agent.core.llm.types import.*StrictModel"` 命中 **18 个文件**，分布：`agent/extensions` 2、`agent/memory` 1、`agent/runtime` 1、`agent/tools` 2、`app/product` 1、`app/worlds` 3、`core/execution` 1、`core/llm` 3、`core/observability` 1、`core/policy` 1、`core/session` 2。
- 连带：`core/policy/permission.py` 为拿基类而 import `core/llm.types`，使"权限独立于模型"的原则在依赖图上不成立。

**影响**：换序列化方案（例如改用 msgspec/dataclass）要改 18 个 import；新人会以为"权限模块依赖 LLM"，与设计意图相反。

**归属**：R1 / M1。

### P-02　没有装配契约；`ServiceContainer` 与 `JobManager` 是死基础设施

**证据**

- `app/product/runtime.py:181-515` `Runtime.create` 335 行，内含 `if settings.home_world == "mock"/"mqtt"/"ha"`、`elif settings.mobile_world == "fake"` 等 6 组世界分支 + MCP/Connector/Skill 装载 + 用户开关覆盖。
- `core/kernel/container.py:44` `ServiceContainer`：`grep -rn ServiceContainer src` → 只有定义文件自身；`tests/test_kernel_container.py` 有 8 个用例。**生产 0 使用。**
- `agent/runtime/jobs.py:56` `JobManager`：`grep -rn JobManager src` → 只有定义与 `__all__`。**0 使用。**

**影响**：新增一个世界必须改 `app/product/runtime.py`（装配层），目标里"新增外部能力不应该需要修改 Agent 核心执行流程"是满足的，但"不需要改装配层"不满足——而装配层现在是一个 1,265 行文件。`ServiceContainer` 的存在会误导 AI 去用它，它却没被接线。

**归属**：R3 / M3+M4；R6 处理两个死件（接上或删除）。

### P-03　三套 Provider 接缝逐字重复

**证据**（逐行比对）

| 方法 | `music/seam.py` | `news/seam.py` | `web/seam.py` | 差异 |
|---|---|---|---|---|
| `register` | L79 | L64 | L69 | **完全相同**（`already registered` 报错文案也一样） |
| `extend` | L84 | L69 | L74 | **完全相同** |
| `has` | L87 | L72 | L77 | **完全相同** |
| `names` | L90 | L75 | L80 | **完全相同** |
| `_pick` | L93 | L78 | L83 | 仅前缀词不同（`music`/`news`/`web`） |
| `__init__` | L71 | L56 | L57 | 裁剪参数不同 |
| `XxxError` | L36 | L32 | L28 | 形状相同（`message` + `status`），各写一份 |

**影响**：加第 4 个 provider 类世界 = 复制第 4 份 40 行；修一个 bug 要改三处（例如"注册同名 provider 应否覆盖"的策略）。

**归属**：R2 / M2。

### P-04　超长函数把"登记"和"实现"混在一起

**证据**：见 §1.4.3。最关键三个：

- `build_mobile_tools` 1,880 行（`mobile/caps.py:1505-3384`）——包含 20 个能力的定义、参数模型引用、exec 闭包、判定调用、文案模板。
- `create_app` 676 行（`api.py:254-929`）——30 条路由 + `AppState` + `ApprovalBroker` + SSE。
- `Runtime.create` 335 行（`runtime.py:181-515`）。

**影响**：无法对"单个 capability"做隔离测试（测试只能整组构建再挑工具）；改动冲突概率高；AI 修改时上下文装不下，只能看到局部。

**归属**：R4（caps 拆分）、R3（create 拆分）、R5（api 拆分）。

### P-05　配置扁平 + 世界选择用裸字符串

**证据**：`app/product/config.py:78-…` `Settings` 共 **55 个字段**，横跨 9 个关注点（路径/循环/家居/手机/视觉/web/音乐/新闻/日志/模型）。`home_world: str = "mock"`、`mobile_world: str = "off"`、`web_provider: str = "http"`、`music_provider: str = "off"`、`news_provider: str = "rss"` 全是 `str`，非法值在 `Runtime.create` 里 raise（`runtime.py:400` 附近 `unknown UA_WEB_PROVIDER`）。

**影响**：拼错只在启动时发现；看不出"这 9 个字段属于家居"；想给某个世界加配置，得往同一个类里继续塞。

**归属**：R3 / M5。

### P-06　异常双轨，世界层错误丢失归因

**证据**

- `core/kernel/errors.py`：`AgentError` + 12 个子类，闭集 `ErrorCode`。
- 但：`HomeError(Exception)`（`home/model.py:92`）、`MobileError(Exception)`（`mobile/model.py:569`）、`MusicError(Exception)`（`music/seam.py:36`）、`NewsError(Exception)`（`news/seam.py:32`）、`WebError(Exception)`（`web/seam.py:28`）、`ToolError(Exception)`（`agent/tools/types.py:206`）、`HaUnavailable/HaRejected(Exception)`（`home/ha.py:58/62`）。

**影响**：这些异常 `.status` 有（世界层需要），但 `.code`/`.retryable`/`.to_json()` 没有。API 层要返回错误就得判断"是不是 AgentError"，是则 `to_json()`，否则拼字符串——这个分支目前散在调用处。

**归属**：R1 / M6。

### P-07　存储抽象有壳无位

**证据**

- `core/session/store.py:55` `SessionStore(Protocol)` 9 方法；唯一实现 `JsonlStore`（L77）**没有显式继承**（structural typing），全项目只有 `test_*` 里造过假实现。
- `Runtime.create` 直接 `JsonlStore(settings.session_dir)` 构造（`runtime.py:508` 附近），没有注入点。
- `MemoryStore`/`SpillStore`/`AttachmentStore`/`BlobStore` **均无 Protocol**。

**影响**："换存储后端"名义上可行，实际上没有任何路径（构造函数硬编码）；测试要靠 monkeypatch 而不是替换实现。

**归属**：R6（补协议 + 注入点），非紧急。

### P-08　World 契约形状不统一（已知，缺模板）

**证据**

- `HomeStore.observe()` 同步（`home/caps.py:44-`），`MobileStore.observe()` 异步（`mobile/caps.py:124-`）；两者注释里已记录这是 D-043 的刻意选择。
- home/mobile：`Store` Protocol + caps + 实现 + fake（四件套）。
- music/news/web：`Seam` + `Provider` Protocol + 实现 + fake（四件套，但接口形态不同）。
- `computer/`：9 行空壳，无任何实现。

**影响**：新增世界没有"该写哪几个文件、实现哪几个方法"的模板，只能挑一个最近的抄；抄错（例如同步 observe）不会被任何测试拦下。

**归属**：R3 / M3（给"世界"一个最小契约，但不强制 `observe` 签名统一——那是业务差异，不是架构缺陷）。

### P-09　广播事件名是散落字符串

**证据**：`EVENT_TURN_START`…`EVENT_TURN_END` 11 个（`agent/runtime/events.py:136-148`）、`EVENT_JOB_STARTED/FINISHED` 2 个（`jobs.py:26-27`）、`EVENT_TOOL_PRE_EXECUTE/POST_EXECUTE` 2 个（`tools/stages.py:28-29`）。全部是 `str` 常量，`bus.on("agent/turn-end", …)` 拼错不报错。

**影响**：静默失效。这是"最难查"的一类 bug（监听器没触发，看起来像逻辑没执行）。

**归属**：R6。

### P-10　Host 层无分层

**证据**：见 §1.2.3 第 1、2 条。`api.py` 内 `AppState`（L240，会话锁）、`ApprovalBroker`（L203）、9 个请求模型（L132-189）、30 条路由全在 `create_app` 里。

**影响**：加一个 HTTP 接口要改 676 行函数；审批逻辑在 API 层，CLI 与桌面端各有一份（`cli.py:99 ConsoleApprover`、`runtime.py:1094 _RelayApprover`），**三处审批实现**。

**归属**：R5。

### P-11　无统一生命周期

**证据**：15 处 `def close/aclose/shutdown`。`Runtime.close()`（`runtime.py:1055`）手工依次收 mcp_clients/connectors/home_store/exec_jobs/llm。`JobManager.shutdown` 无人调用。

**影响**：新增一个有后台资源的组件，很容易漏在某条关闭路径上（例如只在 `close()` 里收，忘了异常路径）。Windows 上表现为进程不退、端口占用。

**归属**：R6。

### P-12　辅助函数各写一份

**证据**：`_success`/`_failure`/`_mismatch`（`home/caps.py:128/146/161`）与 `_failure`（`mobile/caps.py:844`）。两者都把"世界异常 → `ToolOutcome(is_error=True, code=TOOL_FAILED)`"写了一遍，但字段填充略有差异（home 带 `value=snapshot`，mobile 不带）。

**影响**：同一个语义（"命令发了但设备没动" = `MISMATCH`）在两处各自解释，未来加第三个世界会写第三份。

**归属**：R4（与 caps 拆分同批做）。

---

## 1.8 本部分的判定汇总

| 维度 | 结论 | 依据 |
|---|---|---|
| 目录组织 | **合理**。三层分组 + 包内按职责分文件，无"杂物间"目录 | §1.2.2 |
| 依赖方向 | **健康**。0 环、0 越层，2 条合法但语义错的边 | §1.3 |
| 抽象体系 | **基本齐全**。缺 ProviderRegistry 复用、缺 DTO 层；无 ABC（刻意） | §1.5 |
| 基础设施 | **核心强、装配弱**。异常/事件/权限/会话优秀；DI/生命周期/配置分层缺失 | §1.6 |
| 类设计 | **大部分合理**。2 个类该拆（`Runtime`）、6 个该并（3 Seam + 3 Error） | §1.4 |
| 函数设计 | **局部失控**。16 个 >100 行，3 个必须拆 | §1.4.3 |
| 测试保护 | **良好但不均匀**。core/agent 覆盖密，app/product 靠集成测试 | §1.6 #11 |
