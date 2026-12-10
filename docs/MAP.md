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

| 组 | 包 | 行数 | 一句话职责 | 不许做的事 |
|---|---|---:|---|---|
| **core** | `kernel/` | 919 | 无业务语义的基础设施（取消、时钟、容器、事件、错误、ID） | import 任何项目内其他包 |
| | `llm/` | 1,387 | 模型无关的请求/流契约 + provider 适配器 | 知道 session / tool / agent 存在 |
| | `policy/` | 176 | 把"要不要问人"变成 Runtime 能力 | 知道具体工具 |
| | `session/` | 1,612 | 事实层：事件流、投影、修复 | import runtime / tools / policy |
| | `execution/` | 730 | **一切副作用最终从这里出去**（路径监狱、子进程） | 知道是哪个工具在调用 |
| | `observability/` | 143 | 结构化日志 + 从事件流派生指标 | 改事件流 |
| **agent** | `tools/` | 1,940 | 工具的定义、注册、执行、权限判定 | 自己拼路径（必须走 execution） |
| | `memory/` | 181 | 跨会话的长期笔记 | 碰 session 日志 |
| | `extensions/` | 1,372 | Skill / MCP / Connector 的接入点 | 被 runtime import |
| | `runtime/` | 1,829 | 控制层：inbox、prompt、context、**agent loop** | 知道 product 的存在 |
| **app** | `worlds/` | 13,315 | 六类"被操作的外部系统" | 互相 import；import runtime / session / product |
| | `visual/` | 338 | 只给人看的渲染产物（合规 SVG） | 影响模型上下文 |
| | `product/` | 3,905 | 装配层 + 三个入口（CLI / API / 桌面） | 被下层 import |

> `worlds/` 占 47% 是**投入倾斜**，不是结构问题。它内部每个世界都是同一个六件套（见 §3），
> 而且互不 import。`mobile` 一家 9,071 行——一台安卓手机的 adb / 控件树 / 验证 / 视觉定位
> 本来就有这么多。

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
- `context.py` — 把 session 事实裁剪成一次请求放得下的消息列表。
- `compact.py` — 上下文压缩：最早一段折叠成摘要。
- `drift.py` — 把"它在原地打转"变成一句能读到的提示。
- `jobs.py` — 后台任务：跑长任务时用户还能继续发指令。
- `events.py` — 运行时推给 UI 的事件载荷。

### agent/tools/ — 工具运行时
- `types.py` — `ToolDefinition` / `ToolContext` / `ToolOutcome`。
- `registry.py` — 注册表（含 `subset()` / `unregister()`）。
- `executor.py` — 参数校验 → 权限判定 → 执行 → 归一化结果。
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
- `runtime.py` — **装配层**：把各层实例拼成能对话的 Agent（1,193 行，全项目最厚）。
- `config.py` — 配置（`Settings.load`）。
- `profiles.py` — `Profile` 是**数据**，`Agent` 从不知道它存在。
- `cli.py` — 命令行（349 行，最薄的入口）。
- `api.py` — HTTP API（856 行）。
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
| `mobile/` | 可用（adb，20 个工具，最厚 9,071 行） | `model.py` `caps.py` `adb.py` `dump.py` `apps.py` `verify.py` `vision.py` `sensitive.py` `attribution.py` `attachments.py` `fake.py` |
| `music/` | 可用（seam + kugou） | `model.py` `seam.py` `tools.py` `providers/fake.py` `providers/kugou.py` |
| `news/` | 可用（seam + rss） | `model.py` `seam.py` `tools.py` `providers/fake.py` `providers/rss.py` |
| `web/` | 可用（W0 只读抓取） | `model.py` `seam.py` `tools.py` `extract.py` `providers/http.py` |
| `computer/` | **空壳（9 行）** | 只有 `__init__.py`，等第一个真实后端 |

---

## 4. 五条不变量

任何改动都不能破这五条：

1. **依赖单向。** 由 `tests/test_layering.py` 强制，反向即错；顶层不许冒出第 14 个包。
2. **会话日志是唯一事实来源。** 模型看到的永远是 `surface` 的投影，不是被改过的历史。
3. **一切副作用只能从 `execution/` 出去。** `tools` 不知道是本地、容器还是远端。
4. **world 开关只影响模型可见性，不碰后台连接。** 关掉不等于断电。
5. **专有目录只允许专有工具写。** `.ua/` 下的技能、日志、补丁不许 `edit_file` 碰。

---

## 5. 怎么保持这份文件不烂

**规则：加 / 删 / 重命名任何一个 `.py`，同一次提交里改这份文件。**

靠自觉会烂——`ARCHITECTURE.md` 的旧 §4 就烂过：列了 14 个不存在的文件
（`compaction.py` / `contracts.py` / `pipeline.py` / `approval.py` / `rules.py` /
`port.py` / `sandbox_docker.py` / `recall.py` / `trace.py` / `usage.py` / `lifecycle.py` /
`plugin.py` / `schema.py` / `devices.py`），漏了 62 个真实文件。

所以配了一条测试 `tests/test_docs_layout.py`：**这份文件提到的每个 `.py` 必须存在，
每个真实的 `.py` 必须被这份文件提到。** 它和 `test_layering.py` 守依赖一样守这份地图。
