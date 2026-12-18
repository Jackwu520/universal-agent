# UniversalAgent 前端 · 现有后端功能全面对齐与实际可用性建设 交付报告

> 交付角色：Agent C（前端主开发）
> 交付范围：在 FE-00～FE-02 基础上，按最新任务书重新扫描后端源码 / API / 事件协议 / 数据契约，一次性完成授权范围内的前端对齐工作
> 开发分支：`fe/agent-c-backend-alignment`（基于上一阶段 `fe/agent-c-fe00-02` 的 `3fb14c1`，未合并 `main`）
> 交付日期：2026-12-17 · 状态：已完成，等待独立审阅及合并授权
> 说明：本轮**未修改任何后端业务源码**，未触碰工作区里他人未提交的 `cli.py` / `tui.py`，未合并 `main`，无 git remote（一切提交仅在本地分支）。

---

## 1. Git 基线与提交记录

### 1.1 仓库与分支基线

| 项 | 值 |
| --- | --- |
| 仓库工作区 | `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/main-0bff66d5`（无 remote） |
| `main`（本地） | `27d48d2`（`merge: 合并 UA-1 最终候选版本…`） |
| 上一阶段分支 `fe/agent-c-fe00-02` | `3fb14c1`（`9013e7b` → `0d1dd11` → `580657b` → `3fb14c1`），**未合并 `main`** |
| 本轮分支 `fe/agent-c-backend-alignment` | 基于 `3fb14c1` 新建并切换，**未合并 `main`** |
| 后端开发分支（仅核对，未合并、未改动） | `workbuddy/ua-2`（含 `workbuddy/ua-2-repair` 已并入），与 `main` 差异 `81 files +27051/−695`，其中 `-- src` 为 `52 files +14373/−666` |

### 1.2 后端开发分支核对结论（决定对齐对象）

对 `git diff main..workbuddy/ua-2` 逐项核对后确认：

- **HTTP API 面相对 `main` 仅新增 1 条路由**：`POST /control/stop`，且仅当 `create_app(control_token=..., request_stop=...)` 显式传入时才注册；需回环地址 + header `x-ua-control-token`，否则 403 `CONTROL_TOKEN_INVALID`；成功返回 `{"status":"stopping"}`。
- 其余差异为内部实现（统一 lifespan 生命周期、`rt.lifecycle`、`LifecycleState.STOPPED/FAILED` 时 `rt.reset_lifecycle()`），以及调度器引擎、主动认知、Context 2.0、事件服务等**尚无对应 HTTP 路由**的内部能力。
- 因此：**本轮前端对齐对象 = `main`（`27d48d2`）的 36 条 `@api.*` 路由**；`ua-2` 内部能力在能力矩阵中统一记为 `NOT_READY`（待后端合并并暴露接口后再接），不在前端伪造入口。

### 1.3 本轮提交记录（分支 `fe/agent-c-backend-alignment`）

| 提交 | 提交信息 | 范围与规模 |
| --- | --- | --- |
| `77d4ff1` | `feat(fe): 后端能力对齐——目标用户入口/验收与核验详情/待核验区分/上下文预算/技能错误/通知中心/事件注记` | 11 文件，+1410 / −27，仅 `frontend/src/**` |
| `6577583` | `test(fe): 对齐功能 Vitest（18 例）与真实联调脚本 alignment_smoke.py` | 2 文件，+702，仅 `frontend/tests/**` + `frontend/e2e/alignment_smoke.py` |
| 本报告所在提交 | `docs(fe): FE_BACKEND_ALIGNMENT_REPORT.md（后端对齐能力矩阵/接口需求/测试与联调）` | 1 文件，仅 `development_plan/FE_BACKEND_ALIGNMENT_REPORT.md` |

基线以来的完整链：`27d48d2 (main)` → `9013e7b` → `0d1dd11` → `580657b` → `3fb14c1` → `77d4ff1` → `6577583` → 本报告提交。

### 1.4 刻意保持未提交 / 未改动

- `src/universal_agent/interfaces/cli/cli.py`（`M`）、`src/universal_agent/interfaces/cli/tui.py`（`??`）：非本轮改动、非前端，原样保留，**未暂存、未提交、未修改**。
- 后端 `src/**` 业务源码：零修改（只读审计）。
- 前端旧有未提交成果：已在 `9013e7b` 与 FE-00～02 提交中固化，本轮在其上增量开发。

---

## 2. 完整前后端能力对照表

状态口径（任务书要求，严格区分）：
`FULL` 已真实接通并验证 · `PARTIAL` 部分接通 · `API_GAP` 缺少后端接口 · `BLOCKED` 环境或依赖阻塞 · `INTERNAL` 内部机制、无需独立操作入口 · `NOT_READY` 后端尚未实现（如仅存在于未合并的 `ua-2`）。

「验证」列：`单测` = Vitest（Mock 契约测试）；`联调` = 本轮隔离后端真实联调（`alignment_smoke.py`，33 项）；`旧联调` = 上一阶段对真实后端 `127.0.0.1:57702` 的 27 图回归；`代码` = 静态核对源码契约。

| # | 领域 / 能力 | 后端实现（证据） | 前端承接（文件 / 组件） | 状态 | 验证 |
| --- | --- | --- | --- | --- | --- |
| 1 | **Agent Loop**：对话、流式输出、工具调用展示、过程折叠、停止/插话/追加指令 | `POST /sessions/{id}/messages`、`/stream`（SSE 订阅 10 类 `agent/*` 事件）、`/cancel`、`/steer`、`/inject`；`agent_loop/loop.py` | `core/api/stream.ts`（SSE 拼帧/CRLF/坏帧/Abort）、`core/state/chat.ts`、`features/chat/*`、`ProcessBlock`、`ToolCard`、`Composer` | FULL | 单测 + 联调 + 旧联调 |
| 2 | **Session**：列表、新建、重命名、删除、URL 恢复、多标签同步、时间分组、搜索、详情 | `GET/POST /sessions`、`GET/PATCH/DELETE /sessions/{id}`、`GET /sessions/{id}/status` | `features/sidebar/Sidebar`、`app/urlState.ts`、`App.tsx`（`?session=`）、`storage` 同步键 `ua.sessions.rev` | FULL | 单测 + 联调（新建/URL/刷新恢复）+ 旧联调 |
| 3a | **Task / Goal 用户创建与验收条件修订**（本次新接通） | `POST /sessions/{id}/goal`（`CreateGoalRequest`，仅回环，运行中 409，`GOAL_INVALID` 等 409 `{code,message}`）、`POST /sessions/{id}/goal/acceptance`（`AmendGoalRequest`，`goal_id + revision` CAS，version+1） | `core/api/client.ts`（`createGoal` / `amendGoal` / `skillErrors`）、`features/chat/GoalEditor.tsx`（草稿校验、只提交变化字段、CAS 冲突解释与刷新）、`GoalBar`（「设定目标」/「修改」入口） | **FULL（新增）** | 单测 + 联调（创建/落盘/修订 revision 1→2/空目标拦截/取消不写/刷新恢复） |
| 3b | **Task / Goal 投影与人工确认** | `GET /sessions/{id}` 的 `task{status,drivable,reason,completion_verified}`、`goal`、`todos`；`POST /sessions/{id}/goal/confirm`（CAS，409 码 `GOAL_ID_MISMATCH` / `GOAL_REVISION_MISMATCH` / `GOAL_ALREADY_VERIFIED` / `GOAL_STATE_CONFLICT`）；`task/driver.py` | `features/tasks/TaskCenter.tsx`（8 状态投影、筛选、轮询、人工确认、停止）、`taskService`、`taskModel`、`GoalBar` | FULL | 单测 + 旧联调（真实 blocked 样本） |
| 3c | **Todo 计划** | 会话事件 `todo/update`；`GET /sessions/{id}.todos` | 对话时间线工具卡（`todo_write`）+ 检视面板 TaskTab 快照 | FULL | 旧联调（4 条 Todo 真实样本） |
| 3d | **目标暂停 / 继续（用户侧）** | 仅模型工具 `update_goal`（`GoalOrigin.MODEL`）；`PersistentTaskDriver` 只驱动 `drivable`（active / needs_repair） | 任务详情 `paused` / `background` 显示如实说明，不放假按钮 | API_GAP（`TASK-PAUSE-01` / `TASK-RESUME-01`） | 代码 |
| 3e | **跨会话任务聚合列表** | 无 `GET /tasks`；仅逐会话 `GET /sessions/{id}` 投影 | `taskService.loadTaskOverview` 组合实现（最近 24 个会话 → 并发 4 拉详情） | PARTIAL（`TASK-LIST-01`） | 单测 + 旧联调 |
| 3f | **后台驱动轮次取消** | `POST /sessions/{id}/cancel` 只作用于 `state.runners` 前台轮次，后台返回 `cancelled=false` | 任务中心「停止任务」按回执如实提示 | API_GAP（`TASK-CANCEL-01`） | 旧联调 / 单测 |
| 4 | **Persistent（持续驱动可观测）** | `bootstrap/persistent.py`：`goal/change(round_start)` → `developer` 消息（`source=driver`, `task_id=goal.id`）→ 轮次 → `block`/`pause`/结束；通知走 `/notices`；`unattended_exec_guard`；`TurnStopGate`（NUDGE/STOP） | 本轮新增注记：`turn/start` 非 user `trigger`（`后台任务自动续跑` / `外部触发轮次`）、`developer/message`（`后台任务续跑指令：…`）；任务中心 `background` 状态；`goal/change` 轮次投影 | PARTIAL（可观测 FULL；用户控制缺口见 3d/3f；隔离环境未跑真实驱动端到端） | 单测 + 代码；真实驱动轮次由旧联调样本佐证 |
| 5 | **Recovery**：中断待恢复、断流保护、模板引擎恢复提示 | `assess_task` → `needs_repair`；`recovery_notes(events)`（`TOOL_OUTCOME_UNKNOWN` / `TOOL_NOT_STARTED`）仅进程内；会话事件闭集 | 任务详情「中断待恢复」；流结束未见 `turn-end` → 不视为完成 + 重同步；本轮新增 `llm/retry`、`context/trimmed` 注记、审批询问/结果注记；**逐工具「结果未知」无投影端点** | PARTIAL（`TASK-RECOVER-01`） | 单测（app/sse）+ 旧联调 |
| 6 | **Context / Compaction** | 会话事件 `compaction`、`context/trimmed`（`ContextTrimmedData`）；`token_guard`（`_token_guard_view`：`UA_LLM_CONTEXT_WINDOW` / `MAX_OUTPUT_TOKENS` / `SAFETY_MARGIN_TOKENS`）；`PATCH /settings` 先试装校验再 `update_env_file` + `reload_llm` | `chat.ts` 压缩注记（既有）+ 裁剪注记（新增）；`ProcessBlock` 折叠；`SettingsDialog` 新增 3 个预算输入 + `TokenGuardCard`；`InspectorPanel` 运行信息「上下文预算」行；`SettingsView.token_guard` 契约 | **FULL（新增预算设置与展示）** | 单测 + 联调（未启用 → 填 128000 → 已启用/预算 119552/输出预留 2048） |
| 7 | **Memory** | 仅模型侧记忆工具与内部存储；本次审计未发现 HTTP 查询/管理接口 | 未做界面（不展示虚假入口） | API_GAP（`MEMORY-01`） | 代码 |
| 8 | **Experience** | 仅模型侧经验/教训沉淀能力（工具 / 内部）；无 HTTP | 未做界面 | API_GAP（`EXPERIENCE-01`） | 代码 |
| 9 | **Model / Provider / 设置** | `GET/PATCH /settings`（model / provider / base_url / api_key / `context_window` / `max_output_tokens` / `safety_margin_tokens` / `usage_schema` / `images` 等）；PATCH 先 `LlmRegistry.from_env(candidate)` + `refresh_model_budget` 校验，失败 400 不写盘；`rt.reload_llm` | `features/settings/SettingsDialog`（ModelPane 读写、遮蔽 API Key、预算输入、错误展示）、`TokenGuardCard` | FULL（原始预算值回填缺口见 `SETTINGS-BUDGET-RAW-01`） | 单测 + 联调（PATCH 生效并触发设置重载后目标保持 revision 2） |
| 10 | **Permission / Approval** | `security/policy/permission.py`（`DangerLevel`、`PermissionMode=ask|allow|readonly|deny`、`narrow_permission` 只可更严）；`SendMessage.permission`；`GET /sessions/{id}/approvals` + `POST /approvals/{call_id}`；事件 `approval/asked` / `approval/decided` | `PermissionPicker`（4 档随消息发送）、`ApprovalDialog`（拒绝 / 本会话全部允许 / 允许）、审批轮询、本轮新增历史注记（asked/decided 配对合并为「审批结果：…」） | FULL（现有接口面）；推送与元数据见 `APPROVAL-PUSH-01` / `APPROVAL-META-01` | 单测 + 旧联调（真实审批 300s 超时 → 已拦截 → blocked） |
| 11 | **Completion Verification** | `Goal.verification{state:declared|verified|unverified, reason, evidence[], source:program|manual, confirmed_goal_id, confirmed_revision}`、`Goal.acceptance{conditions[{kind:file_exists|file_equals|file_contains, path, value}], source, version, note}`；`verify_completion`；confirm CAS | 本轮新增：`parseGoal` 保留 `verification/acceptance/created_by`（修复流式帧丢字段）；`goalPhaseLabel` 对 `complete + 未核验` 显示「已声明完成（待核验）」；`GoalBar` 展开区、检视面板 TaskTab、任务详情三处展示验收条件 / 核验来源 / 证据；人工确认只在 `unverified` 出现 | **FULL（新增核验/验收详情与待核验区分）** | 单测 + 联调（无核验结论不写「已完成」、展开可见验收条件与核验结论、任务详情区分） |
| 12 | **SubAgent** | `SessionMeta.parent_session` 字段；`task` 工具可派生子代理；无 HTTP 子会话列表/聚合 | 未做子会话导航/归属展示 | API_GAP（`TASK-SUBAGENT-01`） | 代码 |
| 13 | **Scheduler / 提醒** | 模型工具 `reminder_*` + `ReminderScheduler`（内部）；通知负载含 `reminder_id / fire_count / scheduled_for / fired_at / next_due_at`；无 HTTP CRUD | 本轮新增：`NoticePayload` 补齐调度字段，`noticeHint` 将提醒来源/计划/次数/下次时间作为通知中心悬停说明；无提醒管理界面 | API_GAP（`SCHEDULE-01`）；`ua-2` 调度引擎 NOT_READY | 单测（noticeHint）+ 联调（通知中心链路）+ 代码 |
| 14 | **Proactive（主动服务）** | `ua-2` 内部主动认知引擎，无 HTTP 路由（未合并） | 未做界面 | NOT_READY（`PROACTIVE-01`） | 代码（分支 diff 核对） |
| 15 | **Notification** | `GET /notices`（SSE `agent/notice`，5s keepalive）；斜杠命令经总线 emit notice（`source=command`）；`JobManager` 仅进程内；无通知历史接口 | `useNotices`（退避 1→15s、离线等待 `online`、重连后全量重同步）+ 本轮新增 `NoticeCenter`（`/notices` 与流内 `agent/notice` 页内记录、上限 50、未读红点、清空、来源标签）、`noticeHint`、toast | PARTIAL（页内历史 FULL；持久化/未读见 `NOTICE-HIST-01`，结构化事件见 `NOTICE-BG-01`） | 单测 + 联调（`/help` 命令通知被记录并带来源标签）+ 真实断网重连验证 |
| 16 | **Tools / Skills / MCP** | `GET /tools`；`GET /skills`；`GET /skills/errors`（frontmatter 失败/重名 → `[{path,message}]`）；MCP server 以 `mcp:<server>` 组出现在 `/worlds` | 设置 › 能力：工具/技能清单、World 开关（含 MCP 组）；本轮新增 `api.skillErrors` + `SkillSection` 顶部 `card--warn`「技能加载失败（已跳过）」+ 原因 + 路径；`/help` 注记；检视面板 MCP 工具计数 | **FULL（新增技能加载错误展示）** | 单测 + 联调（`broken` 技能与 `demo-report` 同时展示）+ 旧联调 |
| 17 | **Workspace** | `GET /workspaces`、`POST /workspace/switch`、`GET /workspace/tree?path=`、`GET /workspace/file?path=`；切换后 `_rebind_memory` / `rebind_agent` | `WorkspaceSwitcher`、`FileDrawer`（树浏览 + 只读预览）、检视面板「任务产物」 | FULL | 单测 + 旧联调 |
| 18 | **World** | `GET /worlds`（`{name,label,detail,enabled,available,tool_count}`，含 `home/mobile/mcp:*/web/music/news/visual`）、`POST /worlds/{name}` `{enabled}`（404/409，下一轮生效，状态存 `worlds.json`） | 设置 › 能力 CapsPane 开关；检视面板 World 计数 | FULL | 单测 + 代码（联调未逐一开关，避免改变隔离环境行为） |
| 19 | **Usage** | `GET /usage`（远端配额 + 本地 token 用量，`usage_view`）；运行时事件 `agent/*` 携带 usage | `QuotaCard`（阿墨账本）、`UsagePane`、本轮 `InspectorPanel` 新增 `assistant_messages` / `retries` / `cache_write_tokens` | FULL | 单测 + 旧联调 + 联调（运行信息指标） |
| 20a | **Home / 家里**（既有产品能力） | `GET /api/home/entities[/{id}]`、`/status`、`POST /entities/{id}/actions`、`GET /api/home/stream` | `features/home/*`（既有 `HomeApp` 原样保留）、顶栏「家里」入口（`home_world.enabled` 时出现） | FULL（未扩展新功能） | 旧回归（既有单测 + 构建） |
| 20b | **斜杠命令** `/goal` `/help` `/goal clear` | 命令由后端 `_run_command` 处理并经总线 emit notice（`source=command`），不发给模型 | `Composer` 原样发送；`chat.ts` 将 notice 渲染为 `.note`；本轮进入通知中心 | FULL | 联调（发送 `/help` 出现命令说明与通知记录）+ 单测 |
| 20c | **非流式消息 / 外部注入** | `POST /sessions/{id}/messages`（非流式）、`POST /sessions/{id}/inject` | `client.ts` 已有封装，UI 不用（流式与 TUI/外部注入替代） | INTERNAL | 代码 |
| 20d | **事件流完整性** | `/stream` 只转发 `_STREAM_EVENTS`（10 类），不转发落盘的 `goal/change`、`approval/asked|decided`、`todo/update`、`developer/message`、`user/message` 等；前端靠轮询/`/notices`/刷新收敛 | 现有刷新机制保证最终一致；历史回放从 `GET /sessions/{id}.events` 完整重建（本轮补齐多类注记） | PARTIAL（`EVENT-STREAM-01`） | 代码 + 联调（目标变更后经刷新/`refreshToken` 收敛） |
| 20e | **SSE 断线续传** | 无 `Last-Event-ID` / 序号续传；仅连接级重试 | `useNotices` 退避重连 + `onReconnect` 全量重同步；对话流中断不自动重发有副作用的 `POST /stream` | PARTIAL（`SSE-RESUME-01`） | 单测 + 本轮真实断网重连验证 |
| 20f | **附件 / 多模态上传** | `SettingsView.images` 开关存在，但 `SendMessage` / `StreamRequest` 无附件字段、无上传端点 | 未添加附件按钮（不展示不可用入口） | API_GAP（`ATTACH-01`） | 代码 |
| 20g | **进程控制 `POST /control/stop`** | 仅 `ua-2` 且需显式注入 `control_token` + `request_stop`；非 `main` | 无 | NOT_READY（未合并） | 代码（分支 diff） |
| 20h | **Context 2.0 / 事件服务 / tool_discovery 等** | 仅 `ua-2` 内部模块，无 HTTP | 无 | NOT_READY | 代码（分支 diff） |

**矩阵统计（按上表 32 行计）**：FULL 15 行（1、2、3a、3b、3c、6、9、10、11、16、17、18、19、20a、20b）、PARTIAL 6 行（3e、4、5、15、20d、20e）、API_GAP 7 行（3d、3f、7、8、12、13、20f）、NOT_READY 3 行（14、20g、20h）、INTERNAL 1 行（20c）。其中本轮**新增接通或显著补全**并达到 FULL 的为：3a（目标创建与 CAS 修订）、6（上下文预算设置与 `TokenGuardCard`）、11（验收条件 / 核验详情 / 待核验区分）、16（技能加载错误展示）；其余 FULL 行既有可用的部分在本轮回归中保持无退化，并在事件注记、运行指标、通知中心（15 行页内部分）等处得到增强。`BLOCKED`：无功能级阻塞；仅个别**验证项**受隔离环境无可用真实 LLM 密钥所限（见第 7.5 节，如实标注，不影响功能交付）。

---

## 3. 实际新增及修复的功能

> 原则：所有展示均来自真实后端字段与事件；新增代码不复制后端状态机、调度、权限裁决、核验或记忆逻辑，只做请求封装、契约解析、展示与交互编排。

1. **目标用户侧创建与 CAS 修订（新接通，FULL）**
   - 背景：后端 `POST /sessions/{id}/goal` 与 `POST /sessions/{id}/goal/acceptance` 已实现但前端未暴露，用户无法在界面设定目标 / 修改验收条件（此前只能由模型工具或可信入口产生）。
   - 实现：`api.createGoal(sessionId, input)`（body `{objective, max_rounds ?? null, conditions ?? [], source:'user:api', note ?? null}`）、`api.amendGoal(sessionId, input)`（**只带实际给出的字段**，避免把未改字段覆盖为 null）。
   - `features/chat/GoalEditor.tsx`（398 行，新）：`create` / `amend` 两模式弹窗；草稿类型 `GoalDraft{objective,maxRounds,rows,note}`；`validateDraft` 拦截空目标、超 2000 字、轮次非 1–1000 整数、条件 >20 条、缺路径、绝对路径/含 `..`、非 `file_exists` 缺期望文本、备注超 500；`buildConditions` 过滤空行并去掉 `file_exists` 的 `value`；`buildAmendInput` 通过 `conditionsEqual` 只提交发生变化的字段，全部未变返回 null 并提示「没有修改任何内容」不发请求；`goalMutationError` 将 403 `LOCAL_LOOPBACK_ONLY`、409 `GOAL_ID_MISMATCH` / `GOAL_REVISION_MISMATCH`（触发 `onStale` 刷新并关闭编辑器）、409 运行中、其他 `ApiError` 翻译为明确文案。
   - `features/chat/GoalBar.tsx`（重写）：无目标且传入 `onCreate` 时显示「设定目标」；有目标时显示「修改」（`busy` 时禁用并提示会话运行中）；`App.tsx` 接入 `goalEditor` 状态、`onSaved`（更新 `goal`、toast、刷新详情与 `refreshToken`）、`onStale`（重拉最新目标并提示重新打开）。
2. **修复：流式目标帧丢失 `verification / acceptance / created_by`（缺陷修复）**
   - 原 `core/state/goal.ts::parseGoal` 仅解析 `id/objective/phase/revision/rounds_started/max_rounds/blocker`，模型工具 `update_goal` 等流式返回的 `goal` 会丢掉核验与验收信息，导致详情展示缺字段或无法区分完成声明与核验。
   - 现保留 `verification`（严格校验 `state ∈ {declared, verified, unverified}`、`reason`、`checked_at`、`evidence: string[]`、`source`、`confirmed_goal_id`、`confirmed_revision`）、`acceptance`（`conditions[].kind ∈ {file_exists, file_equals, file_contains}`、`path` 非空、`value: string|null`、`source`、`version`、`note`）、`created_by`；非法结构返回 `null` 不臆造。
3. **「已完成」与「待核验」明确区分，并展示权威验收条件与核验结论（FULL）**
   - `goalPhaseLabel(goal)`：`phase === 'complete'` 且 `verification?.state !== 'verified'` → **「已声明完成（待核验）」**；其余沿用相位标签（进行中/已暂停/已阻塞/已完成）。
   - `GoalBar` 展开区（长目标、有条件、有核验结论或有阻塞原因时可展开）新增：「权威验收条件」（未设定 / 无可自动判断条件只能人工确认 / 条件列表 `<code>kind</code> + conditionText`、来源、version、备注）、「核验结论」（state、人工确认/程序核验来源、reason、证据；无结论时 `complete` 显示「只有完成声明，尚无核验结论 → 待核验」）、「修订 r · 已续跑 X/Y 轮 · 创建者」、命令提示。
   - `InspectorPanel` TaskTab 增核验来源与证据行、新增「权威验收条件（source · vN）」块；`TaskCenter` 任务详情沿用并展示 `verification` / `acceptance`（既有），与「待核验」筛选/标签一致。
4. **上下文预算设置与 `token_guard` 可视化（FULL）**
   - `contracts/types.ts` 增 `TokenGuardView`（`enabled, reason, context_window, source, effective_input_budget, output_reserve, last_estimated_input, last_prompt_tokens, context_pressure`），`SettingsView.token_guard`，`SettingsPatch` 增 `context_window / max_output_tokens / safety_margin_tokens`。
   - `SettingsDialog` ModelPane 增 3 个数字输入（留空 = 不修改；非负整数校验，失败不发请求）；保存走真实 `PATCH /settings`。
   - 新导出 `TokenGuardCard`：启用时展示窗口 / 输入预算 / 输出预留 / 最近估算输入 / 最近 prompt tokens / 当前压力百分比与来源；未启用时展示后端 `reason`（如 `context window unknown`）并说明填充上下文窗口即可启用。
5. **技能加载错误展示（FULL）**
   - 客户端新增 `api.skillErrors()`；`SkillSection` 并行拉 `api.skills()` 与 `api.skillErrors()`（失败降级为空不阻塞技能清单），概要显示「· N 个加载失败」，列表顶部以 `card--warn` 展示「技能加载失败（已跳过）」、`message` 与 `path`。
6. **会话事件注记扩展（FULL 单测 + 联调命令链路）**
   - `chat.ts::rebuild` 新增可读注记：`turn/start` 非 `user` 触发（`driver` → 「后台任务自动续跑」，其余 → 「外部触发轮次（trigger）」）；`context/trimmed`（「模型上下文已按预算裁剪（约 before → after 字符，units 项）」）；`llm/retry`（「模型请求重试（第 attempt 次 · code）」，hint 含延迟）；`approval/asked` + `approval/decided`（同一 `tool_call_id` 配对，结果原地改写为「审批结果：已允许/已拒绝（note）」，仅 asked 时保留「等待审批：tool（reason）」）；`developer/message`（「后台任务续跑指令：首行截断」，hint 为全文）。
   - `goal/change`、`todo/update`、`system/message`、`tool/start`、`step/end`、`session/created` 仍不做逐条注记（避免噪声；由 GoalBar / Todo 快照 / 工具卡呈现），记录为展示策略。
7. **通知中心与提醒字段悬浮说明（页内历史 FULL；持久化 API_GAP）**
   - 新组件 `features/chat/NoticeCenter.tsx`（125 行）：顶栏按钮（未读红点，`aria-label` 含未读条数）→ 弹层列出本次打开页面期间收到的全部通知（`/notices` 常驻流 + 流内 `agent/notice` 斜杠命令结果），倒序、来源标签（提醒/命令/后台任务/错误/对话）、本地时间、/悬停 `hint`、清空按钮、点击外部或 Escape 关闭、打开即消未读；底部明示「刷新页面后不保留历史（后端暂无通知历史接口）」。
   - `App.tsx`：`noticeLog` 状态（上限 50 条）、`pushNotice` 供两条通道复用；`NoticePayload` 补 `reminder_id / fire_count / scheduled_for / fired_at / next_due_at`，`noticeHint(payload)` 生成来源/计划/第 N 次触发/下次时间的悬停说明。
8. **检视面板运行信息补齐（FULL）**
   - RuntimeTab：「步骤 / 工具」增 `assistant_messages`；「审批」行改为「审批 / 重试」并展示 `retries`；Token 用量增 `cache_write_tokens`；新增「上下文预算」行（启用：来源、窗口、输入预算、输出预留、当前压力%；未启用：原因）。TaskTab 增验收条件与核验来源/证据。
9. **样式（仅追加）**：`styles/features.css` +228 行（goal 展开区、GoalEditor、通知中心、TokenGuardCard、技能警告卡、≤720px 响应式），未改动基础令牌与主题皮肤定义。

---

## 4. 前端架构变化

- 技术栈保持不变：React + TypeScript + Vite；通信仍为 `fetch` + SSE（`core/api/stream.ts::readSSE`），无新增运行时依赖。
- 分层边界（新增/修改落点）：
  ```text
  frontend/src/
    core/contracts/types.ts        # +TokenGuardView / SkillError / GoalCreateInput / GoalAmendInput / NoticePayload 调度字段
    core/api/client.ts             # +createGoal / amendGoal / skillErrors（真实 HTTP，无 mock 回退）
    core/state/goal.ts             # parseGoal 保留 verification/acceptance/created_by；+goalPhaseLabel / conditionText / parseConditions
    core/state/chat.ts             # rebuild 增 5 类注记（driver 轮次/续跑指令/重试/裁剪/审批配对）；+noticeHint
    features/chat/GoalBar.tsx      # 无目标「设定目标」、有目标「修改」、展开验收条件与核验结论
    features/chat/GoalEditor.tsx   # 新：目标创建/修订弹窗（纯前端校验 + 差异 CAS 提交 + 409 冲突处理）
    features/chat/NoticeCenter.tsx # 新：页内通知历史/未读/清空（数据全部来自 App 收集的真实 frame）
    features/workspace/InspectorPanel.tsx  # 运行信息指标 + 上下文预算；TaskTab 验收/核验来源与证据
    features/settings/SettingsDialog.tsx   # 3 个预算输入；+TokenGuardCard；技能加载失败警告
    app/App.tsx                    # goalEditor / noticeLog 状态编排、NoticeCenter 顶栏挂载、GoalBar 回调接线
    styles/features.css            # +228 行（仅新增类名）
  ```
- **不越界**：目标相位/轮次上限/核验结论仍完全以后端 `goal`、`task`、`verification`、`acceptance` 为准；前端 `GoalEditor` 只做输入校验与差异计算（提交前不产生任何本地 phase），CAS 冲突以服务端 409 `code` 为准并刷新；权限、审批、调度、记忆逻辑零复制。
- **主题与阿墨**：鲸鱼娘主题、`themes/professional`、外观配置键、`avatar/AvatarStage.tsx` 的 `AVATARS` 注册表与 `fishBrain` 均未改动；联调确认 `.fish` 仍在页面、主题按钮可切换 `data-theme`。可切换主题架构保持。
- **测试与联调资产**：
  - `frontend/tests/alignment.test.tsx`（391 行，6 组 18 例）。
  - `frontend/e2e/alignment_smoke.py`（311 行）：在隔离工作区/隔离后端上真实创建会话、创建与修订目标、校验预算、查看技能错误、任务中心与检视面板，产出 12 张截图 + `report.json`；支持 `UA_FE_URL` / `UA_E2E_OUT` / `UA_CHROME` 复用。
- **技术债记录**：`App.tsx` 由约 966 行增至 1029 行（新增 `goalEditor` / `noticeLog` 编排）；后续建议抽出 `useGoalEditor` / `useNoticeLog` / `useApprovals` 等 hooks（见第 10 节）。

---

## 5. 尚缺少的后端 API 需求

> 统一格式；沿用上一期报告编号，新增编号以 ★ 标注。全部**不阻塞**本轮已交付内容；`ua-2` 未合并能力单列为 NOT_READY，不在此重复开需求。权限除注明外均为与现有读/写接口一致的「本机回环」。

| 编号 | 所属能力 | 现有后端实现 | 接口缺口 | 建议请求 / 响应 | 事件需求 | 前端影响 | 阻塞 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **TASK-LIST-01**（沿用） | 任务聚合 | `assess_task` 每会话投影；`GET /sessions/{id}` 返回 task/goal/todos | 无跨会话任务查询；前端只能扫最近 24 个会话（并发 4），无 `updated_at` 排序 | `GET /tasks?status=…&limit=50&cursor=…` → `{items:[{session_id,title,goal_id,objective,phase,task_status,drivable,reason,rounds_started,max_rounds,revision,completion_verified,verification_state,pending_approvals,updated_at,created_at}], next_cursor}` | `/notices` 推 `task/changed{session_id,task_status,goal_id,revision}` | `loadTaskOverview` 可退化为单请求；`TaskCenter` 无需改 UI | 否 |
| **TASK-PAUSE-01 / TASK-RESUME-01**（沿用） | 目标暂停/继续 | 仅模型工具 `update_goal`；driver 只驱动 active/needs_repair | 无用户侧 HTTP 暂停/恢复 | `POST /sessions/{id}/goal/pause`、`/goal/resume`，body `{goal_id, revision, note?}` → `{goal}`；冲突 409 `{code,message}` | `task/changed` | 任务详情 paused 出现「继续」、background 出现「暂停」 | 否 |
| **TASK-CANCEL-01**（沿用） | 后台轮次取消 | `/cancel` 只查 `state.runners`，后台轮次返回 `cancelled=false` | 无法取消后台驱动轮次/让 driver 停止续跑 | `POST /sessions/{id}/cancel?scope=turn|driver`（或 `/driver/cancel`）→ `{cancelled, scope, driver_stopped?}` | `agent/turn-end(reason=aborted)` + `task/changed` | 任务中心「停止任务」按 scope 精确提示 | 否 |
| **TASK-RECOVER-01**（沿用） | 恢复提示投影 | `recovery_notes(events)`（`TOOL_OUTCOME_UNKNOWN`/`TOOL_NOT_STARTED`）进程内；`assess_task` 给 `needs_repair` | `GET /sessions/{id}` 未返回 `recovery`，无法逐工具提示「执行结果未知」 | `GET /sessions/{id}` 增 `recovery:{pending_turn, notes:[{tool,tool_call_id,code,arguments}]}` 或独立 `/recovery` | `/notices` → `task/changed` | 对话工具卡与任务详情加「结果未知，需确认后再继续」徽标 | 否 |
| **TASK-SUBAGENT-01**（沿用） | 子代理归属 | `SessionMeta.parent_session`；`task` 工具派生子代理 | 无子会话列表/状态/产物聚合 | `GET /sessions/{id}/subagents` → `{items:[{child_session_id,role,status,started_at,ended_at,summary,artifacts}]}` | `/notices` → `subagent/changed` | 任务详情新增「子代理」分组与跳转子会话 | 否 |
| **NOTICE-BG-01 / JOB-API-01**（沿用） | 后台任务/审批事件 | `JobManager` 仅进程内 `job/started|finished`；`/notices` 只推 `agent/notice{text}`；审批靠轮询 | 非当前会话无法即时得知审批请求与任务状态变化 | `/notices` 增事件 `task/approval-requested{session_id,tool_call_id,tool,danger,reason}`、`job/state{id,name,state,session_id,error?,finished?}`；可选 `GET /jobs?active=1` | 同上（SSE） | 收到即弹审批/刷新对应会话，减少 3–8s 轮询 | 否 |
| ★ **NOTICE-HIST-01** | 通知历史/未读 | 无通知持久化；`/notices` 仅在线推送 | 刷新页面即丢通知记录，无法看「上次之后发生了什么」 | `GET /notices/history?limit=50&since=…` → `{items:[{id,type,text,source,session_id?,reminder_id?,scheduled_for?,fire_count?,fired_at?,at}], unread_count}`；`POST /notices/ack {ids?|before?}` | `/notices` 通知帧带稳定 `id` 与 `at` | `NoticeCenter` 改为读后端历史 + 未读确认，删除「刷新不保留」说明 | 否 |
| ★ **SSE-RESUME-01** | 流断线续传 | SSE 无序号/`Last-Event-ID`；`/notices` 与 `/stream` 均为内存订阅、无重放 | 断线期间事件需靠全量重拉（`GET /sessions/{id}`）收敛，对话流中断不自动续接（有副作用） | `/stream` 与 `/notices` 帧带 `id`（会话事件 `seq` / 通知自增号），支持 `Last-Event-ID`（或 `?after_seq=`）补发 | 同上 | 断线恢复从「全量重同步」升级为增量续传，降低大历史会话开销 | 否 |
| ★ **APPROVAL-PUSH-01** | 审批推送 | 审批请求只存在 `GET /sessions/{id}/approvals`；前端轮询 | 审批到达有延迟、后台会话审批难以及时弹窗 | 见 `NOTICE-BG-01` 的 `task/approval-requested`，并补 `approval/decided{tool_call_id,approved,by,note?}`（含外部/TUI 处理结果） | 同上 | `ApprovalDialog` 可由推送驱动，多端处理结果即时同步 | 否 |
| ★ **APPROVAL-META-01** | 审批元数据 | `ApprovalRequest` 内部含 `must_confirm`（强制逐次人工确认）等字段；`/approvals` 视图未完整暴露；`DangerLevel=read|write|exec|destructive` | 前端无法区分「可本会话全部允许」与「必须逐次确认/不可记忆」的请求，可能展示不适用的批量允许按钮 | `GET /sessions/{id}/approvals` 项增 `must_confirm: boolean`、`rememberable: boolean`（或 `allowed_scopes:('once'|'session')[]`）、`requested_at` | 同上 | `ApprovalDialog` 按 `must_confirm` / `rememberable` 隐藏或禁用「本会话全部允许」 | 否 |
| ★ **SETTINGS-BUDGET-RAW-01** | 设置回显 | `GET /settings` 只回解析后的 `token_guard{enabled,reason,context_window,source,effective_input_budget,output_reserve,…}`，不回原始 `context_window` / `max_output_tokens` / `safety_margin_tokens` 配置值 | 设置页预算输入无法预填当前显式值（留空 = 不修改），用户无法确认当前配置到底是多少 | `GET /settings` 增加 `llm_budget:{context_window:number|null, max_output_tokens:number|null, safety_margin_tokens:number|null}`（与 `token_guard` 并列；`source` 标明来自 env / 文件 / 默认） | 无（PATCH 成功后返回最新视图即可） | `ModelPane` 三个输入以当前值预填，未修改字段不再重复提交 | 否 |
| ★ **EVENT-STREAM-01** | 事件流完整性 | `/stream` 订阅 `_STREAM_EVENTS` 10 类；落盘 19 类中 `goal/change`、`todo/update`、`approval/asked|decided`、`developer/message`、`user/message`、`system/message`、`tool/call|result`、`step/end` 等不在流内 | 目标相位/待办/审批/后台续跑在聊天页需依赖轮询或 `/notices` 触发刷新才能更新；本轮注记只在历史回放（`GET /sessions/{id}.events`）生效 | 将 `goal/change`、`todo/update`、`developer/message`、`approval/asked|decided` 加入 `/stream`（前端渲染为注记/更新 GoalBar，不重复状态机）；或由 `/notices` 推结构化 `session/event{session_id,event}` | 同上 | 聊天页目标条与待办无需刷新即实时变化；后台任务续跑即时可见 | 否 |
| **SCHEDULE-01** | 调度/提醒 | `ReminderScheduler` + `reminder_*` 工具（内部）；通知带 `reminder_id/fire_count/scheduled_for/fired_at/next_due_at` | 无提醒列表/创建/取消 HTTP | `GET /reminders` → `{items:[{id,text,next_due_at,schedule,fire_count,active,session_id?}]}`；`POST /reminders {text, schedule|at, session_id?}`；`DELETE /reminders/{id}` | `/notices` 复用现有提醒字段 | 新增「提醒/计划」管理界面（可与主动服务合并） | 否 |
| **MEMORY-01** | 长期记忆 | 模型侧记忆工具 + 内部存储；无 HTTP | 无记忆查询/编辑/删除/来源查看 | `GET /memories?query=&limit=&cursor=` → `{items:[{id,text,kind,source_session?,created_at,updated_at,score?}]}`；`POST /memories`、`PATCH/DELETE /memories/{id}` | `/notices` → `memory/changed` | 新增「记忆」目的地（列表/搜索/编辑/删除/来源跳转）；未提供前不展示入口 | 否 |
| **EXPERIENCE-01** | 经验沉淀 | 模型侧经验工具 + 内部存储；无 HTTP | 无经验/教训查询与管理 | `GET /experiences?query=&limit=` → `{items:[{id,title,content,tags,session_id?,created_at}]}`；`DELETE/PATCH /experiences/{id}` | `/notices` → `experience/changed` | 新增「经验」页（与记忆共用组件骨架） | 否 |
| **ATTACH-01**（沿用） | 附件/多模态 | `SettingsView.images` 存在；`SendMessage`/`StreamRequest` 仅 `text` | 无上传端点与附件字段 | `POST /sessions/{id}/attachments`（multipart/base64）→ `{attachment_id,name,mime,size}`；`/stream` 支持 `attachments:[id]` | 随 `user/message` 落盘附件元数据 | `Composer` 增加附件按钮与预览条 | 否 |
| **PROACTIVE-01** / **SCHEDULER-ENGINE-01** | 主动服务/调度引擎 | 仅 `workbuddy/ua-2` 内部（未合并，无路由） | 能力尚未进入 `main`，无接口可对齐 | 待 `ua-2` 合并并暴露（建议与 `SCHEDULE-01` / `NOTICE-HIST-01` 统一设计） | 待定 | 合并前不展示入口 | 否（等待后端分支） |

**其他约束记录（不另开编号）**

- `POST /sessions/{id}/goal` 与 `/goal/acceptance` 仅本机回环可调用（403 `LOCAL_LOOPBACK_ONLY`），前端已按该码给出明确说明；运行中返回 409 `session is already running a turn`，GoalEditor 已禁用/提示并在提交时兜底。
- `POST /sessions/{id}/goal`、`/goal/acceptance` 成功响应为 `{goal}`；`GoalEditor` 保存后立即用响应 `goal` 更新界面并从后端重拉一次详情，避免本地臆造。
- 会话事件 `system/message`、`goal/change`（模型 `update_goal` 写操作审计）、`todo/update` 的展示策略目前由前端决定（不逐条渲染为消息，避免噪声）；若后端希望审计记录完整展示，建议在 `goal/change` 载荷中补充 `actor`（`user`/`model`）与 `operation` 枚举文档（当前 `operation` 已含 `round_start`，`GoalChangeData{operation,goal,turn,step}`）。
- 隔离环境联调时后端为 `main` 源码 + `frontend/dist`（`UA_UI_DIR`）；构建产物已含本轮全部改动（`dist/assets/index-CdXkige3.js`、`index-D2gZDx3k.css`）。

---

## 6. 自动化测试结果

命令（在 `frontend/` 下执行）：

| 项 | 命令 | 结果 |
| --- | --- | --- |
| 类型检查 | `npx tsc -b` | 0 error |
| 单元/组件测试 | `npx vitest run` | **11 个测试文件，145 例全部通过**（原 127 例 + 本轮 18 例），耗时约 6.5s（jsdom） |
| Lint | `npx oxlint src tests` | 0 error，24 warning（全部为既有代码的 hooks 建议类规则，如 `set-state-in-effect`，非阻塞；较上期 17 条增加 7 条，来自新增组件中的等价写法） |
| 生产构建 | `npm run build` | 成功；`dist/assets/index-D2gZDx3k.css 113.99 kB`、`dist/assets/index-CdXkige3.js 760.05 kB`；仅既有 chunk >500kB 提示 |

本轮新增 `tests/alignment.test.tsx`（18 例，6 组）：

| 组 | 例数 | 覆盖点 |
| --- | --- | --- |
| client 封装 | 3 | `createGoal` 的 URL、body（`source=user:api`、条件、备注）；`amendGoal` 只带实际给出的字段（CAS 必带）；`skillErrors` → `GET /skills/errors` |
| goal 状态 | 2 | `parseGoal` 保留 `verification` / `acceptance` / `created_by`；`goalPhaseLabel` 的 4 种情形（含 `complete` 未核验 → 「已声明完成（待核验）」） |
| GoalBar | 3 | 无目标 + `onCreate` 显示「设定目标」；无目标且无入口时返回 null（不占行）；`complete` 未核验显示待核验且展开可见验收条件 / 核验来源 / 证据 / 创建者，点击「修改」触发回调 |
| GoalEditor | 5 | `validateDraft` 各分支；`buildConditions` 过滤空行并去 `file_exists.value`；`buildAmendInput` 无变化返回 null / 只带变化字段并保留 CAS；`goalMutationError` 对 403 回环、409 CAS 冲突（触发 `onStale`）、409 运行中给明确文案；组件空目标提交显示 `role=alert` 且不发请求 |
| chat 事件重建 | 3 | `context/trimmed`、`llm/retry`、`approval` asked/decided 配对、driver 轮次注记；仅 asked 时保留等待审批；`noticeHint` 提醒调度字段 |
| TokenGuardCard | 2 | 启用时窗口 / 预算 / 预留 / 压力；未启用时显示原因 |

**Mock 与真实边界**：以上 145 例均为 Vitest + jsdom 下的 Mock 契约测试（mock `api` / `stream` / `fetch`），用于验证解析、校验、交互与渲染逻辑；真实后端联调见第 7 节；生产代码不含任何 Mock 数据或 Mock 回退。

---

## 7. 真实联调结果

### 7.1 本轮隔离后端联调（全新环境，可重复）

- **隔离工作区**：`frontend/e2e/out/align-run2/ws`（`.env`：`UA_LLM_BASE_URL=http://127.0.0.1:9/v1`、`UA_LLM_API_KEY=dummy-test-key`、`UA_LLM_MODEL=dummy-model`、`UA_LLM_PROVIDER=openai_compat`、`UA_TASK_DRIVER=0`、`UA_PERMISSION=ask`；技能样本 `ws/.ua/skills/demo-report/SKILL.md` 与 `ws/.ua/skills/broken/SKILL.md`）。
- **启动方式**（`main` 后端源码 + 本轮构建的 `frontend/dist` 作为 `UA_UI_DIR`，数据全部落在隔离目录，不污染真实后端）：
  ```bash
  PYTHONPATH=src UA_UI_DIR=<repo>/frontend/dist \
    python -c "from universal_agent.platform.configuration.config import Settings; from universal_agent.interfaces.api.app import create_app; import uvicorn; uvicorn.run(create_app(Settings.load(workspace='<repo>/frontend/e2e/out/align-run2/ws')), host='127.0.0.1', port=57801, log_level='warning')"
  ```
  （`Settings.load(workspace=…)` 才会读取隔离目录 `.env`；技能目录固定为 `<ws>/.ua/skills`。）
- **联调脚本**：`frontend/e2e/alignment_smoke.py`（会真实创建会话/目标并修改预算，仅用于隔离后端；支持 `UA_FE_URL` / `UA_E2E_OUT` / `UA_CHROME`）：
  ```bash
  UA_CHROME="C:/Program Files/Google/Chrome/Application/chrome.exe" \
    python frontend/e2e/alignment_smoke.py
  ```
  （Playwright 自带 `chromium_headless_shell-1255` 本机缺失，统一用系统 Chrome；输出目录 `frontend/e2e/out/align/`，已 gitignore。）
- **结果：33 / 33 项检查 PASS，console/page error 0**，`report.json` 记录逐项 `{name, ok, detail}`：
  1. 新建会话并进入对话（URL 带 `session`）；2. 无目标时显示「设定目标」入口；3. 空目标提交给出校验错误；4. 校验失败未写入后端目标；5. 后端已落盘目标（`id=g1`、`objective`、`created_by=user`）；6. 后端已落盘权威验收条件（`file_exists / out-alignment.txt`，`source=user:api`，`version=1`）；7. 目标条显示目标与「进行中」相位；8. 无核验结论时目标条不写「已完成」；9. 展开后可见权威验收条件与核验结论；10. 展开后可见「创建者 用户」；11. 修订后目标 `revision=2`；12. 修订后验收条件 2 条（追加 `file_contains = "done"`）且 `version=2`；13. 修订空目标被前端拦住；14. 取消后未改动后端目标；15. 斜杠命令 `/help` 结果作为注记出现在时间线；16. 通知中心记录到通知（`count=1`，来源「命令」）；17. 通知条目带来源标签；18. 刷新页面后目标从后端恢复；19. 设置页展示 `token_guard` 未启用与原因（`context window unknown`）；20. 保存 `128000` 后 `TokenGuardCard` 已启用且窗口 = 128000；21. 后端 `/settings` 返回 `token_guard.enabled=true, context_window=128000, source=explicit`（`effective_input_budget=119552, output_reserve=2048`）；22. 设置变更（PATCH → `reload_llm`）后目标仍连续（仍为 `revision 2`）；23. 技能清单显示已加载技能 `demo-report`；24. 技能清单显示加载失败的 `broken` 技能与 `frontmatter` 原因；25. 运行信息展示上下文预算（已启用/窗口 128000）；26. 运行信息包含缓存写 / 重试等指标；27. 任务中心列出刚创建的目标；28. 任务详情展示权威验收条件；29. 任务详情区分核验结论（尚无核验结论）；30. 案头鲸 `.fish` 仍在页面中；31. 主题切换按钮仍可用；32. 点击后 `data-theme` 切换；33. 全程无 console/page 错误。

### 7.2 补充：多会话状态隔离（隔离后端 API 实测）

- 新建会话 A、B：对 A 执行 `POST /sessions/{A}/goal`（`max_rounds=3`）→ 200，`goal.id=g1`，`GET /sessions/{A}` 返回 `goal.objective="隔离验证：A 的目标"`、`task={status:'active', drivable:true}`；`GET /sessions/{B}` 返回 `goal=null`、`task={status:'no_goal', drivable:false}`。
- 再对 A 做 CAS 修订（`max_rounds` → 5，`revision` → 2）后重查：A 为 `revision=2, max_rounds=5`，B 仍为 `goal=null, task.status=no_goal`。两会话目标与任务投影互不影响。

### 7.3 补充：SSE 断线重连（真实浏览器断网注入）

- 脚本 `frontend/e2e/out/sse_reconnect_probe.py`（临时探针，位于已 gitignore 的输出目录）：系统 Chrome 打开隔离后端 `/?session=s_20261217T132318_b5063b`，等待首屏建立 `/notices`；Playwright `context.set_offline(True)` 断网 3 秒后恢复；在 25 秒窗口内等到重连成功并出现重同步条：`通知连接已恢复 · 21:24:59 重新同步会话`（`div.resync[role=status]`），`pageerror` 0；截图 `12-sse-reconnect.png`。
- 说明：`onReconnect` 仅在当前有打开会话且非流式输出时显示重同步条（既有逻辑）；无 `Last-Event-ID` 续传，恢复方式为全量重同步（见 `SSE-RESUME-01`）。

### 7.4 旧开发环境回归（确保旧功能无退化）

- 环境：桌面后端 `127.0.0.1:57702`（真实 provider `deepseek-v4.1-flash / opencode-go`）+ Vite 开发服务器 `http://localhost:5199`（`UA_BACKEND=http://127.0.0.1:57702`）。
- 命令：`UA_CHROME="C:/Program Files/Google/Chrome/Application/chrome.exe" python frontend/e2e/real_backend_smoke.py`（只读：不审批、不取消、不修改既有真实会话）。
- 结果：`{"shots":27,"errors":0,"overflow":[],"history_session":"s_20261217T123112_c94a43"}` —— 27 张截图、0 console/page error、0 横向溢出；历史会话回放（`s_20261217T123112_c94a43`，真实 blocked 任务样本）、任务中心、主题、文件抽屉、工作区切换、设置均正常。

### 7.5 任务书重点验收项逐项对照（如实）

| 验收重点 | 结果 | 证据 / 说明 |
| --- | --- | --- |
| 真实后端联调 | ✅ 已验证 | 隔离后端 33/33（7.1）；旧环境 27 图回归（7.4） |
| 页面刷新恢复 | ✅ 已验证 | 联调第 18 项：`page.reload` 后目标从后端恢复（`revision=2` 等一致） |
| 多会话状态隔离 | ✅ 已验证 | 7.2 API 实测（A 有目标/active，B 无目标/no_goal，修订 A 不影响 B）；前端按 `session_id` 绑定流与详情 |
| 后台任务持续执行 | ⚠️ 本轮未端到端实测（环境受限） | 隔离环境 `UA_TASK_DRIVER=0` 且 LLM 指向不可达回环地址，无法产生真实轮次；**既有依据**：上一阶段真实后端样本由 `PersistentTaskDriver` 实际推进 1 轮、因审批 300s 超时自动置 `blocked`（`rounds_started=1, revision=3`，前端任务中心正确展示）；前端对本轮新增的 `driver` 轮次 / 续跑指令注记有单测覆盖。该验收项需在有可用 LLM 的隔离/测试环境补做（见第 10 节） |
| SSE 断线恢复 | ✅ 已验证（页面级） | 7.3 断网注入后重连并提示重同步；`useNotices` 退避/离线等待有单测。限制：无增量续传（`SSE-RESUME-01`）；对话流中断不自动重发（设计上避免重复副作用），以重拉详情收敛 |
| 审批与权限一致性 | ⚠️ 部分已验证 | 权限 4 档随消息发送（`ask/allow/readonly/deny`，后端 `narrow_permission` 只可更严）、审批弹窗/轮询/决定回传、审批超时→拦截→blocked 由旧真实样本与既有单测/组件测覆盖；本轮隔离环境无 LLM 工具调用，**未**触发新的实时审批流；`must_confirm` 展示待 `APPROVAL-META-01` |
| 已完成和待核验状态区分 | ✅ 已验证 | 单测（`complete` 未核验 → 「已声明完成（待核验）」；展开核验结论/证据）+ 联调第 8/9/29 项（无核验结论不写「已完成」，任务详情区分「尚无核验结论」）；`verified` 完整态需后端真实核验样本，本轮未构造 |
| 模型切换后任务连续 | ⚠️ 部分已验证 | 本轮联调验证的是设置变更触发 `rt.reload_llm` 后目标保持连续（`revision 2` 不变）；隔离环境模型为 dummy，**未**做真实 provider 间切换；旧开发环境 `real_backend_smoke` 使用真实 provider 读取/展示正常，但为避免改动用户真实 `.env`，未对其执行模型切换 PATCH |
| 旧有前端功能无退化 | ✅ 已验证 | 原 127 例单测全部仍通过（合计 145）；旧环境 27 图 0 error 0 overflow；阿墨 `.fish`、主题切换、任务中心、检视面板、文件抽屉在联调中均 PASS |

---

## 8. 关键页面截图

位置：`frontend/e2e/out/align/`（**本地证据目录，已 gitignore，不入库**；可由 `alignment_smoke.py` + 断网探针复现；同目录 `report.json` 为逐项断言结果）。共 13 张（脚本 12 张 + 断网重连 1 张）：

| 文件 | 内容 | 对应验证 |
| --- | --- | --- |
| `01-chat-empty-goal.png` | 新建会话初始态：对话区空态 + 目标条「设定目标」入口 | 入口存在（联调 #2） |
| `02-goal-editor-create.png` | 「设定目标」弹窗：空目标提交后的校验错误、目标内容/轮次上限/验收条件行（类型+路径+删除）/添加条件/备注 | 表单校验与拦截（#3/#4）；已人工目检布局正常 |
| `03-chat-goal-created.png` | 创建成功后的对话页：目标条显示目标、进行中标签、「修改」与展开按钮 | 后端落盘与展示（#5–#8） |
| `04-chat-goal-expanded.png` | 目标条展开：权威验收条件（`file_exists out-alignment.txt`，`user:api · v1`，备注）、核验结论（尚无核验结论）、修订 1 / 创建者 用户；右侧检视面板同步展示验收条件 | 验收/核验详情（#9/#10）；已人工目检 |
| `05-goal-editor-amend.png` | 「修改目标」弹窗：预填当前目标/轮次/条件，追加第二条 `file_contains` 与备注 | CAS 修订界面（#11/#12） |
| `06-notice-center.png` | 通知中心弹层：`/help` 命令结果的通知条目、来源标签「命令」、时间、清空按钮与「刷新页面后不保留历史」说明 | 通知中心（#15–#17） |
| `07-chat-after-reload.png` | 刷新页面后的对话页：目标从后端恢复为 `revision 2`（两条验收条件） | 页面刷新恢复（#18） |
| `08-settings-token-guard-before.png` | 设置 › 模型：新增 3 个预算输入（上下文窗口/输出预留/安全余量），`TokenGuardCard` 未启用 + `context window unknown` 原因 | 预算未启用状态（#19） |
| `09-settings-token-guard-after.png` | 填 128000 保存后：`TokenGuardCard` 已启用 `explicit`，窗口 128000、输入预算 119552、输出预留 2048 | 预算生效（#20/#21）；已人工目检 |
| `09b-settings-skill-errors.png` | 设置 › 高级：技能清单顶部 `card--warn`「技能加载失败（已跳过）」+ 错误原因 + 路径，以及正常技能 `demo-report` | 技能错误（#23/#24） |
| `10-inspector-runtime.png` | 右侧检视面板 › 运行信息：模型/工作区/轮次、步骤与工具（含 `条回复`）、审批/重试（含模型重试）、Token 用量（含缓存写）、上下文预算（启用/窗口 128000） | 运行信息扩展（#25/#26） |
| `11-task-center.png` | 任务中心：刚创建的目标卡片；右侧任务详情含目标、轮次、权威验收条件（2 条）、核验结论「尚无核验结论」 | 任务中心（#27–#29） |
| `12-sse-reconnect.png` | 断网恢复后对话页顶部重同步条「通知连接已恢复 · 21:24:59 重新同步会话」 | SSE 断线重连（7.3） |

说明：`02` / `04` / `09` 三张已用图像查看工具人工目检（编辑框、验收条件行、添加按钮、展开区、设置输入与卡片均布局正常无重叠）；其余截图由 Playwright DOM 断言 + 截图成功生成共同佐证，未逐张人工目检。

---

## 9. 遗留问题与风险

1. **通知中心不持久**：`NoticeCenter` 仅保存本次打开页面期间的通知（内存上限 50 条），刷新即失、无跨标签未读；依赖 `NOTICE-HIST-01`。界面已如实提示，不冒充历史记录。
2. **预算输入无法预填**：`GET /settings` 只回 `token_guard` 解析结果，前端预算输入留空即「不修改」；用户若想看当前显式配置值只能看 `TokenGuardCard` 的窗口/预算展示（`max_output_tokens`、`safety_margin_tokens` 原始值不可见）→ `SETTINGS-BUDGET-RAW-01`。
3. **目标暂停/恢复无用户入口**：`paused` / `background` 只能说明现状；恢复/暂停仅模型工具可达。任务详情现有提示文案为「后端当前未提供前端『继续/恢复』接口」，表述略旧（更准确应为「尚未提供用户侧接口」），依赖 `TASK-PAUSE-01/RESUME-01`；无目标级取消（清理由 `/goal clear` 斜杠命令完成）。
4. **后台任务 / 审批实时性**：一轮闭环里后台轮次、`goal/change`、`approval/asked` 等需要靠轮询（任务中心 8s、审批 3s）或 `/notices` 触发刷新收敛，而非事件流实时推送（`EVENT-STREAM-01`、`APPROVAL-PUSH-01`）；后台轮次取消无效（`TASK-CANCEL-01`）。
5. **恢复提示不完整**：`TOOL_OUTCOME_UNKNOWN` / `TOOL_NOT_STARTED` 未投影到前端，工具卡无法逐条提示「结果未知」；`needs_repair` 仅任务级展示（`TASK-RECOVER-01`）。
6. **审批弹窗未区分强制确认**：`must_confirm` / 可否「本会话全部允许」未暴露，当前统一提供三按钮（`APPROVAL-META-01`）；在极端策略下可能与后端裁决不一致（后端仍会拒绝非法批量允许，但前端按钮语义不精确）。
7. **隔离环境验证边界**：本轮 33 项联调均在 `UA_TASK_DRIVER=0` + dummy LLM（不可达）下完成，覆盖目标用户入口、验收/核验展示、刷新恢复、预算、技能错误、通知、任务中心与检视面板；**未**在本轮环境端到端复跑：真实模型多轮工具调用、实时审批、后台驱动器续跑、真实 provider 切换后的任务连续。这些依赖第 7.5 节所列既有样本/单测；建议下一阶段搭一个本地假 OpenAI 兼容服务（返回固定 tool_calls）用于隔离端到端，不再依赖真实密钥。
8. **部分后端能力仍不可见**：Memory / Experience / Scheduler 仅有模型工具与内部存储；SubAgent 仅 `parent_session` 字段；附件无接口；`ua-2` 的调度引擎/主动认知/Context 2.0/`/control/stop` 未合并进 `main` → 分别记为 API_GAP / NOT_READY，前端不放假入口。
9. **工程债务**：`App.tsx` 增至 1029 行（建议拆 hooks）；`oxlint` 24 条 warning（既有 `set-state-in-effect` 类，新增组件沿用）；主 chunk 760 kB（既有 >500kB 提示，非本轮引入的新增问题，但体积随功能增长）；`GoalEditor` 为弹窗式表单，窄屏（≤720px）条件行改为换行布局，已在 CSS 处理但未做手机截图目检。
10. **测试覆盖缺口**：`tests/app.test.tsx` 尚未加入「无目标 → 设定目标 → 保存后 GoalBar 更新」「通知中心红点/清空」的集成用例（目前由 `alignment.test.tsx` 组件级 + 真实联调覆盖）；`real_backend_smoke.py` 为只读脚本，对新功能的覆盖以 `alignment_smoke.py` 为准。

---

## 10. 下一阶段建议

1. **优先与后端对齐第 5 节的 API**（按对用户体验的收益排序）：
   - P0（任务闭环）：`TASK-LIST-01`、`TASK-PAUSE-01/RESUME-01`、`TASK-CANCEL-01`、`TASK-RECOVER-01`、`EVENT-STREAM-01`。
   - P1（通知与审批）：`NOTICE-HIST-01`、`APPROVAL-PUSH-01`、`APPROVAL-META-01`、`NOTICE-BG-01`、`SSE-RESUME-01`、`SETTINGS-BUDGET-RAW-01`。
   - P2（新目的地）：`MEMORY-01`、`EXPERIENCE-01`、`SCHEDULE-01`、`TASK-SUBAGENT-01`、`ATTACH-01`。
2. **后端 `ua-2` 合并评审边界**：合并前确认其内部能力（调度引擎、主动认知、Context 2.0、事件服务、`/control/stop`）是否需要在 `main` 暴露 HTTP；前端本轮不依赖未合并代码，后续接入只需按契约扩展 `core/api/client.ts` 与对应 feature。
3. **建立可重复的真实端到端环境**：隔离后端 + 本地假 OpenAI 兼容服务（可编排 tool_calls / 多轮 / 审批 / 超时），把「后台任务续跑 → 审批 → 工具执行 → 验收条件核验 → verified」「真实模型切换」「多会话并发 SSE」纳入自动化 E2E；同时补「断流后重连」「审批超时」的注入脚本。
4. **前端工程整理**：从 `App.tsx` 抽 `useGoalEditor` / `useNoticeLog` / `useApprovals` / `useSessionStream`；`GoalBar` 与 `TaskDetail` 共用验收条件/核验渲染子组件；`TaskCenter` paused 文案更新为「用户侧暂停/恢复接口尚未提供」；`ApprovalDialog` 待 `must_confirm` 可用后按字段显隐；工具卡待 `TASK-RECOVER-01` 后加「结果未知」警示。
5. **体验与可访问性收尾**：`GoalEditor` 焦点管理与 Escape 关闭、表单错误 `aria-describedby`；通知中心键盘导航与 `aria-expanded`；手机宽度下 GoalEditor / NoticeCenter 截图巡检；专业主题下新组件（GoalBar 展开区、TokenGuardCard）的令牌核对。
6. **回归机制**：后续每个阶段保持「原 145 例单测 + `alignment_smoke.py` 33 项 + `real_backend_smoke.py` 27 图」三件套作为合并前门禁；新增功能先补 `alignment.test.tsx` 同类契约测试，再补联调步骤。

---

> 交付完成。本轮所有代码与测试均在 `fe/agent-c-backend-alignment` 分支，未合并 `main`，未触碰后端业务源码与他人未提交改动；等待独立审阅与合并授权。
