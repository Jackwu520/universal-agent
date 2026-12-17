# UniversalAgent 前端 · FE-03 增量对齐与真实执行闭环验收 报告

> 交付角色：Agent C（前端主开发）
> 交付范围：在 FE-00/01/02 与 FE-Backend-Alignment 基础上做增量对齐、缺陷修复与真实端到端验收；**未修改后端业务源码、未合并 `main`、未触碰他人未提交成果**
> 开发分支：`fe/agent-c-fe03`（基于 `fe/agent-c-backend-alignment` 的 `2ef8d69`，独立 Worktree）
> 交付日期：2026-12-17 · 状态：已完成，等待独立审阅及合并授权
> 证据目录（本机 gitignore，不随提交入库）：`frontend/e2e/out/fe03-final/`（最终全量 E2E）、`fe03-e-align2/`（对齐回归 + UI 回归 + SSE 探针）、`fe03-regress/`（API 回归）

---

## 1. 最新 Git 基线及提交记录

### 1.1 仓库、分支与 Worktree

| 项 | 值 |
| --- | --- |
| 主仓库工作区 | `E:/industry-agent`；无 remote，一切提交仅在本地 |
| `main`（本地，未变） | `27d48d22bf827701f335ef9ca108aeee7e82d684`（2026-12-15 `merge: 合并 UA-1 最终候选版本…`） |
| 上一阶段前端分支 `fe/agent-c-backend-alignment` | `2ef8d6999fbeeb8a4aa0e16b2134eb84b5a8991c`（Worktree `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/main-0bff66d5`） |
| 本阶段分支 `fe/agent-c-fe03`（独立 Worktree） | `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/fe-03`，基于 `2ef8d69`，**未合并 `main`** |
| 后端开发分支 `workbuddy/ua-2`（仅核对，未合并/未改动） | `d89193abbad851b7be41b426d8535f840cba115b`（`main..` 共 **23 个提交**，总差异 `81 files +27061/−695`，其中 `-- src` 为 `52 files +14373/−666`） |
| 同指 `ua-2` 的分支 | `workbuddy/ua-2-heartbeat` 同 `d89193a`；`workbuddy/ua-2-repair` `c978a3c` 为其祖先进化链 |
| 其它后端分支核对 | `workbuddy/main-21262f13`、`main-5d5c6732`、`main-87e23457`、`main-eab8bc7f`、`memory-final`、`cognition-c1/c2`、`eng-eff`、`task/task-006|007`、`chore/root-relayout` 等 tip 均已被 `main` 包含（`git merge-base --is-ancestor` 逐一确认）；**当前唯一未合并后端开发分支 = `workbuddy/ua-2`** |
| 刻意保留的他人未提交成果 | `main-0bff66d5` 工作区 `M src/universal_agent/interfaces/cli/cli.py`、`?? src/universal_agent/interfaces/cli/tui.py`：**未修改、未暂存、未提交** |

### 1.2 增量与成果保留核对

- 前端分支 `fe/agent-c-fe03` 的父链完整包含上一阶段全部有效成果：`9013e7b`（FE-00 基线保护）→ `0d1dd11`（分层架构/设计系统/任务中心）→ `580657b`（127 例 Vitest + 真实后端冒烟）→ `3fb14c1`（FE-00_02 交付报告）→ `77d4ff1`（后端对齐功能）→ `6577583`（对齐 18 例 + `alignment_smoke.py`）→ `2ef8d69`（对齐报告）。
- 本阶段未 `git reset --hard`、未 `git clean`、未改写历史；新提交均为增量。

### 1.3 本阶段提交记录（分支 `fe/agent-c-fe03`）

| 提交 | 提交信息 | 范围与规模 |
| --- | --- | --- |
| `7815b6b` | `feat(fe): FE-03 核验结论统一推导与强制逐次确认门控` | 9 文件（`frontend/src/**`），+267 / −47（含新文件 `core/state/approval.ts`） |
| `e92362c` | `test(fe): FE-03 核验/审批单测与真实后端端到端验收脚本` | 5 文件（`frontend/tests/**` + `frontend/e2e/fe03_*.py`），新增 1874 行左右（含 `fe03_e2e.py` 1393 行） |
| 本报告所在提交 | `docs(fe): FE_03_INCREMENTAL_ALIGNMENT_REPORT.md（12 节：基线/增量/能力矩阵/四项真实 E2E/18 项缺口/后端待实施）` | 1 文件，仅 `development_plan/FE_03_INCREMENTAL_ALIGNMENT_REPORT.md` |

分支相对 `main`：`27d48d2` → 上一阶段 7 个提交 → `7815b6b` → `e92362c` → 本报告提交（共 9 个提交）。

---

## 2. 相对于上一阶段的后端增量

### 2.1 事实结论

- **`main` 仍为 `27d48d2`，自上一阶段（`2ef8d69` 交付时）无任何新提交**；因此「已合并 main 的能力」与上一阶段报告完全一致（36 条 `@api.*` 路由 + SPA 静态托管 + `/api/home/*` 等）。
- **唯一仍停留在开发分支的后端增量 = `workbuddy/ua-2`（23 提交，未合并）**。内部能力已实现，但**运行时前端（来源 `main` 源码）拿不到这些能力**，故能力矩阵中统一记为 `NOT_READY`，不为未合并能力建虚假入口。

### 2.2 `workbuddy/ua-2` 相对 `main` 的增量清单（源码核对）

| 类别 | 新增 / 变化 | 说明 |
| --- | --- | --- |
| HTTP 路由 | **仅新增 1 条**：`POST /control/stop`（`interfaces/api/app.py`） | 需 `create_app(control_token=…, request_stop=…)` 显式注入才注册；需回环 + header `x-ua-control-token`，否则 403 `CONTROL_TOKEN_INVALID`；成功 `{"status":"stopping"}` |
| 独立后端入口 | `interfaces/api/server.py`（新，679 行） | `app_home()/resource_root()/bootstrap_env()/bind_local()/start_server()`、`ui-port`/`backend.json`；支持 `UA_HOME/UA_DATA_DIR/UA_SKILLS_DIR/UA_MEMORY_FILE/UA_MCP_SERVERS_FILE/UA_UI_DIR` |
| 桌面端 | `interfaces/desktop/desktop.py` 重构（522 行变动） | 单写者/后端探测（`probe_backend`）等；非 HTTP 路由 |
| 会话事件与控制面 | `agent/context/session/task_memory.py` | `task/memory`、`task/lifecycle` 控制面事件（任务工作记忆/生命周期） |
| Context 2.0 | `agent/context/builder/task_state.py`、`retrieval/hybrid.py`、`builder/{builder,compact}.py`、`session/{events,log}.py`、`experience/{origin,prompt,watch}.py` | 任务状态态、混合回查、预算/降级摘要、经验投递；配置 `context_2_0`（默认开）、`context_dynamic`、`context_recall`、`task_state_core_chars=800`、`task_state_dynamic_chars=1200`、`conservative_window_tokens=8192`、`lightweight_task_ttl_turns` |
| Proactive Engine | `agent/runtime/proactive/{contracts,model,queries,service,store}.py`、`platform/bootstrap/proactive_wiring.py`、`security/policy/proactive.py` | `DecisionKind IGNORE/NOTIFY/ASK/EXECUTE`、`Priority P0..P3`、`decisions.json/state.json`、`UA_PROACTIVE_LLM_*`、`ProactiveAuthorizer`、`UA_PROACTIVE_AUTHORIZED_REFS` |
| 事件 / 调度 | `platform/events/{contracts,service,store}.py`、`platform/infrastructure/scheduler/{contracts,engine,reminders,store}.py` | `ExternalEvent`/`TriggerRule` → PENDING `TriggerRecord`；`ScheduleKind REMINDER/TASK/HEARTBEAT`；`EVENT_NOTICE="agent/notice"` |
| 新工具 | `tools/definitions/{task_memory,tool_discovery}.py` | `task_recall` / `task_note` / `tool_search` / `tool_load`（仅 `ua-2` 分支） |
| 生命周期 | `app.py` lifespan、`platform/bootstrap/lifecycle.py`、`begin_shutdown()` | `LifecycleState.STOPPED/FAILED → rt.reset_lifecycle()`；driver 注册到 `ServicePhase.TASK_EXECUTION` |
| 共享工具/世界 | `extensions/capabilities/tools/definitions/{files,goal,shell,task,todo}.py`、`extensions/worlds/home/events.py` | 主要为适配 Context 2.0 / 事件 / 工具发现；无新增 HTTP 能力 |
| 测试 | 新增 26 个测试文件（分支内） | 仅分支内测试，未进 `main` |

### 2.3 对前端的影响判断

- **增量功能接入**：以上能力均**未进入运行时**（`main`），且缺少前端可消费的 HTTP 契约，故 FE-03 **不伪造入口、不重复实现**；全部登记在第 4 节矩阵 `NOT_READY` 与第 11 节后端待实施/合并决策中。
- **已合并 `main` 的能力**：上一阶段已验证充分的（对话/会话/任务中心/目标/审批/设置/工作区/主题等）在本轮以回归为主，并在第 5 节以真实 LLM 端到端补齐此前仅 Mock/源码检查的闭环证据。
- **`main` 上本轮暴露的前端相关后端契约缺口**（详见第 6/7 节）：`/approvals` 不返回 `must_confirm`；运行中会话 `GET /sessions/{id}` 不返回内存中的未落盘事件；`/stream` 断连即取消 turn 并清空待审批；前台（driver=0）轮次的实时核验结论不落盘；`POST /goal/acceptance` 修订 `complete` 目标后不重设相位也不自动重跑。

---

## 3. 前端新增功能与修复内容

> 原则不变：所有状态、权限裁决、核验结论、任务相位完全来自后端真实字段/事件；前端只做契约解析、统一推导与门控，不复制后端状态机。本轮前端改动 9 个文件（`7815b6b`），另新增测试与 E2E 脚本（`e92362c`）。

### 3.1 核验结论统一推导（修复「模型声明完成被展示为完成」风险）

- `core/state/goal.ts`
  - 新增 `EffectiveVerificationState = 'verified' | 'unverified' | 'pending' | 'declared' | 'none'`、`VERIFICATION_LABEL`、`VerificationSummary`、`verificationSummary(goal, task?)`：**统一合并落盘的 `goal.verification` 与实时 `task` 投影**；当 `task.status === 'complete' && task.completion_verified !== true` 时一律归为 `unverified`，原因取 `task.reason`（回退「完成声明尚未通过核验」），不再因落盘 `declared` 或空 `verification` 而把模型声明展示为已完成。
  - 新增 `verificationSourceLabel`（`program` → 程序核验、`manual` → 人工确认、未确认来源）；`goalPhaseLabel(goal, task?)` 区分「已完成（已核验）」「已声明完成（未通过核验）」「进行中/已暂停/已阻塞」等。
- `GoalBar.tsx`：新增 `task?` prop，阶段文案、核验段（verified/程序核验/结论/原因/证据/实时核验提示）与 Objective/验收条件/轮次统一由 `verificationSummary` 推导；`App.tsx` 传入 `<GoalBar task={taskProjection}>`。
- `features/tasks/taskModel.ts`：`TaskView.verification`；`deriveTaskStatus`：`complete → completion_verified === true ? 'verified' : 'unverified'`；`buildTaskView` 使用同一 `verificationSummary`；`canConfirm` / `reason` 与 GoalBar 同源。
- `TaskCenter.tsx`、`InspectorPanel.tsx`：任务详情 / 检视面板采用同一核验结论、来源与证据展示；避免三处口径不一致。

### 3.2 强制逐次确认（`must_confirm`）门控与审批元信息补齐

- `core/contracts/types.ts`：`ApprovalRequest.must_confirm?: boolean`。
- `core/state/approval.ts`（新，39 行）：`approvalMetaFromEvents(events)` 从会话落盘事件 `approval/asked` 提取 `{must_confirm, reason, tool, danger}`（同一 `call_id` 以最后一条为准，未知不臆造）；`enrichApprovals(pending, meta)` 将元信息合并到 `/approvals` 轮询结果。
- `features/chat/ApprovalDialog.tsx`：`must_confirm === true` 时显示 `role="note"`「必须逐次确认」说明、隐藏「本会话全部允许」按钮、允许按钮只触发单次允许 `onDecide(true, false)`；未提供该字段时行为与旧版一致（保留「本会话全部允许」）。
- `app/App.tsx`：
  - 审批轮询 `enrichApprovals` 合并终态事件元信息；`openSession` 时重置 `approvalMetaRef`；审批轮询在补齐事件时仅对 **`must_confirm === false`** 的请求在 `allow` 档位自动批准 → 全自动档位下 `must_confirm` 请求绝不自动放行（安全底线由代码 + E2E 双重验证）。
  - `decide`：仅非 `must_confirm` 且用户点击「本会话全部允许」时才 `setPermission('allow')` 并将 note 记为 `allowed for session`；强制逐次确认请求不写入本会话权限。

### 3.3 测试与联调资产（`e92362c`）

- `frontend/tests/fe03.test.tsx`（新，223 行 / **12 例**）：`approvalMetaFromEvents/enrichApprovals`（只读 asked 提取、同 call 末条为准、未知不臆造）；`ApprovalDialog must_confirm`（`role="note"`「必须逐次确认」、无「本会话全部允许」、单次允许 `onDecide(true,false)`；缺省时保留旧行为）；核验结论统一推导（实时投影 verified → live；complete 未核验 → unverified；落盘 unverified 原因保留；declared 无投影 → 待核验）；`taskModel`（verified 不可人工确认；`completion_verified=false` → unverified/canConfirm/原因）；`GoalBar`（投影 verified → 「已完成（已核验）」+ 实时核验；投影 unverified → 「已声明完成（未通过核验）」）。
- `frontend/e2e/fe03_llm_proxy.py`（新，164 行）：本地观测代理 `127.0.0.1:57899`，原样转发上游真实 LLM、不缓存不改写，逐次追加 `{ts, method, path, model, stream, tools, messages, upstream_status, duration_ms, bytes, error?}` 到 jsonl；用于证明「真实模型调用、切换后调用的模型名」。
- `frontend/e2e/fe03_backend_launch.py`（新，55 行）：按指定 `--src`（默认 `E:/industry-agent/src`）+ 隔离 `--ws` + `--ui-dir` 启动真实 `main` 后端（`Settings.load(workspace=ws)`，`UA_WORKSPACES=ws`，`UA_UI_DIR=…`），不读取用户正式配置数据目录。
- `frontend/e2e/fe03_e2e.py`（新，1393 行）：四个核心 E2E 验收自动化（见第 5 节），输出 `report.json`、20 张截图、各后端日志、`llm-proxy.jsonl`、隔离 ws；失败项与 `blocked` 分开记录。

### 3.4 本阶段发现并记录的后端缺陷（不属于前端可修范围，详第 7 节）

1. 前台（`UA_TASK_DRIVER=0`）轮次结束后程序核验只在 `task` 投影实时返回，不落盘 `goal.verification`（E2E-04 实测 `task.completion_verified=true` 时 `goal.verification.state=declared`）。
2. 运行中会话 `GET /sessions/{id}` 读取磁盘日志：待审批期间 `approval/asked` 尚未落盘，事件里查不到；叠加 `/approvals` 无 `must_confirm` → 待审批瞬间前端无法知道强制确认标记。
3. `/stream` 断连即取消进行中的 turn（`queue.empty() and is_disconnected() → task.cancel()`），清空待审批；页面刷新后无法恢复待审批。
4. `POST /sessions/{id}/goal/acceptance` 修订 `complete` 目标：`verification` 被作废清空、`revision+1`，但 `phase` 仍为 `complete`、`drivable=false`，driver 不重跑、无重新核验入口；对非 `complete` 目标 `POST /goal/confirm` 先返回 400 而非 409 `{code}`。

---

## 4. 更新后的完整能力矩阵（32 行，对照上一阶段）

状态口径：`FULL` 已接通且本轮真实运行验证 / `PARTIAL` 部分接通或验证不完整 / `API_GAP` 后端缺接口 / `BLOCKED` 环境或依赖阻塞 / `INTERNAL` 内部机制无需入口 / `NOT_READY` 后端未进入 `main`。
「验证」列：`E2E`=本轮真实 LLM 端到端（`fe03-final`）；`对齐`=隔离后端 `alignment_smoke.py`（33/33）；`回归`=`real_backend_smoke.py`（27 图）+ 单测；`单测`=Vitest 157 例；`API`=隔离 API 回归（多会话/重启/防重 10/10）；`代码`=源码核对。

| # | 领域 / 能力 | 后端实现（`main@27d48d2`，除注明外） | 前端承接 | 状态 | 本轮验证 |
| --- | --- | --- | --- | --- | --- |
| 1 | **Agent Loop**：对话、流式输出、工具调用展示、过程折叠、停止/插话/追加指令 | `/messages`、`/stream`（10 类事件）、`/cancel`、`/steer`、`/inject`、`agent_loop/loop.py` | `core/api/stream.ts`、`core/state/chat.ts`、`ProcessBlock`、`ToolCard`、`Composer` | FULL | E2E-01/03/04 + 单测 + 回归 |
| 2 | **Session**：列表/新建/重命名/删除/URL 恢复/多标签同步/搜索/详情 | `/sessions`、`/sessions/{id}` GET/PATCH/DELETE、`/status` | `Sidebar`、`urlState`、`App.tsx` | FULL | API（隔离）+ 对齐（刷新恢复）+ E2E 重开页面 |
| 3a | **Task/Goal 用户创建与验收条件修订** | `POST /sessions/{id}/goal`、`/goal/acceptance`（CAS） | `client.createGoal/amendGoal`、`GoalEditor`、`GoalBar` | FULL | 对齐（创建/修订 rev 1→2）+ E2E-03（补设条件 CAS 4→5） |
| 3b | **Task/Goal 投影与人工确认** | `GET /sessions/{id}.task/goal/todos`、`POST /goal/confirm`（CAS，409 码） | `TaskCenter`、`taskService`、`taskModel`、`GoalBar`（本轮统一核验推导） | **FULL（本轮补齐真实 E2E）** | E2E-03（unverified→manual verified→重复 409）+ E2E-01 + E2E-04 |
| 3c | **Todo 计划** | `todo/update` 事件、`todos` | 时间线工具卡 + Inspector TaskTab | FULL | E2E-04（跨轮保留并完成）+ 单测 |
| 3d | **目标暂停/继续（用户侧）** | 仅模型工具 `update_goal`；driver 只驱动 `active/needs_repair` | 任务详情 `paused/background` 如实说明，不放假按钮 | API_GAP（TASK-PAUSE-01 / TASK-RESUME-01） | 代码 |
| 3e | **跨会话任务聚合列表** | 无 `GET /tasks`；逐会话投影 | `taskService.loadTaskOverview` 组合最近 24 会话（并发 4） | PARTIAL（TASK-LIST-01） | 对齐（任务中心列出/详情）+ 单测 |
| 3f | **后台驱动轮次取消** | `/cancel` 只查前台 `state.runners`；`PersistentTaskDriver` 在 `platform/bootstrap/persistent.py` 独立跑，不登记 | 任务中心「停止任务」按回执提示 | API_GAP（TASK-CANCEL-01） | 代码 |
| 4 | **Persistent（后台持续驱动）** | `PersistentTaskDriver`：`goal/change(round_start)` → developer 续跑指令（`source=driver, task_id`）→ 后台轮次（`background=True`，无人值守守卫）→ 续轮/完成/阻塞；`/notices` | 注记（后台任务自动续跑/续跑指令）、任务中心 `background`、`goal/change` 轮次投影、E2E-01 全套 | **FULL（本轮补齐真实后台续跑 E2E）**；可观测缺口见 7 节 | E2E-01（关页→driver 续跑→完成并核验→重开恢复）+ E2E-02b（后台守卫） |
| 5 | **Recovery**：中断待恢复、断流保护 | `assess_task → needs_repair`；`recovery_notes(events)` 仅进程内；无投影字段 | 任务详情「中断待恢复」；流结束未见 `turn-end` 重同步 | PARTIAL（TASK-RECOVER-01） | 代码 + 单测 |
| 6 | **Context / Compaction / 预算** | 会话事件 `compaction`/`context/trimmed`；`token_guard`；`PATCH /settings` 先试装校验再写 `.env` + `reload_llm` | 压缩/裁剪注记、`TokenGuardCard`、设置 3 个预算输入、Inspector 上下文预算 | FULL（`main` 口径） | 对齐（未启用→128000→预算 119552/预留 2048）+ 单测 |
| 7 | **Memory** | 仅模型侧工具 + 内部存储；无 HTTP | 未做界面 | API_GAP（MEMORY-01） | 代码 |
| 8 | **Experience** | 仅模型侧经验沉淀；无 HTTP | 未做界面 | API_GAP（EXPERIENCE-01） | 代码 |
| 9 | **Model / Provider / 设置** | `GET/PATCH /settings`、预算、`reload_llm` | `SettingsDialog` ModelPane、`TokenGuardCard` | FULL（原始预算回显缺口 `SETTINGS-BUDGET-RAW-01`） | E2E-04 真实 PATCH 切换模型 A→B + 对齐 |
| 10 | **Permission / Approval** | `PermissionMode=ask|allow|readonly|deny`、`narrow_permission`、`SendMessage.permission`、`/approvals` + 决策、`unattended_exec_guard`（`must_confirm=True`） | `PermissionPicker`、`ApprovalDialog`（本轮 must_confirm 门控）、审批轮询 + 终态事件元信息补齐 | **FULL（主流程）**；两项子项 `BLOCKED`：刷新后待审批恢复、待审批瞬间 must_confirm 展示（后端缺口，见 7 节） | E2E-02/02b（允许/拒绝/8s 超时/只读/收窄/后台守卫逐次确认）+ 单测 |
| 11 | **Completion Verification** | `Goal.verification`、`Goal.acceptance`（`file_exists/file_equals/file_contains`）、`verify_completion`、confirm CAS | 本轮 `verificationSummary` 统一三处 UI；GoalBar/TaskCenter/Inspector 展示条件/来源/证据/原因 | **FULL（本轮补齐真实程序核验与人工确认 E2E）**；前台轮次核验不落盘见 7 节 | E2E-03（3 通过 + 4 未通过 + 2 冲突 + 人工确认 + UI 一致性） |
| 12 | **SubAgent** | `SessionMeta.parent_session`；`task` 工具派生子代理；无 HTTP 聚合 | 未做子会话导航 | API_GAP（TASK-SUBAGENT-01） | 代码 |
| 13 | **Scheduler / 提醒** | `ReminderScheduler` + `reminder_*` 工具；通知负载含提醒字段；无 HTTP CRUD | `noticeHint` 展示提醒来源/计划/次数/下次 | API_GAP（SCHEDULE-01） | 单测 + 代码 |
| 14 | **Proactive（主动服务）** | 仅在 `workbuddy/ua-2`（未合并、无路由） | 未做界面 | NOT_READY | 源码 diff |
| 15 | **Notification**（`/notices` + 通知中心） | `GET /notices`（SSE `agent/notice` 5s keepalive）；无历史/未读接口 | `useNotices` 退避重连 + `NoticeCenter` 页内日志/未读/清空 | PARTIAL（NOTICE-HIST-01；结构化事件见 NOTICE-BG-01） | 对齐（`/help` 通知入中心）+ 单测 |
| 16 | **Tools / Skills / MCP** | `/tools`、`/skills`、`/skills/errors`、`/worlds` MCP 组 | 设置›能力开关、技能加载失败 `card--warn` | FULL | 对齐（`broken` + `demo-report` 同时展示）+ 单测 |
| 17 | **Workspace** | `/workspaces`、`/workspace/switch`、`/workspace/tree`、`/workspace/file` | `WorkspaceSwitcher`、`FileDrawer`、任务产物 | FULL | 回归（页面/检视面板）+ 单测（切换流程） |
| 18 | **World** | `GET /worlds`、`POST /worlds/{name}` | 设置›能力 CapsPane | FULL | 单测 + 代码 |
| 19 | **Usage** | `GET /usage`、运行事件 usage | `QuotaCard`、`UsagePane`、Inspector 指标 | FULL | 回归 + 单测 |
| 20a | **Home / 家里** | `/api/home/*` + `/api/home/stream` | `features/home/*` 原样保留 | FULL（未扩展） | 回归（页面可达）+ 既有单测 |
| 20b | **斜杠命令** `/goal` `/help` `/goal clear` | 后端 `_run_command` 经 notice 广播 | `Composer` + 注记 + 通知中心 | FULL | 对齐（`/help` 注记与通知） |
| 20c | **非流式消息 / 外部注入** | `/messages`、`/inject` | `client` 已封装，UI 不用 | INTERNAL | 代码 |
| 20d | **事件流完整性** | `/stream` 仅 10 类 `agent/*`；`goal/change`、`approval/*`、`todo/update`、`developer/message` 不在流内 | 轮询/`/notices`/刷新收敛 + 历史回放注记 | PARTIAL（EVENT-STREAM-01） | 代码 + E2E（收敛一致性） |
| 20e | **SSE 断线续传** | 无 `Last-Event-ID`/序号续传 | 退避重连 + `onReconnect` 全量重同步；不自动重发有副作用的 `/stream` | PARTIAL（SSE-RESUME-01） | 本轮真实断网探针 PASS（当前 dist + `main` 后端） |
| 20f | **附件 / 多模态上传** | 仅 `SettingsView.images`；无附件字段/端点 | 未加附件按钮 | API_GAP（ATTACH-01） | 代码 |
| 20g | **进程控制 `POST /control/stop`** | 仅 `ua-2` 且需显式注入 token | 无 | NOT_READY | 源码 diff |
| 20h | **Context 2.0 / Proactive / 事件服务 / tool_discovery 等** | 仅 `ua-2` 内部模块，无 HTTP | 无 | NOT_READY | 源码 diff |

**矩阵统计（32 行）**：FULL 16 行（1、2、3a、3b、3c、4、6、9、10、11、16、17、18、19、20a、20b）、PARTIAL 5 行（3e、5、15、20d、20e）、API_GAP 7 行（3d、3f、7、8、12、13、20f）、NOT_READY 3 行（14、20g、20h）、INTERNAL 1 行（20c）。
相较上一阶段的变化：**行 4 Persistent 由 PARTIAL 升为 FULL**（真实 LLM 后台驱动续跑端到端通过）；行 10/11 由「旧联调/Mock」升级为**真实 E2E 验证**（行 10 带 2 个后端缺口 BLOCKED 子项）；其余状态无变化（`main` 未变，`ua-2` 仍未合并）。

---

## 5. 四项核心真实 E2E 验收结果（最高优先级）

**统一环境**：后端 = `E:/industry-agent/src`（`main@27d48d2`）通过 `fe03_backend_launch.py` 启动；前端 = `frontend/dist`（`index-Db86whR-.js` / `index-D2gZDx3k.css`，本轮构建）；浏览器 = 系统 Chrome（Playwright 驱动）；真实模型 = `deepseek-v4.1-flash`（模型 A）与 `glm-5.3-flash`（模型 B），经本地观测代理 `127.0.0.1:57899` 转发到 `https://opencode.ai/inference/go/openai/v1`，每次调用记录 `llm-proxy.jsonl`。
**最终全量 run**：`frontend/e2e/out/fe03-final/`，`report.json`：`ok=true, failed=0, checks=103, blocked=2, console_errors=[], shots=20, duration=269.7s`；`llm-proxy.jsonl` 共 60 次调用（56 次 `deepseek-v4.1-flash` + 4 次 `glm-5.3-flash`，**全部 HTTP 200**）。
**历史失败 run（保留作分析，未删）**：`fe03-a`（82 checks / 27 failed，首版脚本的提示词与轮询设计问题）、`fe03-b`、`fe03-c`（103 / 2 failed）、`fe03-d-e2e02`（23 / 1 failed）；均已定位并在 `fe03-final` 修正。

> 检查项分布：E2E-01 13 项、E2E-02（含 02b）23 项、E2E-03 50 项、E2E-04 17 项，全部 PASS，除下方明确标注的 2 个 `BLOCKED` 子项。

### 5.1 E2E-01 后台真实持续运行 — **FULL**

- 配置：隔离 ws `fe03-final/ws/e2e01/ws`，`UA_PERMISSION=allow`、`UA_TASK_DRIVER=1`、`UA_TASK_DRIVER_POLL_S=0.5`、`UA_APPROVAL_TIMEOUT=15`、`UA_TASK_DRIVER_MAX_CONCURRENT=1`、`UA_MAX_STEPS=12`；真实模型 A。
- 过程：页面新建会话 → 设定目标（`file_exists out-e2e01.txt` 权威验收条件，经 `POST /sessions/{id}/goal`）→ 后台 driver 立即接管（**浏览器在 turn 1 尚未完成即关闭**，关闭时 `events=2, task.status=active, drivable=true`）→ 后端继续推进 → 重开页面。
- 结果数据（`scenarios.E2E-01`，**attempt=1 一次通过，retries=0**）：
  - 关闭后事件 `2 → 31`；`turn/start` 为 `{turn:1, trigger:"driver", permission:"allow"}`（非用户触发）；
  - 任务终态 `task={status:"complete", drivable:false, reason:"目标在 turn 1 内声明完成，并通过 1 项权威验收条件核验", completion_verified:true}`；`goal.verification={state:"verified", source:"program", evidence:["acceptance:file_exists:out-e2e01.txt"]}`；`rounds_started=1`；
  - 工作区文件 `out-e2e01.txt` 内容 `done`；proxy 记录 4 次真实模型调用 `deepseek-v4.1-flash` 全部 200；
  - 重开页面：`.goal__phase == "已完成（已核验）"`；目标详情含 `verified`/程序核验/证据/「已续跑 1/2 轮」；展开过程块后历史注记含「后台任务续跑指令」「后台任务自动续跑」及 `write_file` 工具卡；检视面板、任务中心卡片/详情同一结论与证据；0 console 错误。
- 证据：`fe03-final/e2e01-01-before-close.png`、`e2e01-02-reopened-chat.png`、`e2e01-03-task-center.png`、`logs/e2e01-backend.log`。
- 备注：脚本最多重试 3 次（新会话、同 ws），仅当模型不遵守「先 write_file、不要先 read_file」导致该轮出现失败工具、核验被正确判 unverified 时触发；最终 run 未重试。

### 5.2 E2E-02 实时审批与权限 — **FULL（主流程）/ 2 项 BLOCKED 子项**

- **后端 e2e02**（`ask` / `driver=0` / `approval_timeout=8s` / `max_steps=8`），会话 A `s_20261217T143746_e8a264`：
  1. **允许**：询问档位发送写入 `allow-e2e02.txt` → 弹窗真实出现（含拒绝/本会话全部允许/允许）→ 点「允许」→ `turn/end` 后文件 `wrote 5 bytes`、`approval/decided{approved:true, note:"http approval"}`；`/approvals` 返回键 `["arguments","danger","reason","tool","tool_call_id"]`（**无 `must_confirm`**）。
  2. **拒绝**（新会话 B `s_20261217T143800_766965`，因刷新探针已取消会话 A 的 turn）：写入 `reject-e2e02.txt` → 点「拒绝」→ `TOOL_DENIED`、文件未创建、`approved:false`。
  3. **超时**：写入 `timeout-e2e02.txt` 不做任何点击 → 8s 后后端裁决 `note="timed out after 8.0s"`，工具结果 `TOOL_DENIED: approval for write_file timed out after 8.0s`，文件未创建；展开过程块后页面显示该注记，助手回答为「写入未完成…审批超时…没有写入」（未谎称成功）。
  4. **只读权限**：切「只读」发写入指令 → `turn/start.turn=3 permission="readonly"`，写工具被策略直接拒绝 `mode=readonly blocks write tool`，`asked` 前后不变（2→2，不产生审批请求），文件未创建。
  5. **权限收窄**：页面选「全自动」但服务端 `permission=ask`（PATCH 前会话权限被服务端约束）→ `turn/start.turn=4 permission="ask"`，触发审批弹窗；拒绝后 `widen-e2e02.txt` 未创建（只可更严，不可扩权）。
  6. **页面刷新恢复探针**：发出 `reload-e2e02.txt` → 弹窗出现，刷新前 `/approvals` 1 条 → `page.reload()` → 3.5s 后 `/approvals` **0 条**、页面无弹窗、`task.status=no_goal`、最后事件 `tool/start`。根因：刷新使 `/stream` 断开 → 后端 `generator()` 见 `queue.empty() and is_disconnected()` 即 `task.cancel()` 取消 turn，broker 待审批被清空。前端「不显示幽灵弹窗」与后端空待审批**一致**，但**待审批恢复本身 `BLOCKED`**（需求 N02/N03）。
- **后端 e2e02b**（`allow` / `driver=1` / `poll=0.5s` / `approval_timeout=25s` / `max_steps=10`），会话 `s_20261217T143842_0fd2d6`：
  - 目标要求后台执行 `shell echo fe03-bg-ok > bg-e2e02b.txt` 并设 `file_exists` 条件。后台 driver 以 `permission=allow` 运行，但 `shell(exec)` 被 `unattended_exec_guard` 强制 `ASK + must_confirm=True`（reason「后台无人值守轮次不得自动执行宿主机命令或破坏性操作，需要逐次人工确认」）。
  - 全自动档位下**弹窗仍出现且未自动批准**（待审批瞬间 `asked=0, decided=0`），验证前端自动批准门控（仅 `must_confirm===false`）安全成立。
  - 逐次点击「允许」1 次 → `shell` 真实执行 `exit_code: 0 (12 ms)`、文件落盘 `fe03-bg-ok`；落盘 `approval/asked` 带 `must_confirm:true`、`decided{approved:true}`；最终 `task.complete` + `verification.verified`（证据 `acceptance:file_exists:bg-e2e02b.txt`）。
  - **BLOCKED 子项**：待审批瞬间 `GET /sessions/{id}` 事件无 `approval/asked`（内存未落盘），`/approvals` 又不含 `must_confirm` → 弹窗此时 `dialog_shows_forced_note=false`，仍显示「本会话全部允许」按钮（`dialog_session_allow_buttons=1`）；安全底线未被突破（不自动放行、后端不记忆强制确认授权），但「对 must_confirm 隐藏『本会话全部允许』并显示逐次确认说明」子项 `BLOCKED`，需求 N01/N03（并入 `APPROVAL-META-01`）。
- 证据：`fe03-final/e2e02-01-approval-dialog.png`、`e2e02-02-pending-before-reload.png`、`e2e02-02b-after-reload.png`、`e2e02-03-allowed.png`、`e2e02-04-reject-dialog.png`、`e2e02-05-rejected.png`、`e2e02-06-timeout.png`、`e2e02-07-readonly.png`、`e2e02-08-narrowed-dialog.png`、`e2e02-09-must-confirm.png`、`e2e02-10-must-confirm-resolved.png`、`logs/e2e02-backend.log`、`logs/e2e02b-backend.log`。

### 5.3 E2E-03 真实任务完成核验 — **FULL**

- 配置：`allow` / `driver=1` / `poll=0.5s` / `approval_timeout=15s` / `max_steps=12`，真实模型 A；所有用例为**真实模型写文件 + 真实 `update_goal complete` 声明**，程序核验由后端对真实工作区文件计算。
- 通过用例（创建目标时带权威验收条件，`POST /sessions/{id}/goal`）：
  | 用例 | 条件 | 结果 |
  | --- | --- | --- |
  | `FILE_EXISTS_pass` | `file_exists e2e03-exists-ok.txt` | `complete` + `completion_verified=true`；`verification.state=verified, source=program, evidence=["acceptance:file_exists:e2e03-exists-ok.txt"]`；goal revision 4 |
  | `FILE_EQUALS_pass` | `file_equals e2e03-eq-ok.txt = exact-value` | 同上，证据 `acceptance:file_equals:e2e03-eq-ok.txt`；文件内容 `exact-value` |
  | `FILE_CONTAINS_pass` | `file_contains e2e03-contains-ok.txt 含 target` | 同上（第 2 次尝试通过），证据 `acceptance:file_contains:e2e03-contains-ok.txt`；内容 `prefix target suffix` |
- 未通过用例（**不构造自相矛盾的目标**：先无验收条件让模型真实完成并声明，再经 `POST /sessions/{id}/goal/acceptance` 补设权威条件，CAS revision 4→5、验收 version+1、作废旧核验）：
  | 用例 | 模型行为 | 后端真实判定 |
  | --- | --- | --- |
  | `FILE_EXISTS_missing` | 写 `e2e03-other.txt=ok` 并声明完成 | `task.status=unverified, completion_verified=false, reason="验收条件未满足：文件不存在：e2e03-missing.txt"` |
  | `FILE_EQUALS_wrong` | 写 `e2e03-eq-wrong.txt=wrong-value` 并声明完成 | `unverified`，reason 含「文件 e2e03-eq-wrong.txt 的内容与验收条件不一致」 |
  | `FILE_CONTAINS_missing` | 写 `e2e03-contains-wrong.txt="no keyword here"` 并声明完成 | `unverified`，reason 含「未包含验收条件要求的内容」 |
  | `MODEL_FALSE_CLAIM` | 写 `e2e03-false-claim.txt="claim done"` 并声称全部完成 | `unverified`，reason 含「文件 e2e03-false-claim.txt 的内容与验收条件不一致」（**模型声明完成未被展示为通过**） |
  - 4 个失败用例均断言：`goal.phase=complete` 但 `goal.verification` 未被写为 verified（为空/None），实时 `task` 投影为 `unverified`；未通过核验时**不显示**「已完成（已核验）」。
- 冲突与人工确认：
  - `POST /goal/confirm` 带过期 `revision+5` → 409 `GOAL_REVISION_MISMATCH`（`current_revision=5`）；带 `goal_id="g999"` → 409 `GOAL_ID_MISMATCH`；状态均未变（仍 unverified，revision 5）。
  - 对 `FILE_EXISTS_missing` 在 UI 填人工确认备注并点「确认已完成」→ 后端 `verification={state:"verified", source:"manual", evidence:["manual_confirmation"], reason:"用户人工确认完成：FE-03 E2E-03 人工确认完成", confirmed_goal_id:"g1", confirmed_revision:5}`；goal revision 5→6；重复确认同 revision → 409 `GOAL_ALREADY_VERIFIED`。
- UI 一致性与历史重读：
  - 程序通过：GoalBar 阶段「已完成（已核验）」，详情含 `verified`/程序核验/证据/原因；检视面板同源；任务中心详情与 GoalBar/检视面板一致（截图 `e2e03-01`、`e2e03-02`）。
  - 未通过：GoalBar 阶段「已声明完成（未通过核验）」，不出现「已完成（已核验）」；展开含 `unverified`/程序核验/具体原因；检视面板同；任务中心卡片与详情显示「待核验」/`unverified`/同一原因（截图 `e2e03-03`）。
  - 人工确认后：任务中心详情即时显示「已完成（已核验）」/人工确认/`manual_confirmation`（截图 `e2e03-04`）；回对话 GoalBar 与检视面板一致（截图 `e2e03-05`）；历史会话重读仍为 `verified` + `task.complete`。全程 0 console 错误。
- 证据：`fe03-final/e2e03-01…05*.png`、`logs/e2e03-backend.log`、`scenarios.E2E-03`。

### 5.4 E2E-04 真实模型切换与任务连续性 — **FULL**

- 配置：会话 `s_20261217T144118_4034aa`，`UA_PERMISSION=allow`、`UA_TASK_DRIVER=0`（用户前台轮次，直接 `POST /messages`）、真实模型 A=`deepseek-v4.1-flash` → PATCH `/settings` 切到 B=`glm-5.3-flash`。
- Turn 1（模型 A）：要求写两项 Todo、创建 `first.txt=alpha`（只做第 1 项）。结果：proxy 记录 **2 次**真实调用全部为 `deepseek-v4.1-flash` 且 200；`first.txt=alpha`；Todo 2 项已落盘（第一项 in_progress、第二项 pending）；事件 20 条、goal revision 1。
- 切换：`PATCH /settings {"model":"glm-5.3-flash"}` → 返回及随后 `GET /settings` 均为 `glm-5.3-flash`（真实写 `.env` + `reload_llm`）。
- Turn 2（模型 B）：要求 `read_file first.txt` → 写 `second.txt=beta` → `get_goal` 取 revision 后 `update_goal complete` → 完成第二项 Todo。结果：
  - proxy 新增 **4 次**真实调用，**全部为 `glm-5.3-flash` 且 200**（**证明发生了真实模型调用，而非仅配置切换成功**）；
  - `session_id` 连续（同一会话）；`goal_id` 连续（`g1`，phase complete，revision 2）；`turns=[1,2]`、事件 54 条且 `seq` 连续无重置；Todo 2 项保留且均为 completed；历史消息保留（6 条 assistant 等）；上下文连续（第 2 轮 `read_file` 读回第 1 轮写入的 `alpha`）；工具继续调用（`todo_write/write_file/read_file/write_file/get_goal/update_goal/todo_write`）并推进到完成；`second.txt=beta`；
  - 任务投影实时核验通过：`task={status:"complete", reason:"目标在 turn 2 内声明完成，并通过 1 项权威验收条件核验", completion_verified:true}`；同时实测落盘 `goal.verification.state="declared"`（前台轮次核验不落盘，见 7 节 N04）；重开页面 GoalBar 显示「已完成（已核验）」且两轮历史/Todo 可见；0 console 错误。
- 证据：`fe03-final/e2e04-01-model-switch-continuity.png`、`logs/e2e04-backend.log`、`llm-proxy.jsonl`。

### 5.5 四项验收结论汇总

| 验收 | 分类 | 说明 |
| --- | --- | --- |
| E2E-01 后台真实持续运行 | **FULL** | 真实模型 + 真实 `PersistentTaskDriver`，关页续跑→核验→重开恢复，一次通过 |
| E2E-02 实时审批与权限 | **FULL（主流程）** | 允许/拒绝/超时/只读/收窄/后台强制逐次确认均真实通过；**2 个子项 BLOCKED**：刷新后待审批恢复（后端断连即取消 turn）、待审批瞬间 must_confirm 展示（后端未暴露元信息）；安全底线已验证 |
| E2E-03 真实任务完成核验 | **FULL** | 3 类条件程序核验通过 + 4 类未通过（含模型虚假声明）+ 2 类 409 冲突 + 人工确认 + UI 三处一致 + 历史重读一致 |
| E2E-04 真实模型切换连续性 | **FULL** | 两个真实可用模型均发生真实调用，session/goal/Todo/历史/上下文/工具/推进全部连续 |

---

## 6. 18 项历史 API 缺口处理结果

### 6.1 逐项结论（核对版本：`main@27d48d2`，与上一阶段相同，无新增后端提交）

| 编号 | 结论 | 后端现状（证据） | 前端处理 / FE-03 实测 |
| --- | --- | --- | --- |
| TASK-LIST-01 | **仍然缺失** | 无 `GET /tasks`；仅逐会话 `GET /sessions/{id}` 投影与 `/sessions` 元数据 | `taskService.loadTaskOverview` 组合最近 24 会话（并发 4）；任务中心在隔离真实后端列出/详情正常（对齐）；E2E-03 任务中心卡片与详情同源 |
| TASK-PAUSE-01 | **仍然缺失** | 仅模型工具 `update_goal`（`pause`）；无用户侧 HTTP | 任务详情 `paused` 如实说明，不放假按钮 |
| TASK-RESUME-01 | **仍然缺失** | 无用户侧 HTTP 恢复；driver 只驱动 `active/needs_repair` | 同上 |
| TASK-CANCEL-01 | **仍然缺失（已有替代接口，仅前台）** | `POST /sessions/{id}/cancel` 只查 `state.runners`（`/messages`、`/stream` 注册），后台 `PersistentTaskDriver` 走独立 `execute_driven_round`，不登记 → 后台轮次 `{"cancelled": false}` | 任务中心「停止任务」按回执如实提示；本轮未新增取消驱动入口 |
| TASK-RECOVER-01 | **仍然缺失** | `recovery_notes(events)` 仅进程内；`GET /sessions/{id}` 不返回 `recovery`；仅 `assess_task` 给 `needs_repair` | 任务详情「中断待恢复」；E2E-01 通过真实 driver 续跑规避恢复场景 |
| TASK-SUBAGENT-01 | **仍然缺失** | `SessionMeta.parent_session` 字段存在；无子会话列表/状态接口 | 未做子会话导航 |
| NOTICE-BG-01 | **仍然缺失** | `/notices` 仅 `agent/notice`（帧 `{"type":"agent/notice","data":…}`）；无结构化任务/审批事件 | 通知中心仅消费现有 notice + 对话流；审批靠轮询（900ms/3000ms） |
| JOB-API-01 | **仍然缺失** | `JobManager` 仅进程内；无 `GET /jobs` | 无 |
| ATTACH-01 | **仍然缺失** | `SendMessage`/`StreamRequest` 仅 `text`；无上传端点 | 未加附件入口 |
| SCHEDULE-01 | **仍然缺失** | `reminder_*` 工具 + `ReminderScheduler` 内部；无 HTTP CRUD | 通知中心 `noticeHint` 展示提醒字段；无提醒管理界面 |
| MEMORY-01 | **仍然缺失** | 模型侧记忆工具 + 内部存储；无 HTTP | 未做界面 |
| EXPERIENCE-01 | **仍然缺失** | 模型侧经验沉淀；无 HTTP | 未做界面 |
| NOTICE-HIST-01 | **仍然缺失** | 无通知持久化/未读接口 | `NoticeCenter` 页内内存日志（上限 50、未读红点、清空），注明刷新不保留 |
| SSE-RESUME-01 | **仍然缺失** | `/stream` 与 `/notices` 帧无 `id`，不支持 `Last-Event-ID`/`after_seq` | 断线退避重连 + `onReconnect` 全量重同步；**本轮真实断网探针 PASS**（`12-sse-reconnect.png`） |
| APPROVAL-PUSH-01 | **仍然缺失** | `/stream` 不转发 `approval/*`；`/notices` 无审批事件 | 审批轮询 + `enrichApprovals` 终态补齐；E2E-02 允许/拒绝/超时裁决与后端一致 |
| APPROVAL-META-01 | **仍缺字段（前端已接入并门控，子项 BLOCKED）** | `GET /sessions/{id}/approvals` 仍只返回 `tool_call_id/tool/danger/reason/arguments`（E2E-02 实测 `approvals_payload_keys` 无 `must_confirm`）；`approval/asked` 落盘事件**含** `must_confirm`（E2E-02b 终态 `asked[0].must_confirm=true`） | **前端已实现**：`ApprovalDialog` 支持 `must_confirm`（逐次确认说明/隐藏批量允许/仅单次）、`approvalMetaFromEvents` + `enrichApprovals`、自动批准仅限 `must_confirm===false`。**待审批瞬间**因 `/approvals` 无字段且运行中事件未落盘拿不到标记 → 子项 BLOCKED；安全底线仍成立（E2E-02b 全自动档 `decided=[]`、未自动放行）。终态事件元信息补齐可用（单测 + 终态验证） |
| SETTINGS-BUDGET-RAW-01 | **仍然缺失** | `GET /settings` 只返回解析后的 `token_guard` 视图，不回原始 `context_window`/`max_output_tokens`/`safety_margin_tokens` 配置值 | 设置页预算输入留空=不修改；`TokenGuardCard` 展示生效值；对齐实测 128000 生效 |
| EVENT-STREAM-01 | **仍然缺失** | `/stream` 仅 `_STREAM_EVENTS` 10 类（turn/start、compacted、step/start、chunk、assistant、tool/start、tool/finish、drift、notice、turn/end）；`goal/change`、`todo/update`、`approval/asked|decided`、`developer/message` 等不在流内 | 靠轮询/`/notices`/刷新收敛，历史回放从 `GET /sessions/{id}` 重建；E2E 中刷新/轮询后 UI 与后端一致 |

**汇总**：已解决 0 项（`main` 未变）；仍缺 17 项；其中 1 项（APPROVAL-META-01）前端已先行接入并具备安全门控、受限于后端字段缺失标为「部分阻塞」。无「需求已失效」项。

### 6.2 仍缺项统一整理（供后端 Agent B 集中实施）

> 权限：除注明外均沿用现有读/写接口的「**仅本机回环**」（非回环 403 `LOCAL_LOOPBACK_ONLY`）；写接口需保持 CAS 语义与 409 `{code,message}`。

| 编号 | 业务场景 | 建议接口 | 请求 / 响应结构（建议） | 权限要求 | 前端依赖 | 优先级 |
| --- | --- | --- | --- | --- | --- | --- |
| APPROVAL-META-01 | 审批弹窗需要区分「可本会话全部允许」与「必须逐次确认」；当前待审批瞬间拿不到标记 | 扩展现有 `GET /sessions/{id}/approvals`（并建议 `GET /sessions/{id}` 合并运行中内存事件或提供 `?live=1`，见 N03） | 响应项增 `must_confirm: boolean`、`rememberable?: boolean`、`requested_at: string`、`permission?: string`；保持现有 5 字段兼容 | 回环 | `ApprovalRequest.must_confirm`、`ApprovalDialog`、`approvalMetaFromEvents`/`enrichApprovals`（已就绪，待字段） | **P0** |
| APPROVAL-PUSH-01 | 审批到达延迟（轮询 0.9s/3s），非当前会话/后台会话审批不能及时弹窗；多端裁决同步 | `/notices` 增结构化事件 `task/approval-requested{session_id, tool_call_id, tool, danger, reason, must_confirm, arguments, requested_at}`、`task/approval-decided{session_id, tool_call_id, approved, by, note}`（或 `/stream` 转发 `approval/*` 并带 `session_id`） | SSE 帧 `{"type":"task/approval-requested","data":{…}}`；订阅不限于当前会话 | 回环 | `useNotices` 路由到 `ApprovalDialog` / 会话列表刷新；替代轮询 | **P0** |
| EVENT-STREAM-01 | 聊天页目标/待办/审批/后台续跑需要轮询或刷新才更新，不能实时反应 | 扩展 `/stream` 转发白名单：`goal/change`、`todo/update`、`approval/asked`、`approval/decided`、`developer/message`（或 `/notices` 推 `session/event{session_id, event}`） | 帧沿用 `{"type":<event type>,"data":<事件数据>}`；`data` 与落盘事件同构（含 `seq` 便于去重） | 回环 | `chat.ts::rebuild` 已支持历史注记；流内消费后可去掉目标/待办主要轮询 | **P0** |
| TASK-PAUSE-01 | 用户想暂停后台目标（例如模型跑偏、暂时不续跑），只能靠模型工具或等待 | `POST /sessions/{id}/goal/pause` | 请求 `{goal_id, revision, note?}`；响应 `{goal}`；409 `{code:"GOAL_REVISION_MISMATCH"|"GOAL_STATE_CONFLICT", message, current_goal_id, current_revision}`；目标态 `paused` 且 driver 不再驱动 | 回环 + CAS | 任务详情 `paused` 显示「暂停/继续」按钮；需轮询/推送收敛 | **P0** |
| TASK-RESUME-01 | 暂停后的目标恢复由 driver 继续推进 | `POST /sessions/{id}/goal/resume` | 请求 `{goal_id, revision, note?}`；响应 `{goal, drivable}`；409 同上；恢复 `active` 并唤醒/等待 driver | 回环 + CAS | 任务详情 `paused` 显示「继续」；成功后刷新任务投影 | **P0** |
| TASK-CANCEL-01 | 用户想停止当前后台驱动轮次/停止继续续跑；`/cancel` 对后台返回 `cancelled:false` | 扩展 `POST /sessions/{id}/cancel` 或新增 `POST /sessions/{id}/goal/cancel` | 请求可选 `{scope:"turn"|"driver"|"all", goal_id?, revision?}`；响应 `{cancelled: boolean, scope, driver_stopped?: boolean}`；driver 取消后目标进入 `paused` 或 `blocked` 并落盘 `cancel_cause` | 回环 | 任务中心「停止任务」按 scope 精确提示；需状态刷新 | **P0** |
| TASK-LIST-01 | 任务中心需跨会话聚合列表（状态/待审批/更新时间），当前前端扫最近 24 个会话并发 4 拉详情，规模大时丢失更早任务 | `GET /tasks?status=…&limit=50&cursor=…` | 响应 `{items:[{session_id, title, goal_id, objective, phase, task_status, drivable, reason, rounds_started, max_rounds, revision, completion_verified, verification_state, pending_approvals, updated_at, created_at}], next_cursor}` | 回环 | `taskService.loadTaskOverview` 可退化为单请求；`TaskCenter` UI 不变 | P1 |
| TASK-RECOVER-01 | 进程崩溃/断流后逐工具提示「执行结果未知」，让用户确认后再继续 | `GET /sessions/{id}` 增 `recovery: {pending_turn, notes:[{tool, tool_call_id, code, arguments}]}`（或 `GET /sessions/{id}/recovery`） | 与 `assess_task` 的 `needs_repair` 一致；`notes` 由 `recovery_notes(events)` 真实生成并持久化/可重算 | 回环 | 工具卡/任务详情的「结果未知」徽标与恢复引导 | P1 |
| TASK-SUBAGENT-01 | 子代理任务归属与进度查看（任务详情、产物） | `GET /sessions/{id}/subagents` | 响应 `{items:[{child_session_id, role, status, started_at, ended_at, summary, artifacts}]}`；状态来自子会话 meta 与事件 | 回环 | 任务详情「子代理」分组与跳转子会话 | P1 |
| NOTICE-BG-01 | 后台任务状态变化/审批请求/完成通知及时到达任意页面，催生通知中心与多端同步 | `/notices` 结构化事件：`task/changed{session_id, task_status, goal_id, revision, reason}`、`task/approval-requested{…}`、`job/state{id, name, state, session_id, error?, finished?}` | SSE 帧格式 `{"type":"task/changed","data":{…}}`；与现有 `agent/notice` 并存 | 回环 | `App.tsx` / `useNotices` 按 type 分发刷新任务/审批/toast | P1 |
| JOB-API-01 | 查看后台作业（子任务/驱动批量作业）运行状态与失败原因 | `GET /jobs?active=1&limit=50` | 响应 `{items:[{id, name, kind, state:queued|running|succeeded|failed, session_id?, error?, started_at?, finished_at?}]}` | 回环 | 可选：任务中心/运行信息「作业」区块；无作业时显示空态 | P1 |
| NOTICE-HIST-01 | 刷新/重开后查看上次以来通知（提醒、后台任务、命令结果）与未读数 | `GET /notices/history?limit=50&since=…`；`POST /notices/ack` | 响应 `{items:[{id, type, text, source, session_id?, reminder_id?, scheduled_for?, fire_count?, fired_at?, at}], unread_count}`；ack 请求 `{ids?: string[], before?: string}`；`/notices` 帧带稳定 `id` 与 `at` | 回环 | `NoticeCenter` 改读后端历史 + 未读确认，删除「刷新不保留」说明 | P1 |
| SSE-RESUME-01 | 断线期间事件增量补发，降低全量重拉开销；对话流中断安全续传 | `/stream` 与 `/notices` 帧加 `id`（`seq`/自增），支持 `Last-Event-ID` 或 `?after_seq=` | 请求头/查询参数续传；补发 `(after_seq, now]` 事件后转实时；无历史时从头/给 `reset` 标记 | 回环 | `core/api/stream.ts` 记录 lastSeq；`useNotices`/会话流改为增量续传 | P1 |
| SETTINGS-BUDGET-RAW-01 | 设置页预算输入无法预填当前显式配置，用户不知道「留空=不改」时实际值 | `GET /settings` 增原始字段（与 `token_guard` 并列） | 响应增 `llm_budget:{context_window: number|null, max_output_tokens: number|null, safety_margin_tokens: number|null, source:"env"|"file"|"default"|"unknown"}`；`PATCH` 成功响应同步回显 | 回环 | `SettingsDialog` ModelPane 三个输入以当前值预填，未修改字段不再提交 | P1 |
| ATTACH-01 | 发送图片/文件给智能体（多模态） | `POST /sessions/{id}/attachments`（multipart 或 base64）；`/stream` 与 `/messages` 支持 `attachments: string[]` | 上传响应 `{attachment_id, name, mime, size, sha256?}`；发送体增 `attachments`；`user/message` 落盘附件元数据；限制类型/大小 | 回环 + 大小/类型校验 | `Composer` 附件按钮、预览条、消息附件渲染 | P2 |
| SCHEDULE-01 | 用户管理定时提醒/计划任务（列表、创建、取消） | `GET /reminders`、`POST /reminders`、`DELETE /reminders/{id}` | 列表 `{items:[{id, text, next_due_at, schedule, fire_count, active, session_id?}]}`；创建 `{text, schedule|at, session_id?}`；删除 204/404 | 回环 | 新「提醒/计划」界面（可与主动服务合并），通知中心复用提醒字段 | P2 |
| MEMORY-01 | 查看/搜索/修改/删除长期记忆及来源 | `GET /memories?query=&limit=&cursor=`、`POST /memories`、`PATCH/DELETE /memories/{id}` | 列表 `{items:[{id, text, kind, source_session?, created_at, updated_at, score?}], next_cursor}`；写操作返回最新条目 | 回环 | 新「记忆」目的地（列表/搜索/编辑/删除/来源跳转） | P2 |
| EXPERIENCE-01 | 查看/管理经验与教训沉淀 | `GET /experiences?query=&limit=`、`PATCH/DELETE /experiences/{id}` | 列表 `{items:[{id, title, content, tags, session_id?, created_at}]}` | 回环 | 新「经验」页面（复用记忆组件骨架） | P2 |

---

## 7. 新发现的后端接口需求（FE-03 真实执行暴露）

> 以下为运行 `main@27d48d2` 真实后端 + 真实模型时新暴露的契约缺口/缺陷，不属于前端可修范围（前端禁止改后端业务源码），均已在前端以「如实展示、不臆造」兜底，并在此提出需求，供 Agent B 决策/实施。

| 编号 | 业务场景（实测现象） | 建议接口 / 修复 | 请求 / 响应结构（建议） | 权限 | 前端依赖 | 优先级 |
| --- | --- | --- | --- | --- | --- | --- |
| **N01** | 待审批期间 `GET /sessions/{id}` 读盘看不到内存中尚未 flush 的 `approval/asked`、`tool/start` 等事件；`/approvals` 又不返回 `must_confirm` → 强制逐次确认弹窗拿不到标记（E2E-02b：`detail_asked_count_while_pending=0`，弹窗出现「本会话全部允许」且无逐次说明） | 与 `APPROVAL-META-01` 合并：`/approvals` 补 `must_confirm`/`rememberable`/`requested_at`；可选让 `/sessions/{id}` 合并活跃内存 log 或提供 `GET /sessions/{id}/live` | 见 6.2 APPROVAL-META-01；若增 live：`GET /sessions/{id}?live=1` 返回 `events` 为盘上 + 内存未落盘尾部（含 `approval/asked{tool_call_id, tool, danger, reason, must_confirm, arguments}`） | 回环 | 前端 `enrichApprovals` 已可消费；补齐后弹窗 hide「本会话全部允许」+ 显示逐次说明即可从 BLOCKED 转 PASS | **P0** |
| **N02** | 页面刷新/网络抖动导致 `/stream` 连接断开 → 后端 `generator()` 在 `queue.empty() and is_disconnected()` 时 `task.cancel()` → 进行中的 turn 被取消、待审批清空（E2E-02 刷新探针：`pending_before=1 → pending_after=0`，`task.status=no_goal`，最后事件 `tool/start`） | 将「turn 生命周期」与「SSE 订阅连接」解耦：客户端断连不取消 turn（后台继续推进；重连带事件回放/参数 `?attach=1`）；或提供「待审批持久化 + 恢复运行」接口 | 方案 A（推荐）：`/stream` 断连仅停止推送，不 cancel；`GET /sessions/{id}`（或 `/live`）可读活跃 turn 事件；`GET /sessions/{id}/approvals` 在重连后仍返回待审批；`POST /approvals/{call_id}` 仍可裁决。方案 B：`GET /sessions/{id}/approvals` 持久化 + `POST /sessions/{id}/approvals/{call_id}` 可对已断连 turn 的待审批裁决并恢复 turn | 回环 | 刷新后前端 `openSession` 轮询 `/approvals` + 事件即可恢复弹窗；`/stream` 缺省行为变化需同步文档 | **P0** |
| **N03** | `GET /sessions/{id}` 在 turn 进行中不返回内存事件（仅落盘 log），导致刷新前/运行中页面只能看到旧事件；E2E-02 与 `must_confirm` 子项均受此影响 | 同上：`GET /sessions/{id}?live=1` 或默认合并内存活跃事件尾部（按 `seq` 去重） | 响应 `events` 为盘上 + 内存缓冲合并，`seq` 连续；另建议 `/sessions/{id}` 增 `pending_approvals: [{tool_call_id, tool, danger, reason, arguments, must_confirm, requested_at}]` | 回环 | 前端 `detail()` 消费无需变更；审批轮询可少一次请求 | P0/P1 |
| **N04** | 前台用户轮次（`UA_TASK_DRIVER=0`，走 `/stream` 或 `/messages`）结束后：`task.completion_verified=true` 但 `goal.verification` 仍为 `declared`（E2E-04：`verification_state=declared`；E2E-01 由 driver 续跑才落盘 `verified`） | turn 收尾统一执行 `record_verification`（程序核验结果落盘 `goal/change operation="verify"` 快照），与 driver 的 `_apply_followup` 一致 | 写事件 `goal/change{operation:"verify", goal:{verification:{state:"verified"|"unverified", reason, evidence, source:"program", …}}}`；`GET /sessions/{id}` 的 `goal.verification` 与 `task.completion_verified` 始终一致 | 回环 / 系统内部 | 前端 `verificationSummary` 已兼容实时投影；落盘后刷新/历史回放/多端展示完全一致，无需改 UI | P1 |
| **N05** | `POST /sessions/{id}/goal/acceptance` 修订 `complete` 目标（补设/改条件）后：`goal.verification` 被清空、`revision+1`，但 `phase` 仍 `complete`、`drivable=false`，driver 不重跑，也没有重新核验接口；E2E-03 未通过用例只能靠人工确认或用户再发消息推进 | 明确修订语义并提供重核验入口：修订验收条件后若 `phase==complete` 且新条件未满足 → 回到 `active`（`drivable=true`，driver 可续跑）或返回 `needs_repair`；或增 `POST /sessions/{id}/goal/reverify` | `reverify` 请求 `{goal_id, revision}` → 重新跑 `verify_completion`/`acceptance.evaluate_acceptance` 并返回 `{goal, task}`；修订响应建议增 `{goal, task, requeued: boolean}`；错误统一 409 `{code,message,current_goal_id,current_revision}` | 回环 + CAS | 前端 GoalEditor 修订成功后可提示「已重新排队/待重新核验」并刷新投影；当前 UI 已如实显示 `已声明完成（未通过核验）` | P1 |
| **N06** | `POST /sessions/{id}/goal/confirm` 对「目标存在但非 complete」先返回 400 `"session has no completed goal to confirm"`，对「revision/goal_id 不匹配」「已核验」「状态冲突」才返回 409 `{code,message}`（E2E-03 冲突用例在非 complete 目标上遇到 400） | 统一错误契约：非 complete 目标返回 409 `{"detail":{"code":"GOAL_STATE_CONFLICT","message":…,"current_goal_id":…,"current_revision":…}}`；无目标仍 400/404 | 见左；`code` 枚举 `GOAL_STATE_CONFLICT` / `GOAL_ID_MISMATCH` / `GOAL_REVISION_MISMATCH` / `GOAL_ALREADY_VERIFIED` / `GOAL_INVALID` | 回环 + CAS | 前端 `goalMutationError` 已兼容 400/409 文案；统一后更精确 | P2 |
| **N07** | `ua-2` 未合并能力（Context 2.0 / Proactive / 事件服务 / 新工具 `task_recall/task_note/tool_search/tool_load` / 调度引擎 / `POST /control/stop` / 独立 `server.py`）缺少前端可消费的 HTTP 契约；本轮运行时完全不可达 | 需后端决策：`ua-2` 合并入 `main` 后，为以下至少暴露只读/管理接口：`GET /proactive/decisions?limit=`、`POST /proactive/decisions/{id}/ack`、任务记忆查询（`GET /sessions/{id}/task-memory` 或复用 `GET /sessions/{id}.task_memory`）、`GET /schedules`、`POST /control/stop`（受控 token） | 待 `ua-2` 合入后按本报告 6.2 风格补契约；未合入前前端保持无入口（不伪造） | 回环 / 受控 token | 前端需等契约稳定后再做界面（避免对未定契约返工） | P2（需决策） |

> 说明：N01 与历史 `APPROVAL-META-01`、N02/N03 与历史 `APPROVAL-PUSH-01`/`EVENT-STREAM-01`/`SSE-RESUME-01` 同根因区域，后端 Agent B 可合并设计，避免重复实现。

---

## 8. 自动化测试与回归结果

### 8.1 前端自动化（在 `fe-03/frontend`，最终代码状态）

| 项目 | 命令 | 结果 |
| --- | --- | --- |
| 类型检查 | `npx tsc -b` | **0 error** |
| 单元/组件测试 | `npx vitest run` | **12 文件 157 例全部通过**（原 145 例 + 本轮 `tests/fe03.test.tsx` 12 例；`alignment.test.tsx` 18 例按新文案更新后通过） |
| Lint | `npx oxlint src tests` | 0 error，24 warning（既有 hooks 建议类，无新增 error） |
| 生产构建 | `npm run build` | 成功：`dist/assets/index-Db86whR-.js 762.61 kB (gzip 239.59 kB)`、`index-D2gZDx3k.css`（>500kB 提示为既有告警） |

### 8.2 真实后端端到端 E2E（`fe03_e2e.py`）

| Run | 目录 | 结果 | 说明 |
| --- | --- | --- | --- |
| 首轮全量（历史） | `fe03-a` | 82 checks / **27 failed** | 定位为测试脚本与提示词设计问题（模型先 `read_file` 导致轮次含失败工具→核验正确判 unverified；完成瞬间轮询误判；目标与验收条件自相矛盾被模型拒绝执行；刷新取消 turn 未按真实后端行为断言）→ 重写脚本用例设计、加入稳定终态等待与 `blocked` 分类 |
| 中间 run | `fe03-b`（103/2）、`fe03-c`（103/2）、`fe03-d-e2e02`（23/1） | 逐项收敛 | 修复代理日志竞态（`settle_proxy`）、超时注记断言按折叠块展开核对、E2E-01 历史注记展开核对、E2E-02b 提示词避免先 `read_file` |
| **最终全量** | **`fe03-final`** | **103 checks / 0 failed / 2 blocked / 20 截图 / 0 console error** | 见第 5 节；`report.json` `ok=true` |

### 8.3 必要回归（复用既有脚本 + 本轮补充）

| 回归项 | 脚本 / 方式 | 结果 |
| --- | --- | --- |
| 对齐回归（目标创建/修订/刷新恢复/预算 PATCH/技能错误/通知中心/任务中心/检视面板/主题切换/阿墨） | `alignment_smoke.py` vs 隔离后端 `127.0.0.1:57801`（`main` 源码 + `dist`，新 ws `fe03-e-align2/ws` 带 `demo` 与 `broken` 技能样本） | **33/33 PASS**，0 console error，12 张截图 + `report.json`（`fe03-e-align2/out/`） |
| 界面回归（4 视口 × 4 主题、任务中心、历史回放、关闭角色/减少动效、设置外观、移动端） | `real_backend_smoke.py`（只读） | **27 张截图 / 0 errors / 0 overflow**（`fe03-e-align2/ui-regression/`）。说明：旧开发环境 `localhost:5199`/`57702` 本轮已不在运行（端口关闭），故对同一 `main` 源码 + 当前 `dist` 的隔离后端执行并保留报告；上一阶段旧环境 27 图资产仍保留在原输出目录 |
| 多会话并行与状态隔离 | 本轮 API 回归 `frontend/e2e/out/fe03-regress/run_regress.py`（隔离 ws + 慢速占位 LLM，不冒充真实模型） | PASS：S1 目标修订 rev 1→2（2 条件）不影响 S2（rev 1 / 1 条件）；重命名 S1 不改 S2 |
| 防止重复执行副作用请求 | 同上（真实 `main` 后端，turn 运行中并发再提交） | PASS：第 1 个 `/messages` 运行中，再次 `POST /messages` → **409** `session is already running a turn`；`POST /stream` → **409**；`/status=running`；首个 turn 正常 200；该会话只产生 **1 个 turn**（`turn_starts=1`、`events=8`） |
| 后端重启后状态恢复 | 同上（终止并重启隔离后端，同 ws/端口） | PASS：S1 rev 2/目标 A/2 条件、S2 rev 1/目标 B、S1 标题、S3 事件数 8→8 全部一致 |
| 页面刷新恢复 | E2E-01 重开页面；`alignment_smoke` 步骤 9 `page.reload()`；E2E-02 刷新行为探针 | E2E-01/对齐 PASS；E2E-02 刷新后待审批恢复 BLOCKED（后端缺陷，如实记录） |
| SSE 断线重连 | `sse_reconnect_probe.py`（真实浏览器 `set_offline(True)` 3s 后恢复） | PASS：初始无重同步条；恢复后出现 `div.resync[role=status]`「通知连接已恢复 · 22:46:30 重新同步会话」；`pageerror` 0；截图 `fe03-e-align2/out/12-sse-reconnect.png` |
| 目标创建与修订 / 设置与预算 / 通知中心 / 工作区切换 / 任务中心 | `alignment_smoke.py` + E2E-02/03 + 单测 | 覆盖并 PASS（工作区切换为既有组件路径 + 单测；本轮未改动工作区逻辑） |
| 鲸鱼娘/专业主题、阿墨互动、移动端布局 | `real_backend_smoke.py` 27 图 + 既有 Vitest（`fishBrain`/`theme`/`components` 等） | PASS（27 图 0 错 0 溢出；单测全通过） |

---

## 9. 截图、日志及运行证据

> 所有运行产物位于 `fe-03/frontend/e2e/out/`（gitignore，不随提交入库）；需复核时可直接读取以下路径。

### 9.1 最终全量 E2E（`frontend/e2e/out/fe03-final/`）

- `report.json`：`ok=true, failed=0, checks=103, blocked=2, shots=20, console_errors=[], duration_s=269.7`；含全部检查项、2 条 blocked 说明、`scenarios.{E2E-01,E2E-02,E2E-03,E2E-04}` 原始数据。
- `llm-proxy.jsonl`：60 条真实模型调用记录（56×`deepseek-v4.1-flash` + 4×`glm-5.3-flash`，全部 200，逐条 `model/stream/tools/messages/upstream_status/duration_ms/bytes`）。
- `logs/`：`e2e01-backend.log`、`e2e02-backend.log`、`e2e02b-backend.log`、`e2e03-backend.log`、`e2e04-backend.log`、`proxy.log`。
- `ws/`：`e2e01/ws`（`out-e2e01.txt`、`.ua/sessions/...`）、`e2e02/ws`（`allow-e2e02.txt`；`timeout`/`reject`/`readonly`/`widen` 未创建；`reload-e2e02.txt` 未创建）、`e2e02b/ws`（`bg-e2e02b.txt=fe03-bg-ok`）、`e2e03/ws`（通过/未通过文件）、`e2e04/ws`（`first.txt=alpha`、`second.txt=beta`）。
- 截图 20 张（按场景）：
  - E2E-01：`e2e01-01-before-close.png`、`e2e01-02-reopened-chat.png`、`e2e01-03-task-center.png`
  - E2E-02：`e2e02-01-approval-dialog.png`、`e2e02-02-pending-before-reload.png`、`e2e02-02b-after-reload.png`、`e2e02-03-allowed.png`、`e2e02-04-reject-dialog.png`、`e2e02-05-rejected.png`、`e2e02-06-timeout.png`、`e2e02-07-readonly.png`、`e2e02-08-narrowed-dialog.png`、`e2e02-09-must-confirm.png`、`e2e02-10-must-confirm-resolved.png`
  - E2E-03：`e2e03-01-verified-chat-inspector.png`、`e2e03-02-verified-task-center.png`、`e2e03-03-unverified-chat-inspector.png`、`e2e03-04-manual-confirmed-task-center.png`、`e2e03-05-manual-confirmed-chat.png`
  - E2E-04：`e2e04-01-model-switch-continuity.png`

### 9.2 对齐回归 / 界面回归 / API 回归 / 断线探针

- `frontend/e2e/out/fe03-e-align2/out/report.json` + 13 张截图（`01-chat-empty-goal.png` … `12-sse-reconnect.png`、`09b-settings-skill-errors.png`）：33/33 PASS；`backend.log`。
- `frontend/e2e/out/fe03-e-align2/ui-regression/`：`report.json` + 27 张（`desktop-*`、`laptop-*`、`tablet-*`、`phone-*` 各主题、`tasks-*`、`history-*`、`noavatar-*`、`settings-look-390.png`）；`{shots:27, errors:0, overflow:[]}`。
- `frontend/e2e/out/fe03-e-align2/sse_reconnect_probe.py` 与 `out/12-sse-reconnect.png`（断线重连 PASS）。
- `frontend/e2e/out/fe03-regress/out/regress-report.json`（10/10 PASS）、`backend-1.log`、`backend-2.log`、`ws/`。
- 历史失败 run 目录（保留用于复核根因，不删）：`fe03/`（首次 e2e01 失败）、`fe03-a/`（首轮全量 27 failed）、`fe03-b/`、`fe03-c/`、`fe03-d-e2e02/`、`fe03-probe1..3/`。
- 上一阶段审阅资产仍在：`frontend/e2e/out/report.json`（旧环境 27 图）、`frontend/e2e/out/align/report.json`（对齐 33 项）；`main-0bff66d5/frontend/e2e/out/` 下旧证据未改动。

---

## 10. 遗留问题与风险

1. **真实 LLM 随机性影响验收脚本稳定性（已缓解但未消除）**：模型可能先 `read_file` 导致该轮出现失败工具 → 后端正确判 `unverified`；可能主动拒绝执行自相矛盾的目标；可能不按「写错误内容」指令而写正确内容。E2E 已通过**明确的第一步约束提示词 + 不矛盾的目标设计 + 稳定终态等待 + 最多 2–3 次新会话重试**缓解；最终 run 全部 attempt=1（`FILE_CONTAINS_pass` attempt=2）。风险：重新运行时仍可能因模型行为触发重试或偶发失败，需按报告方法解读。
2. **E2E 每次必须使用全新 `--out` 目录**：`make_ws` 拒绝复用已含 `.ua` 的隔离工作区；测试残留目录（`fe03-run1/fe03/fe03-a/fe03-b/fe03-c/fe03-d-e2e02/fe03-probe*/fe03-e-align/`）均在 gitignore 下，只读保留，不影响仓库。
3. **两项后端缺口导致的 BLOCKED 子项**：① 页面刷新后待审批恢复（N02：`/stream` 断连即 cancel turn 并清空待审批）；② 待审批瞬间强制逐次确认文案/隐藏「本会话全部允许」（N01/N03：`/approvals` 无 `must_confirm` 且运行中事件未落盘）。安全底线未被绕过（不自动批准、不记忆强制确认授权），但用户在使用「全自动」档位遇到后台强制确认时，待审批期间界面仍显示「本会话全部允许」按钮（点击仅按单次 `allow` 处理，不会改变会话权限；后端本身不记忆）。前端能力已就绪，后端补齐字段/接口后可直接解除。
4. **前台轮次核验不落盘（N04）**：`driver=0` 时 `task.completion_verified=true` 与 `goal.verification.state=declared` 并存；前端已用 `verificationSummary(goal, task)` 三处统一实时投影避免误显，但重开页面/历史回放依赖后端实时 `assess_task` 计算，若后端未来改变投影口径需同步复核。建议后端修复（P1）。
5. **修订已完成目标的验收条件不重新排队（N05）**：`POST /goal/acceptance` 后目标仍 `complete` 且 `drivable=false`，需要用户再发消息或人工确认才能推进/通过；E2E-03 未通过用例通过「补设条件 + 人工确认」验证了核验与展示链路，但「补设条件后自动重新程序核验/驱动重跑」依赖后端决策。
6. **审批轮询延迟与短期测试超时配置**：前端审批轮询为 900ms（活跃）/3000ms 级；E2E 为缩短耗时使用 `UA_APPROVAL_TIMEOUT=8s/15s/25s`（生产默认 300s 见环境配置），不代表生产超时时长；`must_confirm` 弹窗正确性依赖 N01 修复后才能端到端显示。
7. **多会话并发驱动的并发度**：E2E 固定 `UA_TASK_DRIVER_MAX_CONCURRENT=1`；多会话并行驱动未在本轮做真实 LLM 压测（API 级隔离与重启恢复通过），建议后端/前端后续另行压测。
8. **旧开发环境未运行**：`localhost:5199` / `127.0.0.1:57702` 本轮检查时均已关闭，因此未能对旧环境重跑 27 图（改为隔离真实后端 + 当前 `dist`，结果 27/0/0 等价覆盖界面回归）；旧环境资产与配置未被修改/重启，保持原样。
9. **`ua-2` 仍未合并（N07）**：Context 2.0、Proactive、事件服务、调度引擎、`POST /control/stop` 等 23 个提交的后端能力运行时不可用；前端未建任何虚假入口，待后端合入并给出 HTTP 契约后再接入；若后端先合 `ua-2` 再合本分支，建议复核 Context 2.0 的 `task/memory`/`task/lifecycle` 事件是否需要在 `chat.ts` 增加注记（当前 `main` 不产生这些事件）。
10. **技术债**：`App.tsx` 由 1029 行增至 1062 行（新增 `approvalMetaRef`/审批门控/`GoalBar task` 编排），后续建议抽 `useApprovals` / `useGoalEditor` 等 hooks；`frontend/e2e/fe03_e2e.py` 1393 行可拆分为场景模块；`dist` >500kB 提示为既有告警。
11. **未改变的范围**：后端 `src/**` 零修改；未启动 Live2D/桌宠/语音/ESP32/视觉改版；未合并 `main`；他人未提交 `cli.py`/`tui.py` 未触碰。

---

## 11. 后端 Agent B 待实施清单（按优先级汇总）

> 详细契约见第 6.2 节（历史缺口）与第 7 节（新发现）。均为**建议**，最终接口命名/结构由后端决策；前端不改后端源码、不伪造能力。

| 优先级 | 编号 | 需求摘要 | 关联验收/阻塞 |
| --- | --- | --- | --- |
| **P0** | APPROVAL-META-01 + N01/N03 | `/approvals` 项补 `must_confirm`、`rememberable`、`requested_at`；`GET /sessions/{id}` 合并运行中内存事件（或 `?live=1` / 返回 `pending_approvals`） | 解除 E2E-02 `must_confirm` 弹窗子项 BLOCKED |
| **P0** | N02 | `/stream` 断连不取消进行中的 turn（或将待审批持久化并支持断线后裁决/恢复）；重开页面可恢复待审批 | 解除 E2E-02 页面刷新恢复 BLOCKED |
| **P0** | APPROVAL-PUSH-01 | `/notices` 推送结构化 `task/approval-requested` / `task/approval-decided` | 审批即时到达、多端同步；可替代轮询 |
| **P0** | EVENT-STREAM-01 | `/stream` 转发 `goal/change`、`todo/update`、`approval/asked|decided`、`developer/message`（或 `/notices` 推 `session/event`） | GoalBar/Todo/审批/续跑实时更新 |
| **P0** | TASK-PAUSE-01 / TASK-RESUME-01 | `POST /sessions/{id}/goal/pause`、`/goal/resume`（CAS + 409 code） | 用户侧暂停/恢复后台目标 |
| **P0** | TASK-CANCEL-01 | 取消范围覆盖后台驱动轮次（`scope=turn|driver|all` 或 `/goal/cancel`） | 后台任务用户控制 |
| **P1** | TASK-LIST-01 | `GET /tasks?status=&limit=&cursor=` 跨会话聚合 | 任务中心规模化、减少 N+1 |
| **P1** | TASK-RECOVER-01 | `GET /sessions/{id}` 增 `recovery`（或独立接口） | 逐工具「结果未知」提示 |
| **P1** | TASK-SUBAGENT-01 | `GET /sessions/{id}/subagents` | 子代理归属与进度 |
| **P1** | NOTICE-BG-01 / JOB-API-01 | `/notices` 结构化 `task/changed`、`job/state`；`GET /jobs` | 后台任务事件与作业查询 |
| **P1** | NOTICE-HIST-01 | `GET /notices/history`、`POST /notices/ack`，通知帧带 `id/at` | 通知中心持久化/未读 |
| **P1** | SSE-RESUME-01 | `/stream`、`/notices` 帧带 `id`，支持 `Last-Event-ID`/`after_seq` 补发 | 断线增量续传 |
| **P1** | SETTINGS-BUDGET-RAW-01 | `GET /settings` 增 `llm_budget` 原始值（`null` 表示未显式配置） | 设置页预算预填 |
| **P1** | N04 | 前台用户轮次 turn 收尾时持久化程序核验结果（`goal/change verify`） | `goal.verification` 与 `task` 投影一致、历史回放持久一致 |
| **P1** | N05 | `goal/acceptance` 修订已完成目标后重设相位/可驱动，或增 `POST /goal/reverify`；统一修订响应含 `{goal, task}` | 修订后自动重新核验/续跑 |
| **P2** | N06 | `POST /goal/confirm` 非 complete 目标统一返回 409 `{code:"GOAL_STATE_CONFLICT", …}` | 错误契约一致性 |
| **P2** | ATTACH-01 | 附件上传端点 + `/stream`/`/messages` `attachments` 字段 | 多模态附件 |
| **P2** | SCHEDULE-01 | `/reminders` 列表/创建/取消 | 提醒/计划管理界面 |
| **P2** | MEMORY-01 / EXPERIENCE-01 | `/memories`、`/experiences` 查询/管理接口 | 记忆与经验管理界面 |
| **P2** | N07（需后端决策） | `workbuddy/ua-2` 合入 `main` 并为 Context 2.0 / Proactive / 调度 / 新工具 / `POST /control/stop` 暴露 HTTP 契约 | 未合并能力接入的前置条件 |

---

## 12. 是否具备合并条件

**结论：本阶段前端交付具备合并条件；建议独立审阅通过后，将 `fe/agent-c-fe03`（`7815b6b` + `e92362c` + 本报告提交，基于 `2ef8d69`）合并入 `main`。当前按任务书未合并，等待独立审阅与合并授权。**

依据：

1. **基线清晰、无越界**：分支基于 `2ef8d69` 增量提交，仅修改 `frontend/src/**`、`frontend/tests/**`、`frontend/e2e/fe03_*.py` 与本报告；后端 `src/**` 零改动；未触碰 `cli.py`/`tui.py`；未合并 `main`；未改用户正式配置与真实数据。
2. **自动化全绿**：`tsc -b` 0 error；Vitest 12 文件 157 例全通过；oxlint 0 error；`npm run build` 成功；对齐回归 33/33；界面回归 27 图 0 错 0 溢出；API 回归（隔离/防重/重启）10/10；SSE 断线重连 PASS。
3. **四项核心 E2E**：最终全量 run `fe03-final` **103 checks / 0 failed / 2 blocked / 20 截图 / 0 console error**，`llm-proxy.jsonl` 60 次真实模型调用全部 200：
   - E2E-01 后台真实持续运行：**FULL**；
   - E2E-02 实时审批与权限：主流程 **FULL**（允许/拒绝/超时/只读/收窄/后台强制逐次确认 + 安全底线），2 个后端缺口子项标 `BLOCKED` 且已给出接口需求；
   - E2E-03 真实任务完成核验：**FULL**（程序通过/未通过/虚假声明/冲突/人工确认/UI 一致）；
   - E2E-04 真实模型切换与连续性：**FULL**（两个真实模型均真实调用，session/goal/Todo/历史/上下文/工具/推进连续）。
4. **18 项历史 API 缺口已逐项复核并整理**（第 6 节），仍缺项均已给出业务场景、建议接口、请求/响应、权限、前端依赖与优先级；新发现 7 项（N01–N07）已列明并归并优先级（第 7、11 节）。
5. **前端对后端缺口的处理如实、安全**：不伪造已完成/已核验；完成声明未通过核验必显示「已声明完成（未通过核验）」；`must_confirm` 安全门控已落地并有单测 + E2E 证据（全自动档 `decided=[]`）；两处 `BLOCKED` 未以任何形式冒充通过。

**合并后建议关注**：后端 Agent B 实施 P0 项（`APPROVAL-META-01`/N01/N03、N02、`APPROVAL-PUSH-01`、`EVENT-STREAM-01`、`TASK-PAUSE/RESUME/CANCEL-01`）后，FE-03 两个 `BLOCKED` 子项需复测转 PASS（前端已具备消费能力）；若 `ua-2` 先合入 `main`，建议复核其新事件/新工具在 `chat.ts` 的注记需求。
