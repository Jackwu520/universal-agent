# Decisions

> 两种条目：
> - **D-xxx（已决）**：我基于工程判断直接定的，属于实现级决策；你随时可以推翻，推翻要改成 P 项重议。
> - **P-xxx（待确认）**：影响全局形状的架构决策，**必须你拍板后我才动手**。
>
> 一条 ADR 必须写"否决了什么"，否则半年后没人知道当时为什么没选另一条路。

---

# 已确认（P → 采纳）

> **2026-12-03 确认方式**：用户指令「直接删除原来的 agent 文件夹新创建一个开始做」，
> 视为对下列推荐方案的授权。四项全部按推荐执行，已转为实现约束。
> 你随时可以推翻；推翻时把条目改回 P 项重议，并接受对应返工。

| 决策 | 采纳 | 落地位置 |
|---|---|---|
| P-001 内核契合度 | **A 忠实内核 + 精简外围** | 11 条 P0 机制全保留；投影 28→8；不做 zstd/迁移链 |
| P-002 并发模型 | **A asyncio 单事件循环** | 全部 IO async；阻塞只在 `execution` 层 `to_thread` |
| P-003 Session 存储 | **A JSONL 事实（SQLite 索引推迟）** | `session/store.py`：`JsonlStore` |
| P-004 V1 边界 | **A 到 P16（不含 Web UI）** | 见 `ARCHITECTURE.md` |
| P-005 工具并行 | **fail-closed**（严格 `concurrency_safe=True` 才并行） | P5 落地 |

以下是确认时的原始分析，保留以便回溯。

---

# 待确认（P）

## P-001 内核契合度：照抄多少 DSH 的机制？

DSH 有 11 条 P0 机制（`ARCHITECTURE.md` §3.3）。全部保留 vs 只保留"能跑起来"的部分，是第一个岔路口。

| 方案 | 内容 | 优点 | 缺点 |
|---|---|---|---|
| **A（推荐）忠实内核 + 精简外围** | 11 条 P0 全保留；投影 28→8、砍 zstd/segment/迁移链、砍 PTC/ACP/SDK | 真正具备崩溃恢复、压缩不丢事实、审批可审计、换模型/Core 不改；工期可控 | 代码量仍不小，V1 估计 8–12k 行 |
| B 产品优先最小内核 | 只做 turn/step + 日志 + 工具 + 权限；不做 surface replace、投影框架、压缩 | 最快见到能用的产品，省 30–40% 工作量 | 压缩/审计/fork/缓存后期全部返工；"日志即事实"退化成"日志是备份"，等于放弃核心优势 |
| C 逐符号对齐 | 连 28 个投影 key、zstd 帧、SQLite segment、PTC 全做 | 与 DSH 等价度最高，未来可对拍 | 工期 2–3 倍，大量机制对单人产品无收益 |

**推荐 A。** 理由：B 省下的时间会在 Phase 10（压缩）和 Phase 19（fork）加倍还回去；
C 是"为了对齐而对齐"，我们不是要交一份 DSH 的 Python 移植作业。

---

## P-002 并发模型

| 方案 | 内容 | 优点 | 缺点 |
|---|---|---|---|
| **A（推荐）asyncio 单事件循环** | 全部 IO async；阻塞操作（fs/shell）只在 `ExecutionBackend` 里 `to_thread` / 子进程 | 与 DSH 的单线程语义最接近，取消可预测，SSE/流式天然契合，多会话并发零成本 | 任何一处同步阻塞都会卡死全进程，必须靠纪律 + 测试守 |
| B 线程 + 同步代码 | 每 turn 一个线程，工具同步调用 | 心智负担低，第三方库兼容性好 | 跨线程取消/超时/流式极易写错；等审批会白占线程；P16 多会话并发撑不住 |
| C anyio（asyncio/trio） | 结构化并发，取消作用域更严格 | 理论上更正确 | 生态与调试资料少一截；收益主要在学术层面 |

**推荐 A**，并用 `asyncio.TaskGroup` 做结构化并发（拿到 C 的一半好处，不付 C 的代价）。

---

## P-003 Session 存储

| 方案 | 内容 | 优点 | 缺点 |
|---|---|---|---|
| **A（推荐）JSONL 事实 + SQLite 索引** | `session.jsonl` 唯一事实；`index.sqlite3` 只做列表/检索，可随时重建 | 人可读可 diff；崩溃恢复简单（torn tail 截断）；索引坏了重建即可 | 两套存储，索引需同步（但它是派生的，不同步也不会丢事实） |
| B 纯 JSONL | 只有事件文件 | 最简单 | 会话多了列表/检索要全量扫；P16 之后会痛 |
| C 纯 SQLite 事件表 | 事件存表里 | 查询/事务强 | 事件是追加流不是关系数据；崩溃恢复不如文本直观；排查要写 SQL 才能看日志 |

**推荐 A**，但 V1 只做左半边（JSONL），SQLite 索引推迟到 P16 真正有多会话时再加。

---

## P-004 V1 的边界（什么叫做"第一版完成"）

| 方案 | 覆盖范围 | 优点 | 缺点 |
|---|---|---|---|
| **A（推荐）到 P16** | Core 闭环 + 权限 + 执行 + 压缩 + Skill + MCP + Memory + Jobs + HTTP API/SSE | 你列的验收清单（Skill/MCP/Streaming/Permission/Recovery/Logging/Test/Config）全部 ✓；API 可被任意前端消费 | 没有图形界面，验收靠 CLI + curl |
| B 到 P10 | Core + 权限 + 执行 + 压缩 | 最快可用 | 缺 Skill/MCP，不满足你自己定的交付标准 |
| C 到 P17 | A + Web UI | 有界面，演示友好 | 前端会挤占内核打磨时间，容易做成"能看不能用" |

**推荐 A。** Web UI（P17）放在 V1 之后第一个做，因为 API 一稳，UI 就是纯消费方。

---

## P-005（次要，可选先定）工具并行策略

DSH 只有 `concurrency_safe === true` 才并行（fail-closed）。
备选：默认并行、按类别白名单、或干脆全串行。

**推荐：照抄 fail-closed。** 全串行会让"读 5 个文件"变成 5 个 RTT；默认并行会让写冲突变成随机 bug。
若你不表态，我按 fail-closed 实现，并在 `ToolDefinition` 上留 `concurrency_safe` 字段。

---

# 已决（D）

## D-001 单包 src 布局，不做 monorepo

`src/universal_agent/` 一个包，内部分层用目录 + `tests/architecture/test_layering.py` 的 AST 扫描强制。
**否决**：拆成 20 个 Python 包（DSH 拆 60 个 npm 包是 TS 生态的产物；Python 多包分发运维成本远高于收益）。
**回滚条件**：World Adapter 需要独立发版时，把 `world/` 拆出成 `universal-agent-world`，因为它已经只依赖对外契约。

## D-002 pydantic v2 作为序列化契约

事件、消息、工具 schema 全部 pydantic 模型。
**理由**：事件必须是 lossless JSON，需要判别联合 + 校验 + JSON Schema 导出，手写这些等于重写 pydantic。
**代价**：Core 类型与 pydantic 耦合。可接受——它们在进程边界本来就要序列化。

## D-003 自建 TypedEventBus，不用第三方 pub/sub

三档派发：`emit`（广播，异常隔离）、`serial`（顺序 await）、`waterfall`（拦截链，可改写入参）。
**否决**：blinker / pypubsub（只有广播语义，表达不了"能改写入参的拦截链"）、anyio streams（是管道不是总线）。

## D-004 turn/step/seq 用 NewType

`TurnNo` / `StepNo` / `Seq` 都是 `NewType(int)`。
**理由**：`turn=step` 这类静默 bug 在 Agent Runtime 里极难排查（日志看起来完全正常）。

## D-005 Python >= 3.12

用 `asyncio.TaskGroup`、`ExceptionGroup`、`StrEnum`、`typing.Self`，以及 **PEP 695 `type` 别名**。
当前环境 3.13.14。
**为什么从 3.11 抬到 3.12**：JSON 值类型是递归别名，pydantic 只在**命名递归类型**上惰性解析；
`MyAlias = ... | list["MyAlias"]` 的隐式写法在建模型时直接 `RecursionError`（已实测）。
**否决**：兼容 3.9/3.11（要么放弃结构化并发，要么为类型别名引入 `typing_extensions` 依赖并写兼容层）。

## D-006 V1 只实现 OpenAI-compatible provider

`/chat/completions` + SSE。DeepSeek / Qwen / Ollama / vLLM / 大多数网关都兼容。
**理由**：一个适配器覆盖 90% 场景；Anthropic 原生协议（`/v1/messages`）在 P18 之后按需加，不改 Core。

## D-007 MCP 用官方 `mcp` Python SDK，但包在自己的 port 后面

`extensions/mcp.py` 定义 `McpClient` 协议，SDK 只是其中一个实现。
**理由**：协议会演进，不能让 SDK 的类型渗进 Core；也便于测试时用 fake client。

## D-008 测试主断言 = 事件序列，不是最终文本

`assert [e.type for e in log.events] == [...]`。
**理由**：文本断言对模型波动敏感，测不到 Runtime；事件序列才是 Runtime 的真实行为。

## D-009 配置：`.env` + `config.toml`，env 覆盖文件

优先级：显式参数 > 环境变量 > `config.toml` > 默认值。
**禁止**任何模块内硬编码 key/model/path。

## D-010 不做插件热插拔

entry-point 静态装配，重启即生效。
**否决**：运行时 unload（Python 无法干净卸载模块，会留下半死状态）。

## D-011 大内容内容寻址存 blob

超过阈值（默认 32KB）的工具结果 / 图片写 `blobs/<sha256>`，事件里只存引用。
**理由**：否则一次 `cat` 大文件就能把上下文和日志同时撑爆。

## D-012 日志字段名不可变

已发布的事件字段只增不改。改就加新字段 + 版本号。
**理由**：历史会话的 trace 必须永远可读。

## D-013 事件 = 信封 + 载荷模型（不是 30 个 class 的联合）

`SessionEvent` 是固定信封，`type` 是闭集；只有 5 类消息事件的 `data["message"]` 走 `Message`
判别联合强校验，其余控制面事件只要求 legal JSON。
**否决**：每个事件一个 class 再整体 `Field(discriminator="type")`——信封字段会重复 30 份，
且会为尚未存在的写入方预先建模（正是"伪生产级代码"的来源）。

## D-014 新增 `tool/start` 事件

`tool/call` 只表示"调用被采纳"，不足以区分"dispatch 前崩溃"与"dispatch 后崩溃"。
两者的恢复动作完全相反（前者可安全重试，后者可能已有副作用）。
**否决**：在 `tool/call` 上加 `dispatched` 布尔——事件是不可变历史，事后翻转字段等于改写事实。

## D-015 取消用 `BaseException` 子类

`Cancelled` 继承 `BaseException`，`cause` 由 `CancelToken` 持有。
**理由**：`except Exception` 遍布清理代码，取消若被吞掉会出现"日志说完成了、实际没做"的半死状态。
**代价**：捕获必须显式写 `except Cancelled`；事件总线的三档派发都不隔离它（刻意的）。

## D-016 部署名与协议名分离

`LlmRegistry.register(adapter, name="opencode-go")`：注册键是**部署名**（用户认识的名字，
写进 session 日志），adapter 自身的 `name` 是**协议名**（`openai_compat`）。
**理由**：同一个协议适配器可以装配成多个网关实例；日志里记协议名会让"当时用的是哪个网关"无从查起。

---

# Phase 4–16 落地时的新决策（2026-12-03）

## D-017 工具参数用 pydantic 模型，不手写 JSON Schema 校验

`ToolDefinition.args_model: type[BaseModel]`，执行器 `model_validate()`；`ToolSchema.parameters`
由 `model_json_schema()` 生成。外部来源（MCP / Connector）可用 `parameters` 覆盖，
但**两条路径只有一条生效**——否则模型看到的 schema 和实际校验规则会不一致。

**否决**：自己写一个 JSON Schema 校验器。它一定写漏（oneOf / $ref / additionalProperties），
而且漏掉的校验会让模型收到"看起来合法"的调用。

## D-018 审批是 session 事件，不是日志

新增 `approval/asked` 与 `approval/decided`。没有它们，"用户拒绝了"与"系统根本没问"
在事后完全一样，而这两者的修复方向相反（前者改提示词，后者改权限配置）。
事件由 `ToolExecutor` 的 `on_ask` / `on_decided` 回调写入，工具实现不接触审批。

## D-019 上下文用预算裁剪，暂不做摘要压缩

裁剪单位是**消息组**（assistant(tool_calls) + 它的 tool 结果），并在 system prompt 末尾注明
省略了多少组。**否决**：先上 LLM 摘要压缩——摘要在长会话里会失真，而当前没有真实长会话
数据来验证失真程度；裁剪至少是**无损可解释**的（模型知道有东西被省略，可以去重读）。
摘要压缩留在 T-25，等有真实会话样本再做。

## D-020 工具并行的开关是"全部安全 + 全部自动放行"

`run_batch` 只有在**每一个**调用都 `concurrency_safe=True` 且权限判定为 ALLOW 时才 `gather`，
否则严格串行。任何需要问人的调用都会让整批退化为串行——因为审批提示本身有顺序语义，
并行弹窗会让用户分不清哪个对应哪次执行。

## D-021 SKILL.md 不引入 YAML 解析器

frontmatter 只支持 `key: value` 与逗号列表。理由：为 6 个键引入 PyYAML 不值；
而"半吊子 YAML"比明确的小格式更危险——用户会以为 `|` 多行块、锚点能用。
多行内容写在 frontmatter 之后的正文，那里本来就是自由文本。解析失败**抛错不跳过**：
静默跳过会让"我的技能为什么没生效"变成一次考古。

## D-022 Job 是进程内 asyncio，不上消息队列

`JobManager` 用 `asyncio.Task` + `CancelToken`。**明确边界**：进程重启任务丢失。
真正的持久化需求是"任务快照 + 恢复语义"，不是消息管道；`submit(factory)` 的签名
已经为"从快照重建 factory"留好位置。现在引入 broker 只会把"跑起来"变成"先装 Redis"。

## D-023 Connector 只做声明式无状态 HTTP

`ConnectorSpec` → `HttpToolSpec`（method / path 占位符 / parameters / danger）。
**不做** OAuth 刷新、请求签名、分页游标：这些需要代码而非声明，硬塞进配置会让配置变成
一门半吊子编程语言。复杂认证走 MCP server，那里可以写任意代码且协议标准化。

## D-024 取消令牌由 Agent 持有，Job 与 API 共享同一语义

`Agent.cancel(cause)` → `CancelToken.cancel()` → turn 以 `aborted` 收尾并落半截消息；
`JobManager.cancel()` 对 body 是**协作式**的（body 返回后再检查 token，已取消则记 CANCELLED）。
**否决**：`asyncio.Task.cancel()` 直接打断——它会跳过 `finally` 里的日志落盘，
留下"日志说完成了、实际没做"的状态（与 D-015 同源）。

## D-025 工具结果的结构化载荷进事件，摘要不解析文本

`ToolOutcome` 一直是 `content`（喂模型）+ `value`（给 UI）双份，但 `value` 只活在内存里，
落盘时丢了。后果是导出只能拿 `content` 首行当摘要，于是"列出目录"被渲染成
`工具成功：.env`（`.env` 只是字母序第一个条目）——**看起来像对的那种错**。

现在 `tool/result` 事件带 `value`（可选字段，旧日志读取时为 `None`）。摘要规则集中在
`product/summary.py`，优先读 `value`，缺失才退化为"工具名 + 首行截断"。

**否决**：在导出层用正则解析 `content`（如 `replaced (\d+) occurrence`）。
文本措辞是写给模型看的，随实现改动；用正则等于把展示层焊死在实现细节上。

## D-026 SSE 帧是"信封 + 类型标签"，不是裸 payload

```json
{"type": "agent/chunk", "data": {...}}
```

7 种运行时事件（chunk / tool-start / tool-finish / turn-start / turn-end / step-start / assistant）
之间**没有共同的判别字段**：`ChunkEmitted` 靠 `chunk`、`ToolStarted` 靠 `tool_call_id`、
`TurnFinished` 靠 `reason`。裸推 payload 的效果是前端必须靠"有哪个字段"猜类型——
后端哪天给 `ToolStarted` 加个字段，前端就会把工具启动当成 turn 结束，而且不会报错。

与 D-013（session 事件用固定信封 + 载荷模型）同一思路：**判别的责任在协议层，不在消费方**。

**否决**：给每个 payload 加一个 `kind` 字段。那等于把类型信息抄两遍，漏抄一处就是静默错位。

## D-027 删除会话是移进 `_trash/`，不是 `rmtree`

误删一次会话 = 丢掉整段对话历史。确认框只能降低概率，不能消除；而"移到回收目录"
的成本是一个 `rename`，可逆性却从 0 变成 1。

`_trash/<session_id>_<ts>/` 是嵌套目录，而 `list_meta` 只遍历一层且要求 `meta.json`，
所以回收站里的会话天然不会被列出来，不需要额外的过滤分支。

正在跑的会话拒绝删除（409）：目录移走后 Agent 仍持有旧路径，后续 flush 会在原地重建文件，
得到一个"删了但又冒出来"的幽灵会话。

## D-028 权限档位：一轮一个，随请求走，记在 `turn/start` 里

档位是**每轮**的属性，不是进程的配置，也不是会话的粘性状态：

- `POST /sessions/{id}/stream` 的 body 带 `permission`，这一轮就用它构造 `Policy`。
  同一进程里两个会话可以一个只读分析、一个全自动重构，互不影响。
- 实际生效的档位写进 `turn/start` 事件。来源不是调用方再传一份，而是
  `executor.policy.mode`——写进日志的必须就是真正被执行的；两个来源迟早不一致，
  而不一致时人只会相信日志。
- 前端三档（只读 / 询问 / 全自动），`deny` 不给按钮：一个人坐在屏幕前不需要
  "什么都不许做"。回到某个会话时，档位取它最后一轮 `turn/start` 的记录；
  旧会话没有该字段，就保留当前选择，不做静默回跳。

**否决**：单独发 `permission/preset` 事件。会话级事件必须回答"从第几个 turn 开始生效"，
还要在重放时向前扫描找最近一条；而 `turn/start` 自带这个字段后，任何一段对话都自解释，
也少一个事件、少一处恢复语义、少一处闭集登记。

**否决**：把"本会话全部允许"继续做成前端的一个 ref。它和档位表达的是同一件事，
两处状态一旦不同步，界面写着"询问"而实际全放行——这种错不会报错，只会让人失去对
权限系统的信任。现在那个按钮直接把档位改成 `allow`，看得见、也改得回去。

**代价**：DSH 那种"只读工作区但允许跑测试"的组合表达不出来（三旋钮合并成一档，
见 ARCHITECTURE 8.1）。容器沙箱落地时再拆成两个轴。

## D-029 `todo_write`：计划是会话状态，不是工具输出

模型写下的计划要能被三件事看见：**下一 step 的自己**、**刷新后的用户**、**事后读日志的人**。
三者只有一种共同的存储是可靠的——事件流。

因此 `todo_write` 的产出走两条通道：

1. `tool/result.value.todos` —— 给模型看回显、给流式 UI 立刻渲染；
2. `todo/update` 事件 —— 全量快照，成为"持久事实"。`GET /sessions/{id}` 顺带返回
   `todos` 投影，前端不必解析事件流。

**为什么全量而不是 diff**：重放时只需取最后一条；前端不需要实现状态机；也不会出现
"先删后加"执行到一半崩溃留下的中间态。代价是每次多写几十字节。

**为什么由 loop 落盘而不是工具内部写**：`tools` 层不允许 import `session`（分层测试会红），
而"什么时候成为事实"本来就该由 loop 决定。实现上是在 `_run_tools` 里对 `todo_write`
做一次特判——只有一个工具时抽通用副作用协议，形状一定是错的。

**为什么定级 READ**：它不碰工作区、不起进程。若定成 WRITE，只读档位下模型就无法列计划，
而"看懂一个陌生仓库"恰恰是最需要计划的场景。

**否决**：把计划塞进 system prompt 每轮注入。三个计划项的注入文本每步都在变，会打掉
provider 的前缀缓存；而且 prompt 里出现"第 2 步进行中"之后，模型会把它当成用户指令去复述。

**否决**：存成工作区里的一个 `TODO.md` 式文件。计划是会话的，不是仓库的；两个会话做不同的事，
不该争抢同一个文件。

**代价**：计划项总数上限 20（`max_length`）。超了报 `TOOL_INVALID_ARGUMENTS`，
模型会被迫合并小步骤——这比让它写出 40 项然后自己都读不完要好。

## D-030 上下文压缩：一条消息取代一段历史，位置在区间起点

`ContextBuilder` 原来只会"丢最早的整组消息"。长会话里这等于慢慢失忆：模型知道有问题发生过，
但不知道结论是什么，于是重新读文件、重新问用户、重新犯同一个错。压缩补上这一环。

**形式**：`compaction` 事件 + `surface.replace{start,end}`。摘要是一条真实的 user 消息
（不是 system——很多网关不认中间位置的 system），同时它遮蔽 `[start,end]`。被遮蔽的事件
仍留在 jsonl 里，可追溯、可重放、可换预算重算，所以压缩是**可逆**的。

**位置语义（最容易写错的一处）**：摘要事件的 seq 总在日志末尾，但它在语义上属于
**被它取代的那段历史的开头**。折叠时必须把它输出在 `start_seq` 的位置，而不是按自身 seq 排。
按自身 seq 排的结果是：模型先读到"最近发生的事"，再读到"更早的摘要"——顺序颠倒，
不报错，只让模型把已经结束的事情当成刚发生的。`D-029` 的 todo 与这里同理：
事实的写入时刻与事实的语义位置不是一回事。

**触发时机**：只在 turn 开头、第一个 step 之前。step 之间压缩会让同一轮里前后两次请求
看到不同的历史，模型会以为自己失忆；turn 之间压缩则一切自洽。

**失败即放弃**。摘要没生成出来却遮蔽了原文，等于把历史删了还假装压过——这是本特性
唯一能造成不可逆损失的方式。所以：摘要调用失败 → 不写事件；摘要被 `max_tokens` 截断
→ 当作失败（半截摘要看起来完整，却在最不该停的地方停住）；摘要长度超过原文的 60%
→ 放弃这次压缩并冷却 3 轮（省不下 token 还改写了一遍细节）。

**摘要长度按原文比例**：`min(1800, max(240, before/4))`。固定 1800 字在短历史上会压出
比原文还长的摘要——那不是压缩，是把 2000 字重写成 1100 字的新版本。

**摘要请求必须带 `session_id`**。本项目的网关要求 `x-opencode-session` 头，缺失直接 400。
而这个失败不会让任何测试变红：上下文继续变长，一切"正常"。`summarize` 因此把
`session_id` 做成必传参数而不是可选参数，并有回归用例钉住。

**否决**：把摘要塞进 system prompt。它每轮都变，会打掉 provider 的前缀缓存；
而且 system 里出现"之前讨论过 X"之后，模型会把它当成用户指令去复述。

**否决**：物理删除被压缩的消息。影子计费、事后审计、换预算重算都需要原文。
`surface.replace` 已经为此设计好了，只是到这一版才有第一个写入方。

## D-031 子代理：能力靠服务注入，不靠深度计数器

`task` 工具开一个子会话（`parent_session` 指向父会话）、跑完一个 turn、只把结论带回主对话。

**为什么值得做**：一个"梳理 src 下所有模块的依赖关系"的子任务会读二十个文件。这些工具结果
留在主对话里就是二十条与主线无关的长文本，一直占着预算，最后逼着压缩把真正重要的东西压掉。
子代理把这些中间产物关进自己的会话，主对话只多一行结论——而"它到底怎么查的"随时点得进去。

**能不能再派子代理：靠服务注入判断，不用 `depth < max_depth`。**
`Runtime.agent(allow_subagents=False)` 时 `services` 里没有 `subagent`，`task` 工具就明确返回
`TOOL_BLOCKED`。计数器漏减一次就是无限递归，而"服务不存在"没有状态可以搞错。
错误也要显式返回而不是"工具不存在"——后者会让模型以为是自己名字写错了，反复重试。

**审批要转发到父会话。** 审批 UI 是按会话轮询的（`GET /sessions/{id}/approvals`）。子代理有
自己的 `session_id`，原样交给 broker 的话，前端在父会话看不到任何弹窗，子代理会一直等到
300s 超时被拒——而用户只看到"任务卡住了"。所以 `_RelayApprover` 把 `session_id` 改写成父会话，
`tool_call_id` 原样保留（它是全局唯一的随机串，broker 靠它定位等待中的 future）。

**父被取消时，子代理要能收尾。** 工具执行器的看门狗在取消时会直接 `task.cancel()` 打断
spawn 协程，子代理来不及写 `turn/end`——留下一条半开的 turn，恢复逻辑无从判断。
`_run_child` 因此在 `CancelledError` 里先 `uncancel()` 吸收这次取消，再带超时地等子协程
自己收敛（子 token 已经通过父子级联收到通知，会正常结束），最后把取消继续往上抛。

**串行，不并行。** 两个子代理同时改同一个工作区，出问题后日志里看起来像"模型自己改错了文件"，
几乎无法归因。`concurrency_safe=False` 是刻意的（P-005 fail-closed）。

**只回结论**：结果文本截断到 3000 字符，完整内容在子会话里。不截断的话，隔离就白做了——
子代理的长输出会原样灌回父对话。

**否决**：把子代理做成"同一会话里的分支"。那需要给日志加分支结构，而 `parent_session`
已经够用：子会话是一条独立的事件流，恢复、导出、删除都不用改。

## D-032 大输出落盘：工具结果超限就写文件，回一个定位符

`truncate_middle` 是诚实的截断，但**内容真的丢了**。模型看到"中间省略 128000 字符"之后，
唯一的补救是换个命令再跑一遍，然后再次被截断。`grep` 全仓、`cat` 日志、未来的截图与 UI 树，
都会撞上这堵墙。

**落盘目录在工作区内**（`.ua/spill/<session>/<call>__<tool>.txt`），不在用户数据目录。
理由只有一个：**模型已经有 `read_file`**，能直接读回来。放到数据目录就得多一个读取工具，
等于让模型多学一条命令，收益为零。代价是它占工作区磁盘——`.ua` 已在 `.gitignore`
与 `grep`/`glob`/文件树的隐藏列表里，不会污染项目搜索。

**落盘失败必须保留原文**。磁盘满、权限、路径过长都是真实故障。此时退回"原始长文本"，
而不是"落盘失败"四个字：模型宁可看到被上下文截断的内容，也不能什么都拿不到。

**`read_file` 豁免落盘**（`ToolDefinition.spillable=False`）。这是实测踩出来的：
模型用 `read_file` 读一个 24k 字符的落盘文件，读到的结果**又被落盘了一次**，
于是它永远拿不到全文，只能反复 `ls` / `glob` 去找"真正的文件"——一轮烧掉七个工具调用。
可分页的工具不需要句柄，它自己就是句柄。

**执行层上限要远大于呈现层阈值**（120k vs 6k）。两个值都设成 6k，落盘的也只有 6k，
等于把"截断"换了个位置。

## D-033 审批记忆：一个 turn 内同名工具只问一次，收紧靠声明

"打开客厅、卧室、厨房的灯"弹三次确认，用户会把弹窗当噪音点掉——那才是真正的安全问题。

所以记忆的粒度是 **turn**，键是工具名：

- 记太宽（跨 turn）→ "昨天允许过开灯，今天开机就能开"，而用户对授权的心智是"那一次"；
- 记太窄（每次）→ 见上。

**收紧是声明式的，不在执行器里写死工具名**：
`ToolDefinition.always_confirm=True`（开门、支付）或 `Rule.remember=False`（策略级）。
执行器只看这两个布尔值，不认识任何具体工具。

拒绝**不进记忆**。记住一次拒绝等于本轮再也用不了这个工具，而界面不会告诉用户为什么。

## D-034 Mock World 验证了什么：World 的接口是约定，不是 Protocol

Phase 0 用一个内存家居世界验证"第二个世界能不能不改 Core 接进来"。结论：

**接进来只改了装配处的一行**（`registry.extend(build_mock_world_tools())`），
`runtime/` 与 `session/` 零改动，事件序列与调用 `read_file` 时逐条一致。测试钉住了这一点。

于是原本设想的 `class World(Protocol)` / `WorldAdapter` / `ExecutionStrategy` **全都不需要**。
真正必要的东西只有三样，而且都是**字段**不是**基类**：

| 需要 | 形式 | 用途 |
|---|---|---|
| 归属分组 | `ToolDefinition.world` | 策略作用域、UI 分组、"有哪些世界可用"的目录 |
| 观察结构化 | `ToolDefinition.output_model` | 模型能引用"客厅的灯"、UI 能渲染、压缩能摘要状态 |
| 授权收紧 | `ToolDefinition.always_confirm` | 不可撤销动作不复用授权 |

不需要的：World 运行时对象、Adapter 基类、World Router、Execution Strategy 类、
Observation 事件类型、独立的 World 注册表。

**"接口"的真实形态是装配约定**：

```text
一个 World = 一个状态持有者（现在是闭包里的 _MockHome，未来是 MQTT client）
           + 一组 ToolDefinition（带 world / output_model / always_confirm）
           + 装配处的一行 registry.extend(...)
```

这个结论只有写出来才会发现——先设计 Protocol 再实现，一定会设计出 `connect()/observe()/execute()`
这种看着整齐、实际每个世界都要绕过去的方法。Mock World 用 300 行代码换掉了这条弯路。

**下一步才知道的事**：真实 home 需要连接生命周期（重连）、状态缓存、订阅唤醒。
这些属于"状态持有者"内部，仍不进 Core。

## D-035 目录按"世界"分组：worlds/ 是名字空间，不是一层运行时

World Phase 0 把 Mock World 放在 `tools/builtin/mock_world.py`。第二个世界进来时，
`builtin/` 会同时回答两个不同的问题：

- "这个工具是不是内置的"（原来的含义）
- "它操作的是什么系统、状态归谁管、默认风险多大"（World 的含义）

两件事混在一起之后，`builtin/` 会变成杂物间：接第三个世界时没人说得清
`home_light.py` 和 `read_file.py` 为什么在同一个目录里。

所以改成按世界分组：

```text
worlds/<name>/     一个世界里的一切（状态持有者、capability、连接、该世界的策略默认值）
tools/             与世界无关的工具运行时（read_file / shell / todo / task）
policy/ kernel/    真正跨 World 的基础设施，不下沉
```

**它只是名字空间，不是一层运行时**：没有 `World` 基类、没有 `WorldAdapter` 协议、
没有 `World Router`、没有 `ExecutionStrategy` 工厂——这些在 D-034 里已经被实测否掉了。
新增一个世界仍然只改装配处一行。

**两条硬边界**（`tests/architecture/test_layering.py` 机器检查）：

1. `worlds` 只能向下依赖 `kernel / llm / policy / execution / tools`，
   不能 import `runtime / session / product`。世界不该知道 Agent 怎么跑、对话怎么记。
2. 各 world 之间禁止互相 import。共享的东西上浮到 `tools` / `policy` / `kernel`，
   不许靠横向 import 抄近路——`home` 的状态机被 `mobile` 引用之后，
   改一个字段就要问"会不会影响手机"。

**`computer/` 与 `mobile/` 现在是空包，这是刻意的。** 把 `files`/`shell` 搬进 `computer/`
需要一个理由（出现第二个执行后端：容器 / SSH），而手机需要一个前提（附件存储 + `scripted`
形态）。没有行为要改的时候搬动代码，只是把风险从"未知的将来"换成"已知的回归"。

**一个顺带纠正**：mock 工具的 `world` 字段从 `"mock"` 改成 `"home"`。名字说明**实现是模拟的**，
归属说明**它操作哪个系统**——策略要按后者分组。将来真实 MQTT 工具叫 `home_*`，
`world` 一个字不用改，策略也不用重写一遍。

## D-036 Entity / Capability / Action / ActionResult：把"想做什么"和"怎么做到"分开

Phase 0 的 Mock Home 用房间当设备身份（`lights["living_room"] = True`）。它有三个直接后果：

- 客厅有两盏灯时**无处安放第二盏**——房间是唯一的键；
- "客厅"既是寻址方式又是显示名，改叫"起居室"要动状态表的 key；
- 加一台车库灯要改 `Room` 这个 `Literal`，而它在工具 schema 里，改类型等于改契约。

所以这一版把四个概念立起来，并且**全部落在现有工具层里**，没有新增抽象：

| 概念 | 落在哪 | 说明 |
|---|---|---|
| **Entity** | `worlds/home/model.py` 的 `Entity` | `entity_id` 是身份，`metadata.room` 是标签。标签可以随便改，不动状态 |
| **Capability** | `ToolDefinition` + `target_type` | 一个 capability 是一个工具（`home_light_set_brightness`），作用于哪类实体由 `target_type` 声明 |
| **Action** | **不是新类型**，是 `(工具名, 参数里的 target, 其余参数)` 的语义视图 | 见下 |
| **ActionResult** | `tools/types.py`，挂在 `ToolOutcome.action` | 五态 + `observed` |

### 为什么 Action 不做成一个新类型

`{action, target, arguments}` 如果做成一个 `home_act(action, target, arguments)` 工具，就得到：

- `arguments` 退化成自由 JSON，**失去 pydantic 校验**——回到"字段名写错要到运行期才发现"；
- `action` 是字符串枚举，和 `arguments` 的匹配关系无法静态表达，模型只能靠描述猜；
- 而这正是项目从第一天就在守的线：`args_model` 存在的理由就是不让模型手拼 JSON。

所以 Action 保持"一次工具调用"的形态。`home_light_set_brightness(target="light.x", level=50)`
在语义上就是那个 Action；给它单独造一个数据结构，只会多一个需要同步的真相。

### ActionResult 为什么放通用层而不是 home 专属

三个问题对**任何有副作用的动作**都成立：做了什么、成没成、现在什么样。
`write_file` 也会"命令成功但内容没写进去"（磁盘满时先返回成功）。所以 `ActionStatus`
放在 `tools/types.py`，只是电脑工具目前不填。

五个状态不是错误分类，是**五种不同的下一步**：

| status | 模型该做什么 |
|---|---|
| `succeeded` | 继续 |
| `failed` | 换参数或换目标，重试同一次调用没用 |
| `unreachable` | 设备离线，等一会儿或换目标 |
| `timeout` | 结果未知，不能假设成功也不能假设失败 |
| `mismatch` | 命令生效了但设备没动，**再发十次也一样** |

`mismatch` 是最危险的一种：只报"失败"会让模型死循环重发，只报"成功"会让用户以为门开了。
`observed` 是它成立的前提——没有动作后的实际状态，"成功"只是后端的自述。

### 验证是怎么做的

`caps.py` 里每个 handler 都过同一个 `act()`：**执行 → 校验期望状态 → 变成 ActionResult**。
校验放在公共路径而不是各个 handler 里，因为"记得加验证"不能靠人；少加一个，
那个动作就会永远报成功。

期望校验让 `MISMATCH` 不依赖任何特殊构造：`mock.MockHomeStore.inject(target, "stuck")`
让 unlock 返回"没变化"的状态，capability 层的 `expect` 立刻发现 `locked` 仍是 `true`。
真实 MQTT 上这就是"命令发出去了、设备没动"。

### action 为什么要落盘

`is_error=true` 只说"没成"，说不出"设备根本没收到命令"。不落盘的话，刷新页面之后
这条信息就没了，只剩 `code=TOOL_FAILED`——而这两件事的修复方式完全不同。

## D-037 MQTT 家居：paho + 一条"必须等到回话"的铁律

`caps.py` 一行没改。变的只是 `build_home_tools(store)` 的 store 参数——
这就是"Action Contract"的意义：**换实现换的是注入物，不是能力定义**。

### 为什么最后没用 aiomqtt

原计划用 aiomqtt（async 原生）。实测在 Windows 上直接不可用：

- aiomqtt 依赖 `loop.add_reader()`，Windows 默认的 `ProactorEventLoop` **不支持**它；
- 全局切到 `SelectorEventLoop` 能让 aiomqtt 工作，但 `create_subprocess_shell` 立刻
  `NotImplementedError`——**shell 工具会整个废掉**。

两个都不能牺牲（一个是要接的世界，一个是现有的电脑世界），所以换成不依赖事件循环的
paho 同步客户端：它自己起一条网络线程，状态用 `threading.Condition` 保护，
动作通过 `asyncio.to_thread` 进入。回调线程与事件循环的交界只有一处——
**往缓存里写一个不可变的 `Entity` 快照**，没有回调去写事件流或调 LLM。

### 一条铁律：publish 成功 ≠ 动作成功

`wait_for_publish()` 返回只证明 broker 收下了消息。所以每个动作必须走完：

    publish → 等设备回报 state → 用最新状态回答

判断"等到了没有"用的是**收到该实体 state 的次数**（`seq`），不是"值变没变"。
因为卡住的设备会回报一份内容不变的状态——那正是 `MISMATCH`，不是 `TIMEOUT`。
两者对模型的意义完全相反：前者"再发也没用"，后者"等会儿再试"。

设备侧必须用 `retain=True` 发布 state。没有它，Agent 重启后订阅是空的，
`home_observe` 会返回一个 0 实体的世界，模型随即拒绝做任何事。真实设备都这么做。

### 两处对 Phase 1 第一步的小修正

1. **`HomeStore` 的动作改成 async，观察保持同步。** 发出命令可能要等回执，
   而"看一眼现在什么样"永远读本地缓存。这不是迁就 MQTT，是这条边界本来该这么划。
2. **场景从 store 移到 caps 层。** `run_scene` 留在 store 里，等于要求每个实现都
   复制一遍"回家该开哪几盏灯"，而副本一定会漂移。现在场景是 caps 层用原语做的编排。

### 一个真跑出来的 bug：期望校验也会漏

`set_brightness` 原本只校验 `brightness == level`。当设备卡住、而亮度值恰好已经是目标值时：
设备回报 `brightness=30, power=off` → 校验通过 → 报 `succeeded`，但灯根本没亮。

这是"部分成功被当成成功"，比明确的失败更危险。修法是期望校验覆盖**所有**被这条命令
隐含改变的字段：`brightness` 值 + `power` 状态。回归用例
`test_brightness_expectation_includes_power` 钉住了它。

## D-038 Profile 实验：Agent 是一个，装配是数据

验证目标：不同领域的 Agent 实例，能不能只靠装配差异产生，而 `runtime/` `session/`
`agent.py` 一行不改。结论是能——`git diff` 对这三个目录是空的。

### 形态

```text
Profile（product/profiles.py，纯数据）
    │  被读
    ▼
product/runtime.py  ├─ tools: glob 筛选 ──► registry.subset()
                    ├─ prompt: StaticSource ──► sources
                    └─ profile 名 ──► 子代理继承
```

`Agent` 收到的仍然是那六个老参数，它不知道 Profile 存在。

**为什么用 glob 而不是工具名单**：名单会在加工具时腐烂（新 home 能力永远进不了
`home_only`）。`home_*` 表达的是"负责哪一族能力"，名单表达的是"恰好有这几个"。

**为什么空集要报错**：`hom_*` 拼错会让 profile 静默变成一个什么都不能做的 Agent，
现象是"模型说它没有工具"——不报错、极难查。宁可启动失败。

### 子代理的裁剪必须从父的注册表出发

`_make_spawner` 原来用 `self.tools`（Runtime 全量）。于是 `home_only` 的 Agent 派出的
子代理会拿到完整工具集，限制形同虚设。现在 spawner 收到的是**当前 Agent 的 registry**，
子代理在它上面做 subset，所以**永远不会比父更大**。

`test_subagent_inherits_parent_restriction` 专门钉这条：父 home_only、子不传
capabilities，子仍然不能 write_file。

### 一个被暴露的结构缺陷

**World 想提供自己的 prompt 片段，却没有合法的层可以放。** `ContextSource` 定义在
`runtime/prompt.py`，而 `worlds` 被禁止 import `runtime`（分层测试会红）。

本实验用 product 层的 `StaticSource` 兜住。等第二个 world 真的需要自己的 prompt 时，
再做选择：把 `ContextSource` 下沉到 `kernel`/`tools`，或者允许 `worlds → runtime.prompt`
（照 `memory`/`extensions` 的先例）。**现在不改**——一个 world 的 prompt 放在装配层
完全够用，改分层是为了第二个 world。

## D-038 Profile 实验：Agent 是一个，装配是数据

验证目标：不同领域的 Agent 实例，能不能只靠装配差异产生，而 `runtime/` `session/`
`agent.py` 一行不改。结论是能——`git diff` 对这三个目录是空的。

### 形态

```text
Profile（product/profiles.py，纯数据）
    │  被读
    ▼
product/runtime.py  ├─ tools: glob 筛选 ──► registry.subset()
                    ├─ prompt: StaticSource ──► sources
                    └─ profile 名 ──► 子代理继承
```

`Agent` 收到的仍然是那六个老参数，它不知道 Profile 存在。

**为什么用 glob 而不是工具名单**：名单会在加工具时腐烂（新 home 能力永远进不了
`home_only`）。`home_*` 表达的是"负责哪一族能力"，名单表达的是"恰好有这几个"。

**为什么空集要报错**：`hom_*` 拼错会让 profile 静默变成一个什么都不能做的 Agent，
现象是"模型说它没有工具"——不报错、极难查。宁可启动失败。

### 子代理的裁剪必须从父的注册表出发

`_make_spawner` 原来用 `self.tools`（Runtime 全量）。于是 `home_only` 的 Agent 派出的
子代理会拿到完整工具集，限制形同虚设。现在 spawner 收到的是**当前 Agent 的 registry**，
子代理在它上面做 subset，所以**永远不会比父更大**。

`test_subagent_inherits_parent_restriction` 专门钉这条：父 home_only、子不传
capabilities，子仍然不能 write_file。

### 一个被暴露的结构缺陷

**World 想提供自己的 prompt 片段，却没有合法的层可以放。** `ContextSource` 定义在
`runtime/prompt.py`，而 `worlds` 被禁止 import `runtime`（分层测试会红）。

本实验用 product 层的 `StaticSource` 兜住。等第二个 world 真的需要自己的 prompt 时，
再做选择：把 `ContextSource` 下沉到 `kernel`/`tools`，或者允许 `worlds → runtime.prompt`
（照 `memory`/`extensions` 的先例）。**现在不改**——一个 world 的 prompt 放在装配层
完全够用，改分层是为了第二个 world。

## D-039 ESP32 灯：契约由设备侧遵守，Agent 侧零改动

目标不是"接一个模拟器"，而是验证一句话：**Agent 不知道对面是内存、Python 进程还是
Wokwi 里的 ESP32**。所以这一版的原则是：设备迁就契约，契约不为设备让路。

### 为什么固件要发完整 Entity

`MqttHomeStore._on_message` 用 `Entity.model_validate(payload)` 直接校验，`entity_id` /
`type` / `name` / `state` 缺一不可。于是固件里出现了 `"name":"客厅灯（ESP32）"` 这种
"设备不该知道人类给它起的名字"的字段。

三条候选路径：

| 方案 | 代价 |
|---|---|
| A 固件发完整 Entity（**采纳**） | 固件硬编码 name/room；Agent 侧零改动 |
| B store 支持增量合并 | 改 `mqtt.py`；name 退化成 object_id 机器名；实体发现要靠 topic 猜类型 |
| C 每设备一份 profile（topic 模板 + 字段映射） | 重；等有 5 类设备再谈 |

选 A 的理由不是"省事"，是**验证目标**：这一阶段要证的是"上层不认识设备"，
不是"固件优雅"。如果先改 store 去迁就固件，就永远不知道上层是不是真的独立。
B 的诱因是"接第三个品牌"，那时改的成本一样低，而且届时有真实样例可依。

### 三条设备侧铁律（都不是风格问题，违反就会被判错）

1. **收到命令后一定发 state，哪怕状态没变**。store 用"收到次数 seq"判断设备回话；
   沉默会被判 `TIMEOUT`，而这种情况本该是 `MISMATCH`（"命令到了但设备没动"）。
   两者对模型的意义相反：前者"等会儿再试"，后者"再发十次也一样"。
2. **`brightness > 0` 必须同时把 `power` 置 on**。capability 的期望校验查两个维度
   （值 + 开关），只改占空比会被判 `mismatch`。这个坑在 MQTT 阶段真踩过。
3. **连上后立刻发一帧 retained 状态**。否则 Agent 先启动时 `home_observe` 返回空世界，
   模型会说"你家里没有设备"，然后拒绝执行任何操作。

### Python 等价设备不是"又一个 mock"

`iot/python/esp32_light.py` 与 `src/main.cpp` 逐字同 topic、同 payload、同设备规则，
区别只有 GPIO/PWM 换成内存里的一对变量。它的价值是**切分故障域**：

- 它在，链路通 → 问题（如果有）在固件或 Wokwi 网络；
- 它不在，链路不通 → 问题在 Agent 侧。

没有它，"Wokwi 跑不通"和"MqttHomeStore 有 bug"是同一个现象。这也是为什么它和
`scripts/virtual_home.py` 分开写：后者是多设备 + 故障注入的量产件，前者是单设备契约参照。

### Wokwi 的网络现实

模拟 ESP32 没有真实网络出口，必须经 Wokwi IoT Gateway 桥接，固件里 broker 写
`host.wokwi.internal`。因此：**不动 mosquitto 的监听地址**（保持 `127.0.0.1`），
也不为模拟器把 1883 暴露到公网。Python 等价设备与 broker 同机，所以用 `127.0.0.1`。

### 固件不引 ArduinoJson

命令只有两种形状（`{"power":"on|off"}`、`{"brightness":N}`），用 `indexOf` 解析两行就够。
引入一个 80KB 的库去解析 20 字节的报文，换不来任何正确性——等命令变复杂（多字段、
嵌套）再换，那时也应该同时重新考虑契约。

### 验证边界（必须说清楚）

| 项 | 结论 |
|---|---|
| 固件静态审查 | 已做：契约、JSON 拼装、`snprintf` 缓冲区 384 字节、重连退避、`setBufferSize(512)` |
| `diagram.json` / `wokwi.toml` / `platformio.ini` 可解析 | 已做 |
| 固件编译 `pio run` | **未做**：本机无 ESP32 工具链 |
| Wokwi 模拟器实跑（LED 亮灭） | **未做**：本机无 Wokwi 扩展与 IoT Gateway |
| Python 等价设备端到端（真实模型） | 已做：observe → turn_on → set_brightness(50) → 状态回读 |

**"Wokwi 已跑通"这句话现在不成立**。等工具链与网关就位、`pio run` 通过、模拟器里
看到 LED 随亮度变化之后，才能改口。固件里 `setBufferSize(512)` 这类细节只有真跑才会
被检验——静态审查不能替代它。

## D-040 Wokwi 路线封存：不买私有网关，也不开公网隧道

事实先摆清楚（Wokwi 官方文档原文）：模拟 ESP32 没有真实网络出口；要连**本机** broker
只能走 Private IoT Gateway，而它 **"is only available for paying users"**。
结论不是"再想想办法"，而是三条路各自被否掉：

| 路径 | 为什么不走 |
|---|---|
| 买私有网关 | 只为验证一个灯，不值；且它把一次性验证绑在订阅上 |
| 公网 MQTT 隧道（ngrok / cloudflared / VPS） | 1883 要暴露到公网，mosquitto 默认无认证，等于把"开你家灯"的接口挂出去；Wokwi 公共网关还会监控流量 |
| 换一个有公网 broker 的模拟器 | 同样的问题，只是换了个供应商 |

所以 Wokwi 相关文件（`diagram.json` / `wokwi.toml` / `platformio.ini` / `main.cpp`）
**保留并修正**，但不宣称跑通：它们是"等付费账号或真机时直接可用"的资产，不是已完成的功能。

### 这一轮实际做了什么

1. **固件编译**（不需要网关）：装 PlatformIO，`pio run` 出 `firmware.bin/.elf`。
   这把"代码能不能过编译器"从风险变成事实——API 版本差异（Arduino core 2.x 的
   `ledcSetup` vs 3.x 的 `ledcAttach`）、缺 include、缓冲区常量，只有编译能证明。
2. **修 `diagram.json` 两处会白费时间的地方**：电阻属性名必须是 `value`（写 `resistance`
   会被忽略，落回默认 1kΩ，LED 能亮但很暗）；补 `esp:TX/RX → $serialMonitor` 两条线，
   否则串口日志看不到，而排障完全依赖 `[esp32-light] mqtt ok` 这一行。
3. **固件两处小修**：`WiFi.begin(ssid, pass, 6)` 指定信道（官方说省约 4 秒）；
   纠正缓冲区注释——实测 state 174 字节，默认 256 够用，512 是留余量而非必需。

### 一条必须写下来的差异：固件发的是 QoS 0

`PubSubClient.publish()` 没有 qos 入参，它只支持 QoS 0；Python 等价设备发 QoS 1。
`MqttHomeStore` 以 QoS 1 订阅，实际投递取 `min(发布, 订阅)`，所以固件链路是 QoS 0。
本机与局域网基本不丢包，不影响验证；要严格 QoS 1 必须换库（`AsyncMqttClient`），
那属于依赖变更，不在"不动契约"的范围内，暂不做。

### 下一步的真机路径（比模拟器更值）

一块 ESP32（约 ¥30）+ 局域网 broker：接线与 `diagram.json` 一致，mosquitto 加
`listener 1883 0.0.0.0` 与密码文件，烧固件时用 `-DMQTT_HOST="<局域网IP>"` 覆盖宏。
逻辑代码一行不改。真机的价值不是"更快"，是**时序真实**：真实 WiFi 重连、真实丢包、
真实掉电重启，比模拟器更容易暴露 `seq`/`timeout` 判定上的问题。

## D-041 传感器接入：让虚拟硬件说话，契约只加一个字段

目标不是"让 Agent 能回答温度数字"，而是验证它能读取**虚拟物理世界**的状态。所以第一条铁律：
读数必须来自模拟器里的 SHT31 部件（I2C 0x44、数据手册换算、CRC-8），不能由固件
`random()` 生成再包装成"传感器数据"。那样只能证明 Agent 会念数字，证明不了感知链路。

### 为什么选 SHT31

esp-emu 的 `examples/parts/sht31` 是官方 Rust 部件，完整实现了单次测量命令、状态寄存器、
软复位与 CRC-8；内部 `temp_c/humidity` 只能通过 `warmer/cooler/wetter/drier` 或
`set:temperature=` 改变。DHT22 次之（时序敏感），TMP123 / NTC 没有湿度。

### 契约最小扩展

`EntityState` 只加一个可选字段 `humidity`，`caps._format_state` 加一行输出。
没有新事件、新工具、新 Capability、新 ActionResult 字段：`home_observe` 本来就是读状态的入口，
传感器不该因为"是设备"就多一个专用工具。温湿度同属一次 I2C 测量，拆成两个 Entity
会让同一次采样的时间对应关系丢失，所以放在一个 Entity 里。

### 不可用时必须说实话

I2C 读失败或 CRC 不符 → 发布 `available=false`，**不沿用旧值、不填随机数**。
负向测试用"不加载 sht31.wasm"的页面变体（直接 `worker.terminate()` 不会让 cosim pump
停止应答，那条路径测不到真实失败）。

### 测试的含义

A–H 全部实跑： warmer/wetter 改的是**部件状态**，MQTT 帧随之从 22.5/45 变成 23.5/50；
Agent 的回答来自 `home_observe` 的 `observed`。若哪天把部件换成真机，
测试断言不需要改——这正是"Agent 不知道设备是什么"的验证方式。

## D-042 Virtual Home 控制台：页面与 Agent 读同一份缓存

目标不是"再做一套智能家居 UI"，而是给已有的 Universal Agent 装一个**可视化管理界面**。
所以第一原则：**不重新实现 Home World**。页面读的是 `Runtime.home_store` 那个
`MqttHomeStore` 实例的缓存 —— 与 Agent 的 `home_*` 工具同一个对象。

### 为什么后端只加观测元数据

页面要显示"数据更新时间"和"broker 是否连着"，而 store 原本只有 `seq`（回报次数）。
于是加了 `_Slot.at`（最后回报墙钟时间）、`MqttHomeStore.is_connected`、
`updated_at()` —— 三个都**只读、只服务观测**，不参与任何动作语义（动作判定仍只看 `seq`）。
这是本项目里少见的"允许动世界层"，所以单独立项并请用户确认（D1/D2）。

### 控制请求为什么直接调 store

`store.turn_on / turn_off / set_brightness` 已经实现了
"publish → 等设备回报 → 返回真实状态"，失败时抛带分类的 `HomeError`。
网页控制再包一层 capability 只会重复这套语义。HTTP 层只做两件事：把 `HomeError.status`
翻译成状态码（TIMEOUT→504、UNREACHABLE→502、FAILED→409），以及按实体类型做白名单。
**页面显示的永远是设备回报，不是命令回显。**

### 实时用 SSE + revision，不新增订阅机制

`HomeSnapshot.revision` 每次状态变更 +1，天然就是"有新数据"的信号。
后端 SSE 每 500ms 读一次内存缓存，revision 变了才推全量快照：
不碰 store、不加回调钩子，多个标签页各开一条连接即可。
前端断线自动退化为 2s 轮询，并把"轮询"状态显示出来，不假装实时。

### 不做的事

- 不做历史数据存储：后端没有历史，页面就只画"本次打开以来"的采样并写明来源；
- 不做网页鉴权：安全模型仍是"仅本机"（uvicorn 只绑 127.0.0.1），不假装有鉴权；
- 不把网页控制塞进 Agent 的 `PermissionMode` 审批流——那是给 LLM 的，
  页面控制定位为"人按墙上的开关"这一人工操作；
- 不给固件加 LWT：那会改变 ESP32 固件与 Topic 语义，超出本次范围，
  因此"设备进程被杀"这种情况页面只能显示最后一次已知状态（已在报告中标为限制）。

## D-043 Mobile World M0：共享 ActionResult，不共享 Store 形状

手机世界第一件要想清楚的事不是"怎么调 adb"，而是**它到底该不该长成 Home 的样子**。
结论是不该，理由只有一个：**观察的物理前提不同**。

Home 的 `observe()` 是同步的，因为 MQTT 推送一直在维护缓存，读缓存不会失败；
手机的屏幕没有推送，每次观察都必须现场抓（`uiautomator dump` 要几秒），
所以 `MobileStore.observe()` 是 **async**，而且**会失败**。把两者塞进同一个 Protocol，
要么让 Home 的同步观察变成假的 async，要么让 Mobile 的现场抓取伪装成"读缓存"——
后者更糟，模型会以为看到的是实时状态。

真正该统一的是失败语义：`ActionStatus` 五态、`ActionResult`、`ToolOutcome` 照用，
所以"设备离线"在两个世界里对模型说的话完全一样。**结构一致，类型不强求同一。**
同理不把 `HomeError` 提成共享 `WorldError`：两个包之间不该为了一个异常类造依赖边。

### 防"任意命令"靠没有那个形状，不靠过滤

`adb shell <任意字符串>` 这种接口，黑名单永远漏（`;`/`&&`/`$(...)`/`--` 注入）。
所以适配器对外只有三个方法，每个方法内部写死 argv 数组，`create_subprocess_exec(*argv)`
从不经过 shell。模型能影响的只有配置里的 serial，而 serial 不经模型。
测试里专门用 `"R5CT30; rm -rf /"` 当 serial，断言它原样作为**一个** argv 元素传下去。

### 三个"不作为"的决定

1. **不自动选设备**：`adb` 给 `more than one device` 时"聪明地挑一台"正是操作打错手机的原因。
   serial 必填，缺失就**启动失败**（`ConfigError`），而不是装一组永远报错的工具。
2. **截图不喂模型**：一张 1080p 截图编码后上万 token，而 M0 只要证明"能抓到"。
   工具返回 `ScreenshotRef`（路径/尺寸/sha256），并在文案里**明说"图没给你"**——
   不写这句，模型会描述一个它没看过的界面。
   （**M0 的决定，已由 D-045 改写**：压成长边 1600 的 JPEG 后约 110KB，`UA_LLM_IMAGES=1`
   时每次观察都带图；"图没给你必须明说"这条纪律保留，并且推广到了"图读不到"。）
3. **退出码不等于状态**：`adb` 会撒谎（`screencap` 返回 0 但输出错误文本、`getprop` 空输出）。
   所以成功判据是内容：设备列表里必须是 `device`、型号非空、字节必须以 PNG magic 开头。

### 启动不探设备

与 MQTT 相反：`mobile_world=adb` 但手机没插时，**Runtime 照常启动**，首次调用返回 `UNREACHABLE`。
理由是世界定位不同——MQTT 是配了就要用的主链路，手机是可选配件；
配件没插不该让整个 Agent 起不来。

### 绕过的两个前置条件

`worlds/mobile/__init__.py` 原本写着"必须先有附件存储(T-35)与 scripted 动作"。M0 两条都绕过：
截图只落盘给引用（`attachments.py` 一百多行够用），M0 没有写操作所以 scripted 无从谈起。
提前设计一个 DSL 只会得到没人用的抽象——等 M1 真卡在"填长表单"再回来做。

### 真机验证补的一条（D-043 续）

`_probe()` 对 `authorizing` / `offline` / `connecting` / `recovery` 做 3 次有界重试，
`unauthorized` 不重试。理由不是"多加一层保险"，是真机上撞到的：

adb server 重启后（本机每条命令后都会重启）第一次 `devices` 会短暂返回 `authorizing`，
一秒后同一个 serial 就是 `device`。此时立刻报"用户没授权"是**错误提示**，
会把排查引向"手机没点允许"，而用户可能一秒前刚点过。

`unauthorized` 不重试：它不会自己变好，必须人去点弹窗，重试只是白等两秒。

## D-044 写操作怎么算成功：`ActionStatus` 不够用，再加一维证据

M1 的核心不是"能点"，是**"点了之后凭什么说成了"**。五态里 `SUCCEEDED` 的原文是
"做到并且确认了"，可 `tap` 有一半情况拿不到这种确认——所以不能只用五态。

### 为什么加 `verification` 而不是加第六态

`ActionStatus` 是**给 Agent Loop 判断下一步用的闭集**（重试/换目标/停下），
新增一态要改所有下游（UI、恢复逻辑、重试策略）。而"我凭什么这么判"是**呈现层信息**，
它不改变下一步的形态，只改变解释。所以放进 `ActionSnapshot.verification`，
状态仍是五态之一。

### 三种"不成功"必须分开

| 场景 | status | verification | 模型该做什么 |
|---|---|---|---|
| 命中可点控件、界面没变 | MISMATCH | `no_effect` | 不要重发，先看屏幕 |
| 按了 home，落到别的 App | MISMATCH | `unexpected_screen` | 换方法（比如 press back） |
| 命令执行了，看不出来 | MISMATCH | `insufficient` | 再观察一次或问人 |

三者对模型的意义完全不同，折叠成一句"失败了"会让它盲目重试。文案上强制区分：
`insufficient` 的 detail **不许出现"失败"二字**，只说"命令已执行，但无法确认效果"。

### tap 不能只看"界面变了没有"

点空白处的 no-op 是**可验证的预期状态**，不是失败；而命中控件却没反应是**明确的异常**。
两者都"界面没变"，区别只在"这一点上本来有没有可点的东西"——所以动作前要用
`hit_test` 记下命中哪个控件（取面积最小的，即最内层），否则永远分不开这两件事。

### home 为什么能判得这么肯定

`cmd package resolve-activity … CATEGORY_HOME` 问系统要桌面组件，**不硬编码包名**
（换台小米就失效）。真实设备上验证过 EMUI 10 返回 `com.huawei.android.launcher/.unihome.UniHomeLauncher`。
拿不到时降级到 `insufficient`，而不是猜。

### 写操作只做"送达"

`store.tap()` / `press_key()` 不返回状态、不做判断，验证全部在 capability 层。
理由与 Home 一致：store 不知道"成功"是什么意思；它若参与判定，就有机会把
"命令发出去了"伪装成"操作成功了"。

## D-045 主模型直接看截图：画面与控件树并行，坐标仍只来自控件树

D-043 的"截图不喂模型"是 M0 的决定，那时只要证明"能抓到"。真机会话把它的问题量出来了：
**没有图的模型会编**。

### 为什么不交给模型自己决定

把开关给模型（`mobile_observe(attach_image=true)`）之后，真机上一个会话 31 次工具调用，
`attach_image` 用了 0 次。同一个主模型（qwen3.5:9b）只看控件树，被问"状态栏几点、电量多少、
哪个应用带角标、某应用出现几次、第一行第三个是什么"，5 题 × 3 轮 **0/15**，
而且每次都笃定地编一个时间和电量（"12:45"、"87"）。

所以改成由配置决定：`UA_LLM_IMAGES=1` 时每次观察都带图，动作判定没能确认时再附一张
"动作后的屏幕"。`attach_image` 参数保留三态（不传跟随配置 / `false` 只要树 / `true` 强制）。

### 长边为什么是 1600

同一张小米平板 5 的桌面截图，走真实的适配器和消息形状：

| 长边 | 体积 | 答对（5 题 × 3 轮） | 总耗时 |
|---|---|---|---|
| 不带图 | — | 0/15（每次都编） | 0.7s |
| 1280 | 75KB | 12/15（状态栏里的电量数字三次全错） | 1.4s |
| 1600 | 110KB | 15/15 | 1.1s |
| 1920 / 2560 | 144KB / 217KB | 15/15 | 1.4s / 2.6s |

1280 丢的是屏幕上最小的那档字（状态栏）；再大没有多答对一题，只多花 token。
取"全对的最小尺寸"，写成 `attachments.MODEL_IMAGE_MAX_SIDE`。

### 图是第二条观察通道，不是坐标来源

树说得出"哪个节点可点、编号是多少、文字是什么"，图说得出"这一屏到底长什么样"。
定位和点击仍然一律走节点编号或文字：截图是等比缩小过的，把图上的像素当屏幕坐标点下去
会全落在错误的位置。这句话写进了工具描述和每张附图前的说明（原则 P3 的补充）。

判定没能确认时才附"动作后的屏幕"：那时文字只能说"没有可验证的结果"，模型要亲眼看到
这一屏才知道是点歪了、到了边界，还是弹了个控件树读不出的东西。判定成功时不附——
文字已经说清了发生了什么，再带图只是多花时间和 token。熄屏、锁屏时两种都不附。

### 三处配套，缺一处就会静默坏掉

1. **图片有预算**。`estimate_chars` 原先给图片记 0 字符，等于告诉预算"图片不要钱"。
   现在每个 `ImageBlock` 记 8000 字符，`ContextBuilder` 只保留最近 2 张，更早的换成一句占位。
   替换只发生在**副本**上：日志里的消息是"模型当时收到了什么"，改它等于篡改历史。
2. **消息形状**。连续几条带图的工具结果，原先是 `tool`、`user(图)`、`tool`、`user(图)` 交替；
   严格的网关要求同一次 `assistant(tool_calls)` 的结果连在一起。现在是全部 `tool` 在前、
   一条 `user` 装下所有图，说明里写明每张图来自哪个工具。
3. **读不到要说出来**。附图文件读不到时，在那条结果自己的文字里写"附图读取失败，你没有看到画面"。
   悄悄丢掉的话，文字里还写着"已附图"，模型会以为自己看过。

### 默认关

`UA_LLM_IMAGES` 默认关：每次观察多一次截屏、多约 110KB 上下文，还要求装了可选依赖
Pillow（`pip install -e ".[image]"`）。没装时附图明确失败并说明原因，不会退回发原图。

## D-046 滚轮拨值：做成代码内的闭环，不做"按格数"的相对模式

时间盘、日期盘这类 `NumberPicker` 的操作难点不在"能不能滑"，在**刻度不可预知**：
一格多少像素、一次甩几格，随 App、密度、字号而变（同一台平板上实测：同一个 390px
的手势，慢拖 1 格、120ms 快甩 30 格）。写死的标定换一个 App 就全错。

### 两种候选设计，只活下来一种

- **按值拨**（`mobile_set_wheel(value=...)`）：模型只说"哪个滚轮、拨成什么"，代码闭环
  读当前值 → 探一步 → 学会这一轮的刻度 → 修正方向 → 直到值等于目标。终判只认
  "滚轮显示的值 == 目标"，与刻度无关，换 App 不用改任何数字。**采用了**。
- **按格数拨**（`items=-24`）：看起来简单，但"走了几格"在通用滚轮上**验证不了**——
  控件树里只能读到当前值，读不到格数；对数值滚轮它等价于模型自己算目标值。
  不通用，淘汰。

### 闭环里两条来自真机教训的规则

1. **触点必须在滚轮内部**。第一次真机标定 4 次全空：拖动以滚轮中心向两边展开 700px，
   起点落到滚轮底边之外，Android 把整个手势投给了滚轮下面的列表。现在触点固定在
   滚轮内部边缘，单次距离封顶为滚轮高度，远距离由闭环多滑几次完成。
2. **方向对不对，看"到目标的数值距离"，不看差值的正负**。环绕滚轮上差值会骗人
   （03时→12时 数值上是"+9"，实际是倒退 3 格——12 离 9 只有 3 步）。距离的绝对值
   在环绕时依旧可信；连续两滑纹丝不动则换一边再试，10 次封顶。

### 失败也要给得出下一步

到不了目标时如实报"停在几、这个轮子出现过哪些值、拨了几次"，并附"动作后的屏幕"。
最常见的原因是目标写法不对（分钟轮传「12时」），_seen values_ 那一行就是给模型改写法用的。

---

## D-047 命令超时：转后台，不给模型"要不要杀"的开关

`shell` 的旧语义是"超时 = 杀进程组 + `TOOL_TIMEOUT`"。它对快命令没问题，对注定跑不完的
命令（扫磁盘、装依赖、跑全量测试）只有一个后果：模型重跑一遍，然后同样超时。
**杀掉重跑永远不会更快。**

### 三条候选路径

- **给 `handle_timeout=kill|promote` 参数**（初版设计）：看着灵活，实际上是把一个模型没有
  判断依据的选择推给它。选 `kill` 的收益是"立刻拿到确定的失败"，代价是丢掉已经跑掉的时间；
  这个权衡该由代码定，不该由模型每次猜。淘汰。
- **套用 `runtime/jobs.py` 的 `JobManager`**：它收 `Callable[[CancelToken], Awaitable[str]]`，
  只回一个最终字符串——没有增量输出、没有退出码、没有句柄。套在 shell 上等于"后台跑完了
  才知道中间发生了什么"，正是要消灭的体验。`jobs.py` 保持原语义（子任务，不是进程）。淘汰。
- **执行层拆出 `start() -> ExecHandle`**：启动与等待分离，输出可增量读、可分段读、可随时杀掉。
  dsh 的 `ShellExecution`（先 `execute` 拿 handle，再 `result()`）是同一个形状。**采用了**。

### 定下来的形状

`shell` 只有一个行为：等到 `timeout_s`，没结束就转后台并返回 `job_id`。想立刻转后台就
`timeout_s=0`（一个参数一个含义）。不想要了就 `shell_kill`——**终止是显式动作，不是超时的副作用**。

四个写代码时才发现的细节，都进了注释：

1. **`status=running` 不是错误。** `is_error=False`。把"还在跑"报成失败，模型会去改一条
   完全正常的命令——`ActionStatus` 的五分法（D-044）本来就是为了阻止这种误判。
2. **两条流各有游标。** stdout/stderr 产出速率不同步，`read(offset)` 一个参数会让读完 stderr
   之后 stdout 的进度被覆盖，模型每次都在重读。
3. **`timed_out=True` 时退出码强制 -1。** `taskkill` 会给自己的退出码（Windows 上是 1），
   透传出去模型会以为"命令自己失败了"。
4. **空输出 ≠ 卡住。** 非 TTY 下 stdout 是块缓冲（约 8KB），`print` 不 flush 就看不见。
   工具在"还在跑且一个字都没有"时明确提示 `-u` / `stdbuf -oL`。

### 否决的替代方案与它的代价

- **持久 shell（C1）先不做**：一次性 `bash -c` 不保留环境，模型会开始写 `cd /x && cmd1 && cmd2`。
  这确实更啰嗦，但它是**可用的**；而"跑不久"是完全不可用。先修不可用的那条。
- **真实沙箱（C2）仍然排在最后**：`Workspace` 只是路径字符串检查，明确不是安全边界。
  它不影响"能不能用"，只影响"敢不敢放开权限档位"，所以等命令通道好用之后再动。

### 遗留的已知不完美

- 后台槽位满（`UA_SHELL_MAX_JOBS`，默认 8）时新命令会被**杀掉**并报 `TOOL_BLOCKED`。
  让最老的一条被静默挤出会更"顺滑"，但那样模型手里的 `job_id` 就变成悬空引用，
  而它下一次调用的报错会指向一个看似有效的 id——比直接失败更难查。
- `ExecRegistry` 不持久化：进程退出就全丢。跨重启续跑需要的是任务快照，不是一张字典。

## D-048 桌面窗口：先不内嵌，用 Edge 的 `--app` 开

M1 的验收是"双击能开、能对话、能跑 shell"。要开一个窗口有三条路，实测之后选了最不像
"技术方案"的那条。

### 三条候选路径

- **pywebview 内嵌**（原方案 A）：Python 里 `create_window()`，同一个进程里跑 WinForms +
  WebView2。理论上最省事：无第二套工具链、无 sidecar 生命周期。
- **自己用 pythonnet 写 WinForms 宿主**：约 70 行，能完全控制初始化顺序。
- **Edge/Chrome 的 `--app=URL`**：把页面开成一个没有地址栏的浏览器窗口，进程由我们持有。

### 实测（Windows 10 19045 / WebView2 156.0.4314.50 / Python 3.13）

| 实验 | 结果 |
|---|---|
| pywebview 6.2.1 | 窗口出得来、内容白屏；`EnsureCoreWebView2Async` 不抛异常也不完成 |
| pywebview 5.4 | 进程直接退出，无输出 |
| 同机直接调 `CoreWebView2Environment.CreateAsync`（.NET STA 线程） | **成功**，`BrowserVersionString` = 156.0.4314.50 |
| Edge `--app` | **成功**，前端完整渲染 |

**关键那一行**：WebView2 在这个进程里是好用的，坏的是 pywebview 的控件初始化路径。
它是个黑盒，失败时连异常都不给——为一个黑盒写 monkeypatch，等于给自己埋一个
"下次升级就断"的依赖。

### 定案

`--shell edge` 为默认，`--shell webview` 保留（代码已写完，换台机器/等它修好可直接用）。
两个必须的细节：

1. **独立的 `--user-data-dir`**。不指定的话 `--app` 会把窗口交给已在运行的 Edge，
   我们启动的进程立刻退出——窗口还开着，服务已经被 `stop_server` 收了。
2. **`--window-size` 显式给**。不给就是浏览器默认尺寸，看着像网页而不像应用。

### 代价（诚实记账）

- 任务栏图标是 Edge，不是自己的。品牌感属 M4（Tauri/IPC），现在为它付 100MB 或一套
  Rust 工具链都不划算。
- 进程数从 1 变 2。但**没有新增生命周期状态机**：浏览器进程句柄在我们手里，
  `proc.wait()` 返回即"用户关窗"，比"探测端口 + 猜崩溃"简单得多。
- 依赖变成"系统里有 Edge"。Win10/11 出厂就有；真要脱离它，M4 换 Tauri 时业务代码不动
  （`desktop.py` 的 `bootstrap_env` / `bind_local` / `wait_until_ready` / `stop_server`
  都不属于外壳）。

### 顺带否掉的两件事

- **不写"先探测端口再让 uvicorn bind"**：中间有 TOCTOU。改成 `bind(0)` + `listen`，
  把 socket 直接交给 `server.run(sockets=[sock])`，窗口拿到 URL 时端口已经在监听。
- **不静默退出**：首次启动必然因为缺 key 起不来（`Runtime.create()` 按设计直接
  `ConfigError`），此时必须开一个错误页说清"该往哪个文件写什么"。打包后没有控制台，
  静默退出的表现就是"双击图标，什么也没发生"——那是所有反馈里最差的一种。

---

## D-049 输入框的"虚影"：把「先清空再输入」收进一个工具，不交给模型判断

真机上最典型的一幕：搜索框里留着上次搜的词或「搜索…」的提示语，模型读到这行 `text`，
认定是"要清理的旧内容"，于是 `clear_text` → 判 `field_unchanged` → 提示"请先点一下
输入框再试" → 再清一次，在搜索页上转圈。

### 根因不在识别，在分工

那行字有两种来源，**从 uiautomator 的 `text` 属性上分不出来**：

1. 提示语（hint）/ 上一页残留的浮层——命令生效了，但框里本来就没内容，字数不变；
2. 真的残留内容，但焦点不在框上或该框是 WebView 自绘、不收 IME 的编辑。

两种情况共同的后果是：世界只回了"没变，再试"，却从没回"这不重要，直接填"。
而 `input_text` 是光标处**追加**，不先清空确实会得到「旧词+新词」的错误拼接——
所以模型"先清空"这个动作本身是对的，问题是我们把这一步的责任推给了它。

### 定案

- 新增 `mobile_set_text(text, field?, node?)`：**替换**语义。内部依次 点框 → 清空 → 填字，
  模型只说"框里要是什么"。
- 判定换问题：不再问"字数有没有变少"，而问"**框里现在是不是正好这段**"。
  全等 → 成功；`endswith` 且更长 → 明确报"原有内容没清掉"，并叮嘱**别再清**；
  没变化 → 焦点不在框上，先 tap。
- `input_text` 保持**追加**语义不动（避免静默吃掉用户已有内容），两者在描述里互相指路。
- 读侧配合：`EditText` 节点标「输入框（改内容用 mobile_set_text）」；`observe` 头
  只在真的有输入框时加一行"这里可能是提示语/虚影，别反复清空"——不占每次观察的 token。

### 代价

- 工具数 18 → 19，工具清单与提示预算的断言要跟着改（已改 `test_mobile_caps` /
  `test_mobile_wiring` / `test_mobile_attribution`）。
- `set_text` 比 `input_text` 多一次广播 + 一次 dump，单次慢 1~2 秒；省下的是模型
  2~4 轮"清空—观察—再清空"的往返。

---

## D-050 上下文预算做成了档位，但档位不能凭空设

需求原话是"能不能像别的产品一样设 300k、600k"。这句话本身没错，缺的是它隐含的前提：
**窗口是模型的属性，不是我们的配置项**。照字面实现（把 `max_prompt_chars` 调大）
只会把"压缩太勤"换成"请求 400"，后者更糟——用户看到的是任务当场失败。

### 三件事必须一起做

1. **档位语法**：`UA_MAX_PROMPT_CHARS=300k / 0.6m / 300000`。写错单位要报错，
   不能静默回落：`300000` 和 `600000` 在 `.env` 里看不出差多少，而它们决定每轮费用。
2. **窗口夹取**：`UA_LLM_CONTEXT_WINDOW` 声明模型真实窗口，预算取 `min(档位, 窗口)`。
   口径刻意取"1 字符 = 1 token"这个最坏假设——中文接近 1:1，代码约 1:3.5，
   所以对代码项目偏保守，但绝不会在中文长文上把请求送过窗口。
3. **超限自愈**：`400 + body 命中 context length 类关键词` → `CONTEXT_OVERFLOW`，
   `_drive` 强制压缩一次再重发。`retryable=False` 是准确的（原样重发一定还超），
   降级逻辑不看重试标志，看错误码。

### 为什么不再单独用 `LLM_HTTP_ERROR`

各家网关把超限塞进 400，与真正的参数错误同码，**只能靠 body 区分**。合成一个码的
后果是二选一：要么把超限当参数错误，一次长会话直接废掉；要么把参数错误当超限，
每次写错都白压一次历史、越压越笨。分开之后两者的下一步互不干扰。

### 为什么 `force` 要把保留量收到一半

按原比例留 35%，在上游已经说装不下的前提下很可能还是装不下，结果是"压一次、
重发还是 400"，白花一次摘要调用。强制路径取 `min(keep, total/2)`，保证至少一半可折叠。
同时 `_drive` 里 `overflow_retried` 保证一个 turn 只降级一次——否则"压完还超"
会变成无限循环，用户端表现为卡死，而账单一直在涨。

### 代价

- 新增错误码 `CONTEXT_OVERFLOW`（`ErrorCode` 是闭集，这条记录就是它的登记）。
- `Compactor.plan()` 多了 keyword-only 的 `force`，`_maybe_compact` 返回值从 `None` 变 `bool`。
- 预算是字符口径，与网关的 token 口径永远存在估算误差；夹取只是把误差压到"偏保守"一侧。

---

## D-051 技能能被模型自己下载安装，代价是加载失败不再致命

需求：用户想让对话里的模型自己去网上找并装一个 skill。

### 三个"顺序"决定

**1. 必须先解析、再落盘。**
`write_file` 写 `.ua/skills/x/SKILL.md` 看起来更省事，但它会先把脏文件落到磁盘。
而 D 里原来的加载器是"坏技能直接抛错"——那份脏文件会让**下一次启动**失败。
所以安装工具的顺序是：下载 → `parse_skill_markdown` 成功 → 才写入。
校验失败时磁盘上一个字节都不留。

**2. 加载失败不再致命，但必须可见。**
`SkillRegistry.load_dir` 从"抛 SkillError"改成"跳过 + 记进 `errors`"，
并新增 `GET /skills/errors`。理由：
- 致命加载的后果是"双击图标什么都没发生"，原因藏在一行 YAML 缩进里；
- 但静默跳过同样不行，所以错误必须能从 API/UI 读到，不是只写日志。

这是对"错误码闭集""不静默失败"两条原则的重新权衡：**失败要吵，但不能死**。

**3. 装完必须热加载。**
`SkillRegistry.add()` 直接用同名覆盖内存里的注册表，`SkillSource` 与安装工具持有
同一个对象，所以当轮即可用。只写文件不更新注册表，用户会得到"装好了但列表里没有"。

### 为什么工具在 `extensions/` 而不是 `tools/builtin/`

`test_layering.py` 的规则是 `tools` 不允许 import `extensions`。安装工具需要
`SkillRegistry`，只能放在 `extensions/skill_install.py`，由 `product/runtime.py`
在装配时 `tools.extend(build_skill_tools(skills))`。这不是绕路，是依赖方向本身。

代价：技能工具不在 `build_default_tools` 里，CLI 与测试若只想用内置工具就没有它。

### 安全边界（技能正文会进 system prompt）

- **只允许 https**，环回地址（localhost/127.0.0.1）例外。明文传输等于把"谁能改写
  模型以后的长期行为"交给了路径上的任何人。
- 上限 256 KB。技能是指令不是数据集。
- `danger=WRITE` → 进审批。装技能是持久的、影响所有后续会话的副作用。

### `filter_tools` 挂在哪

挂在 `ContextSource`（新增方法，默认原样返回），不是给 Agent 开一个"技能专用钩子"。
这样 Agent 完全不知道技能的存在，只做一件事：

```python
for source in self._sources:
    allowed = source.filter_tools(allowed)
```

两条硬约定：**只允许收窄**（不可能凭空加出工具名），以及**算不出结果就原样返回**。
后者是因为两种错的代价不对称——少给工具，模型会以为"我没有读写能力"然后编造结果；
多给工具，只是多几百 token。工具名拼错时按"不收窄"处理。

---

## D-052 工作区切换做成白名单制，而不是让 UI 填任意路径

需求：用户看到侧栏文件平铺、没有工作区选择器，希望像别的产品那样能切文件夹。

### 为什么是白名单

`Workspace` 同时是**文件工具的越界边界**（`resolve()` 拒绝 `is_relative_to(root)` 之外的路径）。
如果允许前端 POST 任意路径并直接改 root，等于把沙箱钥匙交给 UI——一个被诱导的请求
就能让 `read_file` 读到工作区外的文件。所以候选目录只能来自 `UA_WORKSPACES`，
当前工作区隐含在名单里；`switch_workspace()` 再校验一次，API 返回 400 而不是静默失败。

### 为什么不重建 Workspace

`LocalExecution` 和全部文件工具持有的是**同一个 Workspace 实例**。切根必须原地改
`Workspace.root`，重建实例会导致工具继续指向旧目录——API 显示切换成功，文件却还写在老地方，
是最难查的一类 bug。spill 与附件的落盘目录**不跟着搬**：那是内部存储，搬动会让历史 spill
引用失效；只同步它们的显示基准（`_workspace`），避免工具结果里的路径显示错乱。

### 一个实测抓出来的坑

白名单最初写成从 `settings.workspace + settings.workspaces` 现算。但切换会改 `settings.workspace`，
于是切走之后原工作区就永远回不去了。改为构造时冻结 `_workspace_allowlist`，并补了
"切走再切回"的测试。教训：**可变配置参与校验时，先问它会不会被自己的操作改掉**。

## D-053 音乐做成一个 world，而不是三个内置工具；点播这一版只送到页面

需求：用户想要「帮我找和现在听的这首歌相似的歌曲去酷狗」。这不是一个工具能回答的，
它拆成三段：读当前曲目、搜相似的歌、在酷狗里播指定那一首。

### 为什么是一个 world

三段里有两段半是"音乐这件事"的固有复杂度：跑马灯标题解析、曲库指纹、播放器窗口归属。
放进 `tools/builtin/` 的后果与 `worlds/__init__.py` 里写的那三条是同一条：
`builtin/` 回答"是不是内置的"，world 回答"操作什么系统、状态归谁管、默认风险多大"。
接第二个音乐服务（网易云、Spotify）时，前者会变成杂物间，后者只换一个 provider。

它也不进 agent 内部：`runtime/agent.py` 不认识 `Track`、不认识酷狗、更不认识"标题是环"。
agent 只看到一个叫 `music` 的工具组——这是"agent 是一个圆，处理接在外面"的落点。

### 踩到的两个真坑（都由实测抓出来，不是推演出来的）

1. **标题不是"截断"，是"逐字旋转的环"**。第一版按 `find(anchor)` 左右拼接，
   在 3 个手工样本上全部正确，在真实机器上却把当前歌曲读成了「桌面歌词」。
   连采 6 秒才看清：每秒移一位，锚点有约 1/4 的时间被切在边界上。
   改为**双写后找锚点、按环形取一整圈**，9 个真实相位全部收敛到同一句。
   教训：手工样本容易只覆盖到"好相位"，验证要用连续采样。
2. **「桌面歌词」窗口冒充主窗口**。它常驻、标题固定、同样带锚点；切歌瞬间主窗口
   标题会空掉，此时唯一候选就是它。加了 `_AUXILIARY` 排除，并且"切不出歌手"
   一律降级为 `confident=False`——宁可交出不确度，也不给模型一个看着很确定的错歌名。

### 为什么点播只送到页面

媒体键只能上一首/下一首。真正点播的三条路（见 `providers/kugou.py` 模块文档）里，
这一版选了最保守的一条：有 hash 就直链歌曲页，没有就打开搜索结果页，**最后一下用户点**。
代价是"不全自动"，换来的是 100% 可落地、不改用户机器上的任何设置。
工具描述与回执里都写死了一句"opened=True 只代表浏览器起来了"——不这么写，模型会替用户
宣布"已经帮你播放了"，而酷狗还停在上一首。**过度声称完成比明确失败更伤信任。**

想升级成真点播，只换 `KuGouProvider.play()` 一个方法，seam 与工具层不动。

## D-054 新闻做成 world；"多源同题当重要性"被真机推翻，改成配额轮转

需求：用户要「最近 1 周有什么大的新闻做个归纳给我，附带内容详情」。

### 为什么又是 world，为什么只有一个工具

它有自己的状态（源表、聚类阈值）和默认风险档位，和音乐同一条理由。
但它**只有一个动作** `news_weekly`，不像 web/music 那样有几个：

- 没有 `read(url)`——那是 `web_fetch` 已经有的，重复实现只会让模型在两套几乎一样的
  东西之间随机挑（`mobile` 与 `pinky` 上已经吃过一次这个亏）。
- 没有 `search(keyword)`——"按关键词搜新闻"不是用户要的，"最近一周发生了什么"才是。
  少一个动作，模型就少一个选错的机会。

### 零 key 是硬约束，不是偏好

没有付费新闻 API 的 key，也不该为了一个"本周要闻"去申请一个。RSS 是唯一同时满足
"零 key、零注册、格式稳定、允许程序读取"的通道。境外聚合器（Google News / Bing News /
BBC 中文 / 纽约时报中文）在本机**全部 502**——"让聚合器自带的头条排名当重要性"这条路
直接封死，所以重要性只能自己算。

### 第一个设计被真机 150 条数据推翻

初版假设：**几家同时报道同一事件 = 大事**，把 `coverage` 当主排序键，阈值 0.45。
真机跑出来**零合并**，结果清一色 infoq，排序退化成纯时间序。不是阈值调错了，是：
这 6 个源本来就不是"同一批新闻的不同家报道"，而是 6 个垂直（科技奇闻 / 开源 /
会议软文 / 消费电子 / 数字生活 / 财经）。**指望它们互相印证"大事"是错的模型。**

补上 ithome、leiphone 后跨源同题**真的出现了**，但 226 条里只有 3 对。这就定了调：
coverage 的真实上限是 2，它只能当**加分项**（`>=2` 置顶），不能当主排序键。

### 三个被测出来的数字

| 数字 | 来源 | 为什么重要 |
|---|---|---|
| `CLUSTER_THRESHOLD = 0.25` | 226 条真机标题 | 0.25 抓到的 3 对全是真同题；0.30 只抓 1 对；0.20 开始误报 |
| `MIN_SUMMARY_CHARS = 40` | 各源摘要 p50 | jiemian 16 字、tmtpost 22、infoq 7 全在下面；ifanr 67、sspai 109 在上面 |
| `SUMMARY_LIMIT = 1200` | ithome/leiphone 正文 | 原值 600 会把它们的完整正文砍一半，而那正是用户要的"详情" |

**`infoq` 被从默认源表移除**：20 条摘要全是 7 个字的 `点击查看原文>`，对"内容详情"
零贡献，唯一作用是让 `scanned` 数字变大。一个只贡献噪声的源留在表里是有害的。

### 摘要完整度判三条，不是一条

初版只看结尾（是否以 `…` 收尾）。于是 infoq 的 7 字占位符被判成"完整"，工具输出里
12 条新闻清一色"摘要 7 字"，用户要的详情一条没有。现在要求同时满足：

1. 源站没截断；2. **我们自己没截断**（600 字砍 600 字正文最隐蔽）；3. 长度 >= 40。

第 3 条还下沉到了 `NewsItem` 的 `model_validator`——手工构造条目的 provider
（`fake`、以后的付费 API）忘了算，也不会让模型以为素材够写一段总结。

### 两个"聪明算法"都失败了，留下来是因为它们会再被想到

1. **实体 IDF 加权重叠**（稀有拉丁词/数字当信号，`共享权重 / min(两侧权重)`）：
   短标题上分母塌缩，`Spaceballs` 与 `2027年金价` 只共享一个 `2027` 就得 1.0 分，
   阈值 0.30 匹配 **102 对**，几乎全是误报。**归一化比值在短文本上是陷阱。**
2. **单向包含度** `|交集| / min(|a|,|b|)`：同理，短标题被长标题包住就打满分。

字符 bigram Jaccard 不聪明，但它是唯一在这份语料上**不误报**的。留下。

### 时间窗不是调参，是"同一件事"的定义

`Anthropic 和 OpenAI 先后发现椭圆曲线密码学弱点`(solidot) 与
`英伟达、微软、OpenAI 结盟打通 Agent 上下文`(infoq) 相似度 **0.267 > 阈值**，
只因共享两个大厂名。它们报道的是相隔数天、毫无关系的事。加 `CLUSTER_TIME_WINDOW = 3 天`
挡掉这类误报——这不是凑出来的数字，同一事件的多家报道必然挤在几天内。

### 三个由真机暴露、修在实现里的正确性缺陷

1. **摘要与链接不同源**。初版取 head 的 title/url + best 的 summary，于是出现
   「来源 jiemian、链接指向 jiemian、摘要开头却是"IT之家 12 月 10 日消息"」——
   点进去看到的文章和摘要不是同一篇。用户会以为摘要在说谎。改为**整条取 best**，
   只把 `published` 提到簇内最新。
2. **高频源垄断**。ithome 60 条、每小时一条，永远最新；纯按时间排序时
   solidot/leiphone/ifanr 全被挤掉，结果只有 4 个源——与初版"全是 infoq"同构。
   改为**按源轮转**（先每源出它最好的一条，再出第二条）。
3. **配额在源少时卡死凑不满**。固定 `quota=3` 时 2 个源只能给 6 条，用户要 10 条。
   改成 `max(3, ceil(limit / 源数))`：源少时放宽，源多时仍是 3。

**刻意不把摘要长度放进排序键。** 试过"有详情优先"，结果 ithome 的 60 条 554 字
摘要会挤掉所有财经与商业要闻——那是用"话多的媒体"决定内容，正是垄断问题的另一种形态。
摘要多长是**渲染信息**，不是**入选依据**。

### 验收

真机：「最近一周科技和财经领域有什么大新闻？归纳5条」→ 5 步、7 次工具调用、0 错误。
产出 5 条各带具体数字与链接，并主动区分了"第 1、2 条是两家以上来源同时报道的"
与"第 3-5 条是单源、已 web_fetch 核对、建议保留判断"。这正是 `coverage` 该起的作用：
**交出不确度，而不是替用户下结论。**
