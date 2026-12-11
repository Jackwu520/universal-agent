# 项目地图

> **这份文件管「是什么、在哪」，30 秒能查完。**
> 为什么这么做归仓库根的 `ARCHITECTURE.md`，当时怎么定的归 `DECISIONS.md`。
> 三者分工：这份给"我现在要动手"用，那两份给"我想搞清楚为什么"用。
>
> 守门测试：`tests/architecture/test_docs_layout.py`（每个 `.py` 必须在册、路径必须真实）。

---

## 0. 目录树就是架构图

顶层是 **5 个分区**。分区回答的是"这属于谁的职责"，**不是依赖方向**——
依赖顺序编码在 `tests/architecture/test_layering.py` 的 `RANK` 里，坐标是分区下的子包。

```
src/universal_agent/
├── agent/           智能体本体。不知道自己在哪个产品里跑
│   ├── kernel/          不会说"智能体"这三个字：时钟、取消、ID、事件、错误、Goal/Todo 契约
│   ├── intelligence/    模型接入与提示词：只知道 messages in / messages out
│   ├── context/         会话事实、上下文装配、记忆、导出
│   └── runtime/         Agent Loop、inbox、后台任务、漂移检测
├── extensions/      可以拔掉的扩展。本体只看得见它们的契约
│   ├── capabilities/    工具运行时、内置工具、技能
│   ├── worlds/          六类被操作的外部系统，各自独立、互不 import
│   └── integrations/    MCP 客户端、外部服务接入
├── security/        这一步能不能做：权限档位、glob 规则、审批协议
│   ├── policy/          当前唯一有实现的子包
│   └── approval|audit|authorization|sandbox|identity|contracts/   预留位
├── platform/        技术平台。不知道"智能体"要做什么
│   ├── configuration/   配置：env + .env + 默认值 → 一个 Settings
│   ├── infrastructure/  一切副作用与观察：执行环境、日志、指标
│   ├── services/        服务容器（当前只有测试用）
│   ├── events/          事件子系统归属地（当前为空，见 §1 说明）
│   ├── plugins/         插件运行系统（当前为空，6 个预留子包）
│   └── bootstrap/       组合根：唯一知道"这是一个产品"的地方
└── interfaces/      人从这里进来
    ├── cli/ api/ desktop/   三个入口
    └── voice/ device_gateway/ notifications/   预留位
```

分区之外还有 5 个仓库顶层区，它们不是代码，是"怎么跑"：

| 区 | 装什么 |
|---|---|
| `applications/` | 可运行的入口：`personal` / `headless` / `local` |
| `bundles/` | 插件组合包：`base` / `personal_assistant` / `mobile_control` / `smart_home` / `voice_interaction` |
| `profiles/` | 运行配置方案：`personal.yaml` / `headless.yaml` / `local.yaml` |
| `config/` | 系统配置模板：`default.yaml` / `logging.yaml` |
| `data/` | 本地运行数据：`memory/` / `sessions/` / `storage/` |

---

## 1. 五个分区，一句话

| 分区 | 一句话职责 | 不许做的事 |
|---|---|---|
| `agent/` | 智能体本体：底座、模型、上下文、循环 | import `extensions` 的**实现**（只能看 `capabilities/contracts`）；知道自己在哪个产品里跑 |
| `extensions/` | 可拔掉的扩展：能力、世界、外部接入 | 之间横向 import 抄近路（尤其 worlds 之间）；被 `agent` 反向实现依赖 |
| `security/` | 把"要不要问人"变成可执行判定 | 知道具体工具 |
| `platform/` | 技术平台：配置、执行、日志、指标、装配 | 知道"智能体"要做什么 |
| `interfaces/` | HTTP / CLI / 桌面 / 语音 / 设备网关 | 承载业务逻辑（只做翻译与转发） |

子包层面的分层坐标（`RANK`，数字小的在下）：

```
0  agent/kernel            6  agent/runtime
1  agent/intelligence      7  interfaces
2  security                8  platform/bootstrap
3  platform/{infrastructure, configuration, services, events, plugins}
4  extensions/capabilities
5  agent/context · extensions/{integrations, worlds}
```

`security` 与 `interfaces` 是**扁平分区**：内部子包不单独排序，整区共用一个坐标。

> **规模（行数 / 文件数）、每个包的具体能力、一次请求怎么走**，看
> [`../ARCHITECTURE.html`](../ARCHITECTURE.html)——那张能力视图由
> `tests/architecture/test_arch_diagram.py` 守着，数字由 `python scripts/gen_arch.py` 刷新。
> 本文不重复写数字，避免三处各写一份然后一起过期。

> `extensions/worlds/` 占了全项目近一半代码，这是**投入倾斜**，不是结构问题。
> 它内部每个世界都是同一个形状，而且互不 import。`mobile` 一家就顶得上一个中小型
> 项目——一台安卓手机的 adb / 控件树 / 动作验证 / 视觉定位本来就有这么多。

> `platform/events/` 与 `extensions/worlds/contracts/` 是**预留位**，刻意不写代码。
> 尤其 `platform/events` **不做** kernel 事件总线的 re-export：同一套总线有两个
> import 路径，订阅关系就会变成"看你从哪儿 import"的谜题。

---

## 2. 我要做 X，动哪里

路径都相对 `src/universal_agent/`。

| 想做的事 | 主要动 | 连带要改 |
|---|---|---|
| 加一个内置工具 | `extensions/capabilities/tools/definitions/` 下新增一个模块 | 同目录 `__init__.py` 导出 · `platform/bootstrap/application.py` 注册 |
| 加一个世界 | 新建 `extensions/worlds/<x>/`：`__init__ / model / seam / tools / providers / fake` | `platform/bootstrap/application.py` 的 `Runtime.create` · `worlds.json` 默认值 |
| 让世界多一种后端 | 该世界 `seam.py` 的 provider 分支 | 同世界 `providers/` 下新增一个实现 |
| 加一个模型供应商 | `agent/intelligence/providers/` 新增适配器 | `agent/intelligence/routing/registry.py` 注册 |
| 改上下文预算 / 裁剪顺序 | `agent/context/builder/builder.py` | `agent/context/builder/compact.py`（超预算时折叠哪一段） |
| 加一种会话事件 | `agent/context/session/events.py` | `agent/context/session/surface.py`（决定模型看到什么）· `agent/context/session/projection.py` |
| 改记忆检索 | `agent/context/memory/providers/store.py` | 注入上限在 `agent/context/builder/builder.py` |
| 加权限档位 / 改判定 | `security/policy/permission.py` | 审批回调在 `agent/runtime/agent_loop/loop.py` |
| 加一个入口（语音 / 设备网关） | 新建 `interfaces/<x>/` | `platform/bootstrap/application.py` 暴露 `Runtime` |
| 改装配顺序 | `platform/bootstrap/application.py` | `agent/context/builder/profiles.py`（哪些工具对模型可见） |
| 接一个新的 MCP server | `extensions/integrations/mcp/client.py` | 配置在 `platform/configuration/config.py` |
| 改执行环境（容器 / 远端） | `platform/infrastructure/execution/` 新增实现 | 协议在 `platform/infrastructure/execution/base.py` |
| 加一个后台任务类型 | `agent/runtime/task/jobs.py` | 工具入口在 `extensions/capabilities/tools/definitions/task.py` |
| 加一套运行方案 | `profiles/<name>.yaml` + `applications/<name>/` 下的入口 | 组合包里列要装哪些世界 `bundles/<name>/bundle.yaml` |

---

## 3. 逐文件索引

> `__init__.py` 是包的骨架、`__main__.py` 是入口，两者不单独登记。
> 加了 / 删了 / 改名了任何一个模块，同一次提交里改这一节。

**agent/kernel/** — 底座，7 个模块

| 文件 | 干什么 |
|---|---|
| `agent/kernel/types/clock.py` | 时钟抽象（测试可注入） |
| `agent/kernel/types/cancel.py` | 取消令牌 |
| `agent/kernel/types/ids.py` | ID 生成 |
| `agent/kernel/types/goal.py` | Goal 数据契约与状态机 |
| `agent/kernel/types/todo.py` | Todo 列表契约 |
| `agent/kernel/events/bus.py` | 类型化事件总线：emit / serial / waterfall |
| `agent/kernel/exceptions/errors.py` | 统一错误族（带 code，可序列化） |

**agent/intelligence/** — 模型与提示词，8 个模块

| 文件 | 干什么 |
|---|---|
| `agent/intelligence/contracts/types.py` | 消息 / 块 / StrictModel 等跨模块契约 |
| `agent/intelligence/contracts/adapter.py` | `LlmAdapter` 协议：唯一方法 `stream` |
| `agent/intelligence/contracts/fold.py` | StreamChunk → AssistantMessage |
| `agent/intelligence/contracts/meter.py` | token 记账 |
| `agent/intelligence/providers/openai_compat.py` | OpenAI 兼容适配器（SSE） |
| `agent/intelligence/routing/registry.py` | Provider 注册与模型路由 |
| `agent/intelligence/routing/retry.py` | 重试（只在"一个 chunk 都没发出去"时） |
| `agent/intelligence/prompting/prompt.py` | IDENTITY / RULES / ContextSource 装配 |

**agent/context/** — 事实与记忆，14 个模块

| 文件 | 干什么 |
|---|---|
| `agent/context/session/events.py` | 事件信封 + 闭集类型（未知类型 fail-closed） |
| `agent/context/session/log.py` | `SessionLog`：事件流的唯一写入入口 |
| `agent/context/session/surface.py` | 事件流 → 模型实际看到的消息序列 |
| `agent/context/session/store.py` | JSONL 是唯一事实，SQLite 索引可重建 |
| `agent/context/session/projection.py` | 读侧投影 |
| `agent/context/session/repair.py` | 崩溃后的日志修复 |
| `agent/context/session/commands.py` | 斜杠命令 |
| `agent/context/session/goal.py` | 目标服务层 |
| `agent/context/session/export.py` | 会话导出（markdown / json） |
| `agent/context/builder/builder.py` | 把事实裁剪成一次请求放得下 |
| `agent/context/builder/compact.py` | 最早一段折叠成摘要 |
| `agent/context/builder/agents_md.py` | AGENTS.md 注入 |
| `agent/context/builder/profiles.py` | Profile 是**数据**，Agent 从不知道它存在 |
| `agent/context/memory/providers/store.py` | 长期笔记：JSONL + 关键词检索 |

**agent/runtime/** — 控制层，5 个模块

| 文件 | 干什么 |
|---|---|
| `agent/runtime/agent_loop/loop.py` | Agent Loop：step 上限 / turn / 步数耗尽返回 BLOCKED |
| `agent/runtime/agent_loop/drift.py` | 原地打转检测 |
| `agent/runtime/agent/inbox.py` | 人插话通道 |
| `agent/runtime/task/jobs.py` | 后台任务管理 |
| `agent/runtime/state/events.py` | 运行状态事件（turn 开始 / 结束） |

**extensions/capabilities/** — 能做什么，14 个模块

| 文件 | 干什么 |
|---|---|
| `extensions/capabilities/contracts/types.py` | `ToolDefinition` / `ToolOutcome` / 五态闭集 |
| `extensions/capabilities/tools/definitions/files.py` | 6 个文件工具 |
| `extensions/capabilities/tools/definitions/shell.py` | 3 个 shell 工具 |
| `extensions/capabilities/tools/definitions/goal.py` | get_goal / update_goal |
| `extensions/capabilities/tools/definitions/todo.py` | todo_write |
| `extensions/capabilities/tools/definitions/task.py` | 子代理工具 |
| `extensions/capabilities/tools/registry/registry.py` | 工具注册表（subset / unregister） |
| `extensions/capabilities/tools/executor/executor.py` | 校验 → 权限 → 执行 → 归一化 |
| `extensions/capabilities/tools/executor/spill.py` | 超长结果落盘，只回定位符 |
| `extensions/capabilities/tools/executor/stages.py` | 执行阶段切分 |
| `extensions/capabilities/tools/definitions/visual/charts.py` | 3 个图表工具（不进模型上下文） |
| `extensions/capabilities/tools/definitions/visual/contract.py` | SVG 合规校验 |
| `extensions/capabilities/skills/skill.py` | Skill：可被激活的指令包 |
| `extensions/capabilities/skills/install.py` | 模型自己装 SKILL.md（只允许 https + 大小上限） |

**extensions/worlds/** — 外部系统，31 个模块

| 文件 | 干什么 |
|---|---|
| `extensions/worlds/mobile/resources/model.py` | 手机状态模型 |
| `extensions/worlds/mobile/providers/adb.py` | adb 连接与指令下发 |
| `extensions/worlds/mobile/providers/fake.py` | 假设备（测试与离线演示） |
| `extensions/worlds/mobile/services/attribution.py` | 动作失败归因 |
| `extensions/worlds/mobile/resources/dump.py` | 控件树读取与裁剪 |
| `extensions/worlds/mobile/resources/vision.py` | 视觉定位 |
| `extensions/worlds/mobile/resources/attachments.py` | 截图等附件落盘 |
| `extensions/worlds/mobile/services/caps.py` | 20 个手机工具 |
| `extensions/worlds/mobile/services/verify.py` | 动作后验证 |
| `extensions/worlds/mobile/services/sensitive.py` | 敏感页判定（配套 `sensitive_features.json`） |
| `extensions/worlds/mobile/resources/apps.py` | 应用名 → 包名（真机核对过的表） |
| `extensions/worlds/home/model.py` | 住宅设备状态模型 |
| `extensions/worlds/home/caps.py` | 7 个住宅工具 |
| `extensions/worlds/home/ha.py` | Home Assistant 后端 |
| `extensions/worlds/home/mqtt.py` | MQTT 后端 |
| `extensions/worlds/home/mock.py` | mock 后端 |
| `extensions/worlds/music/model.py` | 曲目模型 |
| `extensions/worlds/music/seam.py` | 按能力选 provider |
| `extensions/worlds/music/tools.py` | now_playing / search / play |
| `extensions/worlds/music/providers/kugou.py` | 酷狗 |
| `extensions/worlds/music/providers/fake.py` | 假数据 |
| `extensions/worlds/news/model.py` | 新闻条目模型 |
| `extensions/worlds/news/seam.py` | 多源聚合策略 |
| `extensions/worlds/news/tools.py` | news_weekly |
| `extensions/worlds/news/providers/rss.py` | RSS 抓取 |
| `extensions/worlds/news/providers/fake.py` | 假数据 |
| `extensions/worlds/web/model.py` | 页面模型 |
| `extensions/worlds/web/extract.py` | 正文提取 |
| `extensions/worlds/web/seam.py` | 抓取策略选择 |
| `extensions/worlds/web/tools.py` | web_fetch |
| `extensions/worlds/web/providers/http.py` | 匿名 HTTP（不执行 JS、不带登录态） |

**extensions/integrations/** — 外部接入，2 个模块

| 文件 | 干什么 |
|---|---|
| `extensions/integrations/mcp/client.py` | MCP 客户端（stdio 传输） |
| `extensions/integrations/external_apis/connector.py` | 把外部 HTTP 服务声明成工具包 |

**security/** — 权限，1 个模块

| 文件 | 干什么 |
|---|---|
| `security/policy/permission.py` | 4 档权限 + glob 规则 + 审批协议 |

**platform/infrastructure/** — 副作用与观察，8 个模块

| 文件 | 干什么 |
|---|---|
| `platform/infrastructure/execution/base.py` | 执行环境协议：`FileSystem` / `ShellRunner` |
| `platform/infrastructure/execution/local.py` | 本地实现 + **路径监狱** |
| `platform/infrastructure/execution/process.py` | 可取消子进程 + 进程组终止 |
| `platform/infrastructure/execution/handles.py` | 可观察句柄（超时 ≠ 杀掉重跑） |
| `platform/infrastructure/execution/output.py` | 输出截断与解码 |
| `platform/infrastructure/logging/logging.py` | 结构化 JSON 日志 |
| `platform/infrastructure/observability/metrics.py` | 从事件流派生 `SessionMetrics` |
| `platform/infrastructure/observability/summary.py` | 一次工具调用压成一行人能读的摘要 |

**platform/configuration/** — 配置，1 个模块

| 文件 | 干什么 |
|---|---|
| `platform/configuration/config.py` | `Settings.load()`：env + .env + 默认值 |

**platform/services/** — 服务容器，1 个模块

| 文件 | 干什么 |
|---|---|
| `platform/services/registry/container.py` | 服务容器：注册 / 解析 / 子 scope（当前只有测试用） |

**platform/bootstrap/** — 组合根，1 个模块

| 文件 | 干什么 |
|---|---|
| `platform/bootstrap/application.py` | `Runtime.create()`：装配全系统（全项目最厚的单文件） |

**interfaces/** — 入口，3 个模块

| 文件 | 干什么 |
|---|---|
| `interfaces/cli/cli.py` | 命令行入口（最薄的一个） |
| `interfaces/api/app.py` | HTTP API + SSE 流式对话 |
| `interfaces/desktop/desktop.py` | 桌面窗口：一个进程里同时跑后端和 WebView |

---

## 4. 三步检索法

1. **先认分区**：我要改的事属于"智能体本体"（agent）、"能拔掉的扩展"（extensions）、
   "能不能做"（security）、"技术平台"（platform），还是"人怎么进来"（interfaces）？
   ——这一步就能砍掉 80% 的搜索范围。
2. **再认子包**：在 `agent` 里是"底座 / 模型 / 上下文 / 循环"哪一个？
   在 `platform` 里是"配置 / 执行 / 日志 / 装配"哪一个？
3. **最后看边**：`tests/architecture/test_layering.py` 的 `RANK` 是依赖方向的事实来源。
   想确认"这个子包能不能 import 那一个"，看 `RANK` 比看代码更快。

> 找不到就说明地图漏了：改 `docs/architecture/MAP.md` 是**同一个提交**的一部分，
> `tests/architecture/test_docs_layout.py` 会拦。

---

## 5. 从 11 包到 5 分区的搬迁对照

上一版是 11 个平行顶层包，**顺序即依赖方向**。这一版把依赖顺序拆成两件事：
分区管职责，`RANK` 管依赖。搬迁是机械的（0 处相对导入，全是绝对路径）：

| 旧 | 新 |
|---|---|
| `kernel/` | `agent/kernel/` |
| `intelligence/models/` | `agent/intelligence/contracts/` |
| `intelligence/models/providers/` | `agent/intelligence/providers/` |
| `intelligence/models/routing/` | `agent/intelligence/routing/` |
| `intelligence/prompts/` | `agent/intelligence/prompting/` |
| `context/session/` | `agent/context/session/` |
| `context/context_builder/` | `agent/context/builder/` |
| `context/memory/storage/` | `agent/context/memory/providers/` |
| `agent/runtime/agent_loop/loop.py` | `agent/runtime/agent_loop/loop.py` |
| `runtime/autonomy/` | `agent/runtime/agent_loop/` |
| `agent/runtime/agent/inbox.py` | `agent/runtime/agent/inbox.py` |
| `capabilities/` | `extensions/capabilities/` |
| `extensions/capabilities/contracts/types.py` | `extensions/capabilities/contracts/types.py` |
| `worlds/` | `extensions/worlds/` |
| `worlds/mobile/models/` + `perception/` + `apps/` | `extensions/worlds/mobile/resources/` |
| `worlds/mobile/actions/` | `extensions/worlds/mobile/services/` |
| `worlds/mobile/runtime/` | `extensions/worlds/mobile/providers/` |
| `integrations/` | `extensions/integrations/` |
| `security/` | `security/`（路径不变，`authentication/` → `identity/`） |
| `infrastructure/configuration/` | `platform/configuration/` |
| `infrastructure/` 其余 | `platform/infrastructure/` |
| `infrastructure/persistence/` | `platform/infrastructure/storage/` |
| `platform/services/registry/container.py` | `platform/services/registry/container.py` |
| `platform/bootstrap/application.py` | `platform/bootstrap/application.py` |
| `agent/context/builder/profiles.py` | `agent/context/builder/profiles.py` |
| `interfaces/` | `interfaces/`（路径不变） |

搬迁后合并掉的空占位包：`capabilities/discovery`、`capabilities/registry`、
`context/history`、`context/memory/{retrieval,extraction,management}`、
`integrations/plugins`、`intelligence/{multimodal,models/capabilities}`、
`infrastructure/cache`、`interfaces/notifications`、`kernel/entities`、
`kernel/lifecycle`、`runtime/autonomy`、`worlds/registry`、
`worlds/mobile/{models,perception,actions,apps,runtime}`。

它们原本都只有一句 docstring、零代码。合并后的归属在 §1 的分层坐标与 §3 的索引里。
