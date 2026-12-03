# Roadmap

> 原则：**每个 Phase 都必须能独立验收、独立提交**。没有测试的 Phase 不算完成，只算草稿。
> 每个 Phase 结束时：`implement → test → review → doc → commit`，并更新 `PROJECT_STATE.md`。
> 顺序可以按实际情况微调，但**里程碑的出口条件不可跳过**。

---

## 里程碑

| 里程碑 | 含义 | 出口条件 |
|---|---|---|
| **M0 地基** | 架构定稿 | 文档三件套就位，关键决策已确认 |
| **M1 会思考** | 有一次完整的 turn/step | FakeLlm 驱动下，能跑出 `turn/start → step/start → assistant/message → step/end → turn/end` 的完整事件序列，且断电可恢复 |
| **M2 能用** | 真实完成任务 | 真 provider + 至少 3 个工具 + 流式 CLI，能完成一件真实工作（读文件、改文件、跑命令） |
| **M3 敢用** | 有安全与韧性 | 权限判定不旁路、审批可审计、压缩不丢事实、错误可归因、崩溃可恢复 |
| **M4 可扩展** | 接外部世界 | Skill / MCP / Memory / 后台任务都能挂上去而不改 Core |
| **M5 可交付** | 是产品 | HTTP API + SSE + Web UI，多会话，可部署 |

---

## Phase 0 — 架构 ✅（2026-12-03）

**出口已达成**：P-001~P-004 按推荐采纳（记录于 `DECISIONS.md` 顶部）。

**产出**：`ARCHITECTURE.md` / `ROADMAP.md` / `PROJECT_STATE.md` / `DECISIONS.md` / `TODO.md` / `CHANGELOG.md`
**出口**：用户确认 4 项关键决策（`DECISIONS.md` 的 P-001 ~ P-004）

---

## Phase 1 — Kernel（基础设施）✅（2026-12-03）

**交付**：`kernel/{errors,ids,clock,cancel,events,container}.py` + 4 个测试文件（25 例）。
`test_layering.py` 的 AST 扫描同时上线，故意反向 import 会被抓。

**范围**

- `kernel/errors.py`：`AgentError` 族，带 `code`，可 JSON 序列化
- `kernel/ids.py`：`SessionId` / `TurnNo` / `StepNo` / `ToolCallId`（`NewType`）
- `kernel/clock.py`：`Clock` 协议 + `SystemClock` + `FrozenClock`
- `kernel/cancel.py`：`CancelToken` / `CancelCause`（幂等、cause 先于 abort 写入）
- `kernel/events.py`：`TypedEventBus`（`emit` / `serial` / `waterfall`，异常隔离、监听器泄漏检测）
- `kernel/container.py`：`ServiceContainer`（register / resolve / child scope / 生命周期）
- `tests/test_layering.py`：AST 扫描 import 方向

**出口**
`test_events.py` 覆盖 waterfall 改写入参、监听器抛异常不中断主流程；`test_cancel.py` 覆盖幂等与 cause 保留；分层测试能抓到一次故意的反向 import。

---

## Phase 2 — LLM 层 ✅（2026-12-03）

**交付**：`llm/{types,fold,adapter,openai_compat,registry,retry,meter}.py` + `tests/fakes/fake_llm.py`。
MockTransport 覆盖 5 种 finish；`pytest -m live` 已对真实网关跑通（黏性头 + usage 口径验证）。

**范围**

- `llm/types.py`：`Message` / `ContentBlock` / `StreamChunk`（7 型）/ `FinishReason`（5 型）/ `Usage`
- `llm/adapter.py`：`LlmAdapter` 协议，唯一方法 `stream(request) -> AsyncIterator[StreamChunk]`
- `llm/openai_compat.py`：OpenAI `/chat/completions` 兼容实现（SSE 解析、tool_call 增量拼装、usage 处理）
- `llm/registry.py`：provider/model 路由 + `prepare_call()` 冻结配置代
- `llm/retry.py`：指数退避 + 可重试错误分类
- `llm/meter.py`：usage 三字段互斥 + 上下文压力估算
- `tests/fakes/fake_llm.py`：脚本化 chunk 序列（所有上层测试的地基）

**出口**
Mock HTTP server 喂 5 种 finish 场景，chunk 折叠结果与预期消息一致；`max_tokens` 时未闭合 tool_call 被丢弃；重试产生 `llm/retry` 事件而非静默。

---

## Phase 3 — Session 事实层 ✅（2026-12-03）

**交付**：`session/{events,store,log,surface,repair,projection}.py` + `test_session.py` / `test_recovery.py`。
torn tail 物理截断、中间行损坏拒绝加载、未知类型 fail-closed 均已测。

**范围**

- `session/events.py`：22 个事件 pydantic 模型 + 判别联合 + `KNOWN_EVENT_TYPES`
- `session/log.py`：`append` / `flush(durable)` / 读回 / seq 连续性校验
- `session/store.py`：`SessionStore` 端口 + `JsonlStore`（批量 fsync、torn tail 截断）
- `session/surface.py`：`fold_surface()`，5 类消息事件 + `replace` 遮蔽 + `source_event_seqs`
- `session/repair.py`：崩溃修复（补 `turn/end{interrupted}` / synthetic tool_result / 截断）
- `session/projection.py`：投影注册表（V1 注册 8 个 key）

**出口**
`test_session.py` + `test_recovery.py`（子进程 SIGKILL 在 4 个位置，重启后事件序列符合 §7.3 矩阵）；surface fold 对 replace 区间的遮蔽正确。

---

## Phase 4 — Agent Loop ✅（2026-12-03）

**交付**：`runtime/{inbox,turn,context,prompt,agent,events,jobs}.py` + `test_agent_loop.py`（13 例）。
出口：事件序列断言（不依赖文本）、取消落半截消息、steering 在 step 边界生效、步数预算 BLOCKED。

**范围**

- `runtime/inbox.py`：双队列 + `claim` / `return_claims` / `splice`（写 `agent/inbox/spliced`）
- `runtime/agent.py`：`kick` / `turn` / `step` / `when_idle` / 三态 phase
- `runtime/turn.py`：7 元 `TurnEndReason` + max-tokens sticky
- 取消贯通：`CancelCause` → `turn/end{aborted}` → 半截内容落盘

**出口**
`test_agent_loop.py` 断言完整事件序列（不是断言文本）；steering（step 中插入消息）、取消、多 turn 连发、工具后继续，四种场景全覆盖。

---

## Phase 5 — Tool Runtime ✅（2026-12-03）

**交付**：`tools/{types,registry,executor}.py` + `test_tools.py`（18 例）。
出口：参数校验、权限判定、超时、取消、异常归因；并行仅在"全部 concurrency_safe 且全部自动放行"时开启（D-020）。

**范围**

- `tools/contracts.py`：`ToolDefinition` / `ToolRunContext` / `ToolResult` / `PreToolDecision` / `PostToolDecision`
- `tools/registry.py`：注册 + `ToolStep.capture()` 快照（本步冻结）
- `tools/schema.py`：JSON Schema 生成与参数校验
- `tools/pipeline.py`：prepare → policy → dispatch → complete；并发安全才并行；按模型顺序提交
- `tools/builtin/todo.py`、`ask_user.py`（最小三个，证明 pipeline 通）

**出口**
并行工具结果按模型顺序提交（用不同延迟的 fake 工具验证）；一个工具抛异常不影响同批其他工具；未知工具 / 坏参数 / 拒绝 / 取消 四种错误码正确。

---

## Phase 6 — Prompt & Context ✅（2026-12-03）

**交付**：`PromptBuilder`（分节、确定性）+ `ContextBuilder`（按"消息组"裁剪，不拆 tool 配对）+ `ContextSource` 扩展点。

**范围**

- `runtime/prompt.py`：有序 section（identity / environment / tools / skills / memory / workspace）+ 增量 `system/message`（无变化不写）
- `runtime/context.py`：runtime context 快照（时间、cwd、平台、模型）作为 `user/message` 注入
- 前缀稳定性：同一 turn 内多 step 的 system 部分字节级一致

**出口**
多 step 场景下 `system/message` 只在首次与内容变化时出现；压缩后触发 rebuild。

---

## Phase 7 — 流式贯通 + 最小 CLI（M2 达成）✅（2026-12-03）

**交付**：`product/cli.py`（chat / run / sessions / show / export / tools / skills）+ `agent/chunk` 事件流。
**真实验证**：`ua run "..."` 在真实网关上跑通 3 step、2 次工具调用、会话可 resume 续聊。

**范围**

- `product/cli`：`ua run "任务"` / `ua chat`，Rich 流式渲染（文本、推理、工具调用、结果）
- 事件 → 渲染的双向映射（`agent/assistant-stream` 帧）
- `.env` / `config.toml` 装配：provider / model / key 读取
- `ua session list` / `ua session resume <id>`

**出口**
真实 provider 下完成一件真事：读文件 → 改文件 → 跑测试 → 汇报。Ctrl-C 中断后 `resume` 能继续。

---

## Phase 8 — Permission & Approval ✅（2026-12-03）

**交付**：`policy/permission.py`（4 档 mode + glob 规则 + 末条优先）+ 审批事件 `approval/asked|decided`。
出口：无 approver 时 ASK → 拒绝（fail-closed）；审批全程可审计。

**范围**

- `policy/permission.py`：三旋钮 + 预设映射表 + `custom` 推导
- `policy/rules.py`：按工具类别 × 路径 × 命令模式的规则判定
- `policy/approval.py`：`approval/asked` ↔ `approval/decided` 配对审计；`unavailable` fail-closed
- CLI 审批交互（y / n / always / 超时）

**出口**
只读模式下写文件被拒且**不进模型上下文之前**就被拒；审批拒绝后模型收到 `DENIED_BY_USER` 并继续；审计事件成对且 id 一致。

---

## Phase 9 — Execution & 内置工具 ✅（2026-12-03）

**交付**：`execution/{base,local}.py`（路径监狱 / 进程组终止 / 输出截断）+ 7 个内置工具（read/write/edit/list/glob/grep/shell）。

**范围**

- `execution/port.py`：`ExecutionBackend` 协议
- `execution/local.py`：路径白名单、写入 version 守卫、命令超时、输出截断、env 凭据过滤
- `tools/builtin/`：`read_file` / `write_file` / `edit_file` / `glob` / `grep` / `shell`
- 后台进程 handle（为 Phase 14 铺垫）

**出口**
路径穿越被拦；写覆盖前必须观察（携带 version）；超时命令被杀且返回部分输出；长输出落 blob 不撑爆上下文。

---

## Phase 10 — 压缩 ⚠️ 部分完成（2026-12-03）

**已做**：上下文预算裁剪（`ContextBuilder`），裁剪单位是"消息组"，不拆 assistant↔tool 配对，并写入省略说明。
**没做**：LLM 生成摘要式压缩（compaction 事件、遮蔽区间、摘要重放）。
**为什么**：预算裁剪能保证请求不超限，这是硬需求；摘要压缩的价值在**长会话成本**，
而当前还没有真实长会话数据来验证摘要是否失真。见 `TODO.md` T-25。

**范围**

- `runtime/compaction.py`：压力触发 + 摘要事务（`compaction/start` → `summary` → `user/message{replace}` → `compaction/end`）
- 工具结果裁剪 + 大文本 offload
- 影子计费：`source_event_seqs` 记录被遮蔽区间

**出口**
压缩后 surface 变短但日志完整；被遮蔽节点仍可追溯；压缩后 `system/message` rebuild。

---

## Phase 11 — Memory ✅（2026-12-03）

**交付**：`memory/store.py`（JSONL 长期笔记 + 关键词打分 + 注入上限）+ `memory_write` / `memory_search` 工具。

**范围**

- `memory/store.py`：项目级 `AGENTS.md` 式记忆 + 用户级 `MEMORY.md` 式记忆（文件即存储，人可读可改）
- `memory/recall.py`：按需注入（不全量塞 prompt）
- 显式写入工具 `remember`（模型主动记）

**出口**
重启后记忆可用；记忆注入不破坏前缀缓存；记忆写入走权限判定。

---

## Phase 12 — Skill ✅（2026-12-03）

**交付**：`extensions/skill.py`（SKILL.md frontmatter 解析、按关键词/`/name` 激活、单技能互斥）。
**取舍**：不支持完整 YAML（只支持 `key: value` 与逗号列表），理由见 D-021。

**范围**

- `extensions/skill.py`：目录发现、frontmatter 解析、触发匹配、`allowed_tools` 收窄、资源引用
- `skill` 加载工具（模型主动加载）+ 自动激活（按 when_to_use）
- 注入 `skills` section

**出口**
Skill 加载后工具集被收窄且不可绕过；Skill 不能凭空获得未注册工具。

---

## Phase 13 — MCP ✅（2026-12-03）

**交付**：`extensions/mcp.py`（stdio JSON-RPC、按 id 配对、stderr drain、tools/list + tools/call）。
**范围**：只做 tools；resources / prompts 未实现（T-30）。测试用自带的最小 MCP server（不依赖官方 SDK）。

**范围**

- `extensions/mcp.py`：stdio + HTTP 传输、`initialize` 握手、`tools/list` / `tools/call`
- 命名 `mcp__<server>__<tool>`、generation swap（失败保留上一代）
- MCP 工具进同一条 pipeline（审批不旁路）
- `ua mcp add/list/remove`

**出口**
接一个真实第三方 MCP Server 跑通；server 挂掉时工具集保留但调用返回明确错误；刷新失败不丢工具。

---

## Phase 14 — 后台任务 ✅（2026-12-03）

**交付**：`runtime/jobs.py`（submit / cancel / wait / list，协作式取消）。
**边界**：单进程 asyncio，进程重启即丢；不做分布式队列（D-022）。

**范围**

- `jobs/`：`JobRuntime`（进程内 asyncio 任务，非消息队列）+ `job/registered` / `job/settled`
- `shell` 后台 handle 接入
- 完成/失败通知（注入下个 turn 的消息）

**出口**
长命令后台跑，Agent 继续对话；job 崩溃不影响主循环；重启后未完成 job 标记为 `INTERRUPTED`。

---

## Phase 15 — 可观测性 ✅（2026-12-03）

**交付**：`observability/logging.py`（JSON 行）+ `observability/metrics.py`（从事件流派生，可对历史会话重算）。

**范围**

- 结构化日志（JSON lines，字段固定）
- `ua trace <session>`：把 jsonl 渲染成人类可读时间线（含工具耗时、审批、压缩）
- usage / 延迟统计

**出口**
能回答"这次为什么调了这个工具"——从 trace 直接读出来。

---

## Phase 16 — Product API（M5 入口）✅（2026-12-03）

**交付**：`product/{config,runtime,api,cli}.py`。HTTP：会话 CRUD、`/messages`、`/stream`(SSE)、
`/approvals` 带外审批、`/cancel`、`/tools`。
**未做**：鉴权、多用户、配额（T-14）。

**范围**

- FastAPI：`POST /sessions`、`POST /sessions/{id}/messages`、`GET /sessions/{id}/events`(SSE)、`POST /cancel`、`POST /approvals/{id}`
- 事件 → SSE 帧映射（token 级）
- 多会话并发（每会话一个 driver）

**出口**
curl 能完成一次带工具与审批的完整任务；SSE 断线重连能从 `seq` 续上。

---

## Phase 17 — Web UI ✅（2026-12-03）

**交付**：`frontend/`（React 19 + Vite + TS，构建产物由 FastAPI 托管）。

- 会话：新建 / 搜索 / 重命名 / 删除（移入 `_trash`，不物理删除）
- 对话：流式 token 增量、Markdown + 代码高亮、思维链折叠、自动贴底滚动
- 工具：折叠卡三态（运行中 / 成功 / 失败）、参数与结果分节；失败自动展开
- 审批：弹窗展示危险级别与参数，三档答复（拒绝 / 允许 / 本会话全部允许）
- 权限：输入框下方三档选择器（只读 / 询问 / 全自动），**逐轮生效**，实际档位写进 `turn/start`（D-028）
- 面板：工作区文件树与预览（文本 / 图片）、工具清单、技能列表
- 主题：浅 / 深双主题，`?theme=dark` 可强制；`?panel=1` 直达右侧面板

**顺带修的**：SSE 帧补上 `type` 标签（原先前端只能靠形状猜事件类型）；
`product/export.py` 抽出，导出与 CLI 共用摘要规则。

---

## Phase 18 — Connector ✅（2026-12-03）

**交付**：`extensions/connector.py`（声明式 HTTP → 工具，路径占位符 / query vs body / 密钥不进错误信息）。
**取舍**：只做无状态 HTTP；OAuth 刷新、签名等复杂认证走 MCP server（D-023）。

统一凭据存储 + 至少一个真实 Connector（GitHub 或 Notion），产出 `ToolDefinition(kind="connector")`。

---

## Phase 19 — Subagent & Fork（未开始）

`spawn_agent` 工具 + 父子 scope + 取消级联 + `session/end-seed` fork。

---

## Phase 20 — World Adapter（未开始）

`world/adapter.py` 协议 + `home` 适配器（复用现有 `home-generative-agent-main` 与 `mqtt` 资料）。
**验收标准：接入它时 Agent Core 零改动。**

---

## Phase 21 — 生产加固（未开始）

Docker 沙箱、限流、成本上限、多用户、部署脚本、崩溃演练。

---

## 排期建议（相对顺序，不是日期）

```
P0 ─┬─ P1 ─ P2 ─ P3 ─ P4 ─ P5 ─ P6 ─ P7  ← M2「能用」是一个必须尽快到达的点
    │                              │
    └────────────── P8 ─ P9 ─ P10 ─┘  ← M3「敢用」
                      │
                      P11 ─ P12 ─ P13 ─ P14 ─ P15  ← M4「可扩展」
                                        │
                                        P16 ─ P17 ─ P18 ─ P19 ─ P20 ─ P21
```

**P7 是心理分水岭**：到那一步它已经是个能干活的产品，之后的每个 Phase 都是加固与扩展。
