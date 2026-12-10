# 项目地图

> **这份文件管「是什么、在哪」，30 秒能查完。**
> 为什么这么做归 `ARCHITECTURE.md`，当时怎么定的归 `DECISIONS.md`（1,448 行）。
> 三者分工：这份给"我现在要动手"用，那两份给"我想搞清楚为什么"用。

---

## 0. 目录树就是架构图

顶层只有三个目录，**顺序即依赖方向**（上依赖下，反向由 `tests/test_layering.py` 强制）：

```
src/universal_agent/
├── core/      没有"智能体"这个概念 —— 每个包都能脱离 Agent 单独活
├── agent/     智能体本体 —— 不知道自己在哪个产品里跑
└── app/       装配与外部世界 —— 只有这里知道"这是一个产品"
```

---

## 1. 十三个包，一句话

| 组 | 包 | 一句话职责 | 不许做的事 |
|---|---|---|---|
| **core** | `kernel/` | 无业务语义的基础设施（取消、时钟、容器、事件、错误、ID） | import 任何项目内其他包 |
| | `llm/` | 模型无关的请求/流契约 + provider 适配器 | 知道 session / tool / agent 存在 |
| | `policy/` | 把"要不要问人"变成 Runtime 能力 | 知道具体工具 |
| | `session/` | 事实层：事件流、投影、修复 | import runtime / tools / policy |
| | `execution/` | **一切副作用最终从这里出去**（路径监狱、子进程） | 知道是哪个工具在调用 |
| | `observability/` | 结构化日志 + 从事件流派生指标 | 改事件流 |
| **agent** | `tools/` | 工具的定义、注册、执行、权限判定 | 自己拼路径（必须走 execution） |
| | `memory/` | 跨会话的长期笔记 | 碰 session 日志 |
| | `extensions/` | Skill / MCP / Connector 的接入点 | 被 runtime import |
| | `runtime/` | 控制层：inbox、prompt、context、**agent loop** | 知道 product 的存在 |
| **app** | `worlds/` | 六类"被操作的外部系统" | 互相 import；import runtime / session / product |
| | `visual/` | 只给人看的渲染产物（合规 SVG） | 影响模型上下文 |
| | `product/` | 装配层 + 三个入口（CLI / API / 桌面） | 被下层 import |

> **规模（行数 / 文件数）、每个包的具体能力、一次请求怎么走**，看
> **[`docs/ARCHITECTURE.html`](ARCHITECTURE.html)**——那张能力视图由
> `tests/test_arch_diagram.py` 守着，数字由 `python scripts/gen_arch.py` 刷新。
> 本文不重复写数字，避免三处各写一份然后一起过期。

> `worlds/` 占了全项目近一半代码，这是**投入倾斜**，不是结构问题。它内部每个世界都是
> 同一个六件套（见 §3），而且互不 import。`mobile` 一家就顶得上一个中小型项目——
> 一台安卓手机的 adb / 控件树 / 动作验证 / 视觉定位本来就有这么多。

**只有三个分组目录，没有第四个。**`tests/test_only_grouped_packages_at_top_level` 拦着。

---

## 2. 我要做 X，动哪里

路径都相对 `src/universal_agent/`。

| 想做的事 | 主要动 | 连带要改 |
|---|---|---|
| 加一个内置工具 | `agent/tools/builtin/` 下新增一个模块 | `agent/tools/builtin/__init__.py` 导出 · `app/product/runtime.py` 注册 |
| 加一个世界 | 新建 `app/worlds/<x>/` 六件套 | `app/product/runtime.py` 的 `Runtime.create` · `worlds.json` 默认值 |
| 换模型 / 加供应商 | `core/llm/registry.py` | 新 adapter（或复用 `openai_compat.py`）· `.env` |
| 改系统提示词 | `agent/runtime/prompt.py` 的 `IDENTITY` / `RULES` | 世界级约束走 `extra_rules`，**别写进工具描述** |
| 改步数 / 压缩 / 重试 | `agent/runtime/agent.py` 的 `AgentConfig` | `agent/runtime/compact.py` |
| 加一种会话事件 | `core/session/events.py` | `core/session/log.py` 构造方法 · `core/session/surface.py` 投影 |
| 改审批规则 | `core/policy/permission.py` | 危险等级 `DangerLevel` · CLI 的 `ConsoleApprover` |
| 接外部工具 | `agent/extensions/mcp.py`（MCP） | `agent/extensions/connector.py`（HTTP） |
| 改 CLI | `app/product/cli.py` | `core/observability` 的渲染 |
| 改 Web API | `app/product/api.py` | `frontend/src/` |
| 改桌面端 | `app/product/desktop.py` | `UniversalAgent.spec` 重打包 |
| 改用量统计 | `core/observability/metrics.py` | `app/product/api.py` 的 `/usage` |
| 改图表 | `app/visual/charts.py` | `app/visual/contract.py` 的校验 |

---

## 3. 逐文件索引

### core/kernel/ — 基础设施
- `cancel.py` — 取消令牌。
- `clock.py` — 时钟抽象。
- `container.py` — 显式服务容器。
- `errors.py` — 统一错误族。
- `events.py` — 类型化事件总线。
- `goal.py` — 目标的数据契约与状态机。
- `ids.py` — 标识符类型。
- `todo.py` — 待办清单的数据契约。

### core/llm/ — 模型接入
- `types.py` — 数据契约。
- `adapter.py` — Provider 适配器协议（唯一方法 `stream`）。
- `openai_compat.py` — OpenAI `/chat/completions` 兼容（DeepSeek / Qwen / Ollama / vLLM）。
- `registry.py` — Provider 注册与模型路由。
- `fold.py` — 流折叠：`StreamChunk` 流 → `AssistantMessage`。
- `retry.py` — 只在"一个 chunk 都没发出去"时重试。
- `meter.py` — Token 记账与上下文压力。

### core/session/ — 事实层
- `events.py` — 事件信封 + 类型闭集 + 消息载荷解析。
- `log.py` — **事件流的唯一写入入口**。
- `surface.py` — 事件流 → 模型实际看到的消息序列。
- `projection.py` — 从事件流算出的只读视图。
- `store.py` — 持久化：JSONL 是唯一事实。
- `repair.py` — 把"没写完的会话"修成"可以继续的会话"。
- `goal.py` — 目标的服务层（从事件流折出，写回变更）。
- `commands.py` — 斜杠命令：不经过模型。

### core/policy/ · core/execution/ · core/observability/
- `policy/permission.py` — 档位、规则、审批配对、危险等级。
- `execution/base.py` — 执行环境协议（所有副作用的唯一出口）。
- `execution/local.py` — **路径监狱** + 可取消子进程 + 输出上限。
- `execution/process.py` — 子进程创建与终止。
- `execution/handles.py` — 可观察的句柄：超时不等同杀掉重跑。
- `execution/output.py` — 输出截断与解码。
- `observability/logging.py` — 结构化日志。
- `observability/metrics.py` — `SessionMetrics.from_events`。

### agent/runtime/ — 控制层
- `agent.py` — **Agent Loop**（`max_steps` / turn / step 都在这里）。
- `inbox.py` — 收件箱，也是"人在环里插话"的唯一入口。
- `prompt.py` — System Prompt 组装（`IDENTITY` / `RULES` / `ContextSource`）。
- `agents_md.py` — `AGENTS.md` 层级加载：往上逐级找，近的排后面。
- `context.py` — 把 session 事实裁剪成一次请求放得下的消息列表。
- `compact.py` — 上下文压缩：最早一段折叠成摘要。
- `drift.py` — 把"它在原地打转"变成一句能读到的提示。
- `jobs.py` — 后台任务：跑长任务时用户还能继续发指令。
- `events.py` — 运行时推给 UI 的事件载荷 + `agent/pre-step` 的决策载荷。

### agent/tools/ — 工具运行时
- `types.py` — `ToolDefinition` / `ToolContext` / `ToolOutcome`。
- `registry.py` — 注册表（含 `subset()` / `unregister()`）。
- `executor.py` — 参数校验 → 拦截链 → 权限判定 → 执行 → 拦截链 → 归一化结果。
- `stages.py` — `tools/pre-execute` / `tools/post-execute` 的载荷：位置本身就是契约。
- `spill.py` — 大输出落盘，回一个定位符。
- `builtin/files.py` — 读 / 写 / 改 / glob / grep。
- `builtin/shell.py` — 命令与后台进程。
- `builtin/todo.py` · `builtin/goal.py` · `builtin/task.py` — 清单 / 目标 / 子代理。

### agent/extensions/ · agent/memory/
- `extensions/skill.py` — 可被激活的指令包（markdown frontmatter）。
- `extensions/skill_install.py` — 让模型自己装 SKILL.md（只允许 https、有大小上限）。
- `extensions/mcp.py` — MCP 客户端（stdio）。
- `extensions/connector.py` — 把外部 HTTP 服务声明成工具包。
- `memory/store.py` — 跨会话长期笔记。

### app/product/ — 装配与入口
- `runtime.py` — **装配层**：把各层实例拼成能对话的 Agent（全项目最厚的单文件）。
- `config.py` — 配置（`Settings.load`）。
- `profiles.py` — `Profile` 是**数据**，`Agent` 从不知道它存在。
- `cli.py` — 命令行（最薄的入口）。
- `api.py` — HTTP API + SSE 流式对话。
- `desktop.py` — 桌面启动器：一个进程里后端 + 窗口。
- `export.py` — 会话导出（markdown / json）。
- `summary.py` — 把一次工具调用压成一行人能读的摘要。

### app/visual/
- `charts.py` — 结构化数据 → SVG 图表。
- `contract.py` — 内联图表的渲染契约与校验。

### app/worlds/ — 六类外部系统
每个世界同一个六件套：`model.py`（领域模型）· `caps.py`（能力声明，只说"能看什么"）· `seam.py`（provider 接缝）· `providers/`（实现）· `tools.py`（工具定义）· `fake.py`（离线假实现）。**世界之间禁止互相 import。**

| 世界 | 状态 | 全部文件 |
|---|---|---|
| `home/` | 可用（mock / mqtt / ha 三种后端） | `model.py` `caps.py` `mock.py` `mqtt.py` `ha.py` |
| `mobile/` | 可用（adb，20 个工具，最厚的一个世界） | `model.py` `caps.py` `adb.py` `dump.py` `apps.py` `verify.py` `vision.py` `sensitive.py` `attribution.py` `attachments.py` `fake.py` |
| `music/` | 可用（seam + kugou） | `model.py` `seam.py` `tools.py` `providers/fake.py` `providers/kugou.py` |
| `news/` | 可用（seam + rss） | `model.py` `seam.py` `tools.py` `providers/fake.py` `providers/rss.py` |
| `web/` | 可用（W0 只读抓取） | `model.py` `seam.py` `tools.py` `extract.py` `providers/http.py` |
| `computer/` | **空壳** | 只有 `__init__.py`，等第一个真实后端 |

---

## 4. 五条不变量

任何改动都不能破这五条：

1. **依赖单向。** 由 `tests/test_layering.py` 强制，反向即错；顶层不许冒出第 14 个包。
2. **会话日志是唯一事实来源。** 模型看到的永远是 `surface` 的投影，不是被改过的历史。
3. **一切副作用只能从 `execution/` 出去。** `tools` 不知道是本地、容器还是远端。
4. **world 开关只影响模型可见性，不碰后台连接。** 关掉不等于断电。
5. **专有目录只允许专有工具写。** `.ua/` 下的技能、日志、补丁不许 `edit_file` 碰。

---

## 5. 怎么让这两份文档不烂

**规则：加 / 删 / 重命名任何一个模块，同一次提交里改这两份文档。**

| 文档 | 回答什么 | 谁守着它 |
|---|---|---|
| `docs/MAP.md`（本文） | **在哪**——逐文件索引、改 X 动哪里 | `tests/test_docs_layout.py` |
| [`docs/ARCHITECTURE.html`](ARCHITECTURE.html) | **能做什么**——能力视图 + 一次请求怎么走 | `tests/test_arch_diagram.py` |
| [`docs/DSH_ARCHITECTURE.html`](DSH_ARCHITECTURE.html) | **别人做到哪**——dsh 61 个域的能力对照（外部快照） | 无（标了快照日期） |
| [`docs/ENGINE_GAP.md`](ENGINE_GAP.md) | **还差什么**——引擎内核 26 包逐项体检（临时报告，修完就删） | 无（体检报告，不是长期文档） |

靠自觉会烂——`ARCHITECTURE.md` 的旧 §4 就烂过：列了 14 个不存在的文件
（`compaction.py` / `contracts.py` / `pipeline.py` / `approval.py` / `rules.py` /
`port.py` / `sandbox_docker.py` / `recall.py` / `trace.py` / `usage.py` / `lifecycle.py` /
`plugin.py` / `schema.py` / `devices.py`），漏了 62 个真实文件。所以两条守卫都是
**结构性**的，不靠人记得：

- `test_docs_layout.py`：本文提到的每个 `.py` 必须存在，每个真实的 `.py` 必须被提到。
- `test_arch_diagram.py`：架构图的 `packages` 必须与真实包集合**完全相同**（新建一个包
  而没写进图，测试直接红），`worlds` 必须与 `app/worlds/` 下的真实目录相同，
  每个包至少一条能力描述。

新增一个模块时的完整动作，只有三步：

1. 建目录 + 写 `__init__.py`（第一行 docstring 就是它的"一句话职责"）；
2. 在 `docs/ARCHITECTURE.html` 的数据块里加一条 `{group, pkg, summary, caps}`；
3. 在本文 §3 加一行文件索引。

第 2、3 步漏一个，测试会指名道姓告诉你漏了哪个。
