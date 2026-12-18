# UniversalAgent FE-04 产品接口层建设与前后端全面集成 报告

> 角色：UniversalAgent 产品接口与前端开发 Agent（Agent C）。
> 范围：`frontend/**`、`src/universal_agent/interfaces/api/**`、`tests/` 下 HTTP API/SSE/契约/前后端集成测试、`development_plan/` 报告与必要配置；`agent/**`、`extensions/**`、`security/**`、`platform/**`、`product/**` 仅只读分析，未修改任何业务实现。
> 本阶段一次性交付本综合报告（14 节），等待独立审阅及合并授权；未擅自合并 `main`。

---

## 1. Git 基线、Worktree 与提交记录

### 1.1 仓库、分支与 Worktree

| 项 | 值 |
| --- | --- |
| 主干 `main`（只读，未改动） | `27d48d22b`（merge: 合并 UA-1 最终候选版本 + 工程效率规范 v2） |
| 上一阶段分支 `fe/agent-c-fe03` | `ed58f5b52`（FE-04 的直接基线；**尚未**并入 `main`） |
| Agent B 候选 `workbuddy/ua-2` | `d89193abb`（未合 main） |
| Agent B 候选 `workbuddy/ua-2-heartbeat` | 集成所用提交 `88ee57ab7`（分支当前 HEAD 已前进到 `fe76b82`，集成验证以 `88ee57a` 为准） |
| 正式开发分支 | `fe/agent-c-product-api`，Worktree `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/fe-04` |
| 隔离集成分支（仅验证用） | `fe/agent-c-ua2-integration`，Worktree `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/fe-04-ua2` |
| 当前 HEAD | `00e8ee0d5`（工作区干净，`dirty=false`） |

`fe/agent-c-product-api` 相对主题分支的祖先链：`main@27d48d2` →（FE-00/01/02、FE-Backend-Alignment、FE-03）→ `ed58f5b` → 本阶段 7 个提交；`main..HEAD` 共 17 个提交（其中 `ed58f5b` 之前的 10 个为前序阶段提交，本次未重写历史）。

### 1.2 本阶段提交记录（分支 `fe/agent-c-product-api`，7 个提交，全部在 2026-12-18）

| 提交 | 类型 | 内容 |
| --- | --- | --- |
| `24ae729` | feat(fe04) | 产品接口层：任务聚合/控制/恢复/子代理、审批元信息与推送、事件白名单回放、通知历史、记忆与经验、提醒/作业/运行信息、UA-2 特性探测路由（7 个后端文件，新增 61 路由） |
| `9ed77d4` | test(fe04) | 产品接口层集成测试 12 例（`tests/e2e/test_fe04_product_api.py`）+ 契约纯函数测试 10 例（`tests/integration/test_fe04_contracts.py`） |
| `763bf6c` | feat(fe04) | 前端接入产品接口层：任务中心、审批门控与推送、SSE 事件回放与 `id`、通知历史、统一操作台（记忆/经验/调度与提醒/后台作业/运行与上下文）、Inspector、client 降级 |
| `3e09636` | test(fe04) | 前端 FE-04 单测与集成测试（`fe04.test.tsx`/`fe04Client.test.ts`/`fe04Ops.test.tsx`/`fe04TaskService.test.ts` 及既有测试更新），Vitest 16 文件 190 例 |
| `6712f75` | fix(fe04) | 修复任务中心轮询覆盖完整详情；旧后端 SPA 回退页识别为接口不可用并如实降级；操作台弹窗补充无障碍名称；新增 client 单测（Vitest 191 例） |
| `683adcf` | test(fe04) | 真实后端+模拟模型的 E2E-01..E2E-12 验收脚本 `frontend/e2e/fe04_e2e.py` 与 OpenAI 兼容脚本模型 `fe04_mock_llm.py` |
| `00e8ee0` | chore(fe04) | E2E 脚本通过全仓 `ruff check`/`ruff format`（移除无效 noqa、修未使用变量与循环闭包绑定，仅 `frontend/e2e/*.py` 6 个文件） |

### 1.3 隔离集成分支（未混入正式分支历史）

`fe/agent-c-ua2-integration`（worktree `fe-04-ua2`）：

- `5084708` Merge commit `88ee57a`（将 UA-2 候选 `workbuddy/ua-2-heartbeat@88ee57a` 合并到 FE-04 源码 `3e09636`）
- `184dbb5` test(fe04-integration): UA-2 候选后端隔离集成验证（新增 `tests/e2e/test_fe04_ua2_integration.py` 190 行，仅该分支拥有）

说明：`fe-04` 正式分支的 `src/**` 自 `3e09636` 之后未再变化（`git diff 3e09636..HEAD -- src` 为空），后续 3 个提交只涉及 `frontend/**` 与 E2E 脚本；因此 E2E-09 在隔离 worktree 验证的 UA-2 后端 = 同一份 FE-04 产品接口层 + 合并后的 UA-2 运行时（该 worktree 的 `src` 相对 `3e09636` 为 +18478/−702，58 个文件，全部来自 UA-2 合并）。

### 1.4 变更规模（`ed58f5b..HEAD`，不含构建产物）

| 区域 | 文件数 | 行数 |
| --- | --- | --- |
| `src/universal_agent/interfaces/api/**` | 7 | +4778/−53（含新增 `routes_tasks.py` 624、`routes_memory.py` 581、`routes_ops.py` 1239、`product_views.py` 456、`product_support.py` 315，`app.py` +306） |
| `frontend/src/**` + `frontend/tests/**` | 26 | +5774/−126 |
| `frontend/e2e/*.py` | 6 | +3369/−281（新增 `fe04_e2e.py` 2150、`fe04_mock_llm.py` 285 及既有脚本 lint 清理） |
| `tests/e2e/test_fe04_product_api.py`、`tests/integration/test_fe04_contracts.py` | 2 | +1310 |

合计 41 文件 +13921/−460（其中 `fe03_e2e.py` 的大 diff 为 `ruff format` 重排）。相对 `main`：新增 61 路由、删除 0 路由、既有 36 路由全部保留。

---

## 2. 前后端能力增量矩阵

> 「main@27d48d2」为当前主干现状；「UA-2 候选」指 `workbuddy/ua-2-heartbeat@88ee57a` 在隔离 worktree 的运行结果；「FE-04 后端」为本阶段产品接口层；「FE-04 前端」为本阶段接入结果。矩阵只列本阶段涉及能力，不重复 FE-03 报告全表。

| # | 用户能力 | main@27d48d2 | UA-2 候选（88ee57a） | FE-04 后端（产品接口层） | FE-04 前端 | 验证 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 任务聚合列表/筛选/分页 | 无（仅逐会话投影） | 同 main（无 `/tasks`） | **新增** `GET /tasks?status=&goal_id=&limit=&cursor=`，有界扫描 400 会话，`truncated` 如实标注 | 任务中心优先走 `/tasks`，旧后端回退 legacy 组合并提示（`dataSource: api/legacy`） | 单测 `test_tasks_aggregate_*`、E2E-01、E2E-10 |
| 2 | 单任务完整详情 | 无（需前端拼 `/sessions/{id}`） | 同 main | **新增** `GET /tasks/{session_id}`（任务投影 + recovery 诊断 + 可执行动作 `actions`） | 任务详情展示目标/验收条件/轮次/核验结论/恢复诊断/动作按钮；轮询不再覆盖完整详情（`6712f75`） | 单测、E2E-01、E2E-02、E2E-12 |
| 3 | 目标暂停/恢复/清除（用户侧） | 无（仅模型工具 `update_goal`） | 同 main | **新增** `POST /sessions/{id}/goal/pause|resume|clear`，必须带 `goal_id`+`revision`（CAS，冲突 409 `GOAL_REVISION_MISMATCH`） | 任务详情按 `actions` 渲染暂停/恢复/清除，冲突后重新拉取 | 单测 `test_goal_pause_resume_clear_and_cas_conflicts`、E2E-02 |
| 4 | 目标重核验（用户侧） | 无 | 同 main | **新增** `POST /sessions/{id}/goal/reverify`（绕过旧快照重跑核验器并落盘 `goal/change`） | 任务详情 `待核验/未通过核验` 状态提供「重新核验」 | 单测 `test_goal_reverify_rejects_wrong_content_then_passes`、E2E-12 |
| 5 | 停止当前轮次 / 停止后台驱动 | `POST /sessions/{id}/cancel` 仅停前台在途轮次，后台驱动返回 `cancelled:false` | 同 main | **扩展** `/cancel` 可选 body `{scope:"turn"|"driver"|"all", reason?}`；无 body 保持旧形状 `{cancelled}` 兼容 | 任务中心「停止任务」按 scope 提示（取消轮次 / 停止后台驱动） | 单测 `test_cancel_legacy_shape_and_scope_driver_pauses_goal`、E2E-02、E2E-03 |
| 6 | 任务恢复诊断 | 无 HTTP（仅内部 `recovery_notes`） | 同 main | **新增** `GET /sessions/{id}/recovery`；`GET /tasks/{sid}` 同时内嵌 `recovery` | Inspector 恢复诊断区块（需要修复/挂起轮次/未定论工具/可恢复动作） | 单测、E2E-01 详情断言 |
| 7 | 子代理列表 | 无（仅 `parent_session` 字段） | 同 main | **新增** `GET /sessions/{id}/subagents`（按 `parent_session` 关系投影子会话任务 + 摘要 + 工具调用数） | 任务详情子代理分组 | 单测、前端类型与客户端方法 |
| 8 | 审批元信息（`must_confirm`/`rememberable`/超时） | `GET /sessions/{id}/approvals` 仅 5 字段（无元信息） | 同 main | **补齐** `approval_id/session_id/requested_at/timeout_at/must_confirm/rememberable/arguments(脱敏)`；`must_confirm=true` 强制 `rememberable=false`，禁止自动批准 | 审批弹窗三态门控：可记忆 / 必须逐次确认 / 元信息未知（保守）；超时倒计时；全自动档位不自动批准 `must_confirm` | 单测 `test_approval_metadata_fields_and_cross_session_isolation`、契约 4 例、E2E-04、E2E-05、E2E-10 |
| 9 | 审批推送到任意页面 | 无（`/notices` 仅 `agent/notice`） | 同 main | **新增** 通知总线事件 `task/approval-requested`、`task/approval-decided`（含 `session_id`，随 `/notices` SSE 下发）并写入通知历史；前端另保留轮询降级 | `App.tsx` 按事件触发即时刷新审批/会话列表；通知中心展示审批通知 | 单测、E2E-04、E2E-05 |
| 10 | 通知历史与已读 | 无 | 同 main | **新增** `GET /notices/history?since=&limit=`（进程内有界 200 条，`persistent:false` 如实标注）、`POST /notices/ack`（`last_id`） | 通知中心优先读后端历史并显示未读；旧后端回退页内记录并标注；`persistent:false` 提示不假装持久化 | 单测 `test_notice_history_bounded_summaries_and_since`、E2E-04、E2E-10 |
| 11 | 会话事件回放 | 无（仅 `GET /sessions/{id}` 原始事件） | 同 main | **新增** `GET /sessions/{id}/events?after_seq=&limit=`，严格白名单 + 载荷脱敏，返回 `{events, latest_seq, has_more}` | 聊天页/任务页用产品事件视图重建；内部事件不外泄 | 单测 `test_session_events_replay_is_whitelisted_and_sanitized`、契约 4 例、E2E-06 |
| 12 | 会话事件 SSE 与断线续传 | 仅 `/stream`（无 `id`、无 `Last-Event-ID`） | 同 main | **新增** `GET /sessions/{id}/events/stream`：每帧 `id: <seq>`，支持 `?after_seq=` 与 `Last-Event-ID`，只发白名单事件 | `stream.ts::streamSessionEvents` 记录 `lastSeq` 并在重连时带 `after_seq` | 单测、E2E-06 |
| 13 | 后台作业（shell 句柄） | 无 HTTP（仅内部 `JobManager`） | 同 main | **新增** `GET /jobs`、`POST /jobs/{id}/cancel`（本进程 shell 句柄，进程内非持久化） | 操作台「后台作业」面板可查看并终止真实作业 | 单测 `test_reminders_crud_and_jobs_inventory`、E2E-03 |
| 14 | 提醒（定时） | 无 HTTP（仅 `reminder_*` 工具） | 同 main | **新增** `GET/POST/PATCH/DELETE /reminders`（走既有 `ReminderScheduler` 服务） | 操作台「调度与提醒」面板：列表/创建/取消 | 单测、E2E-09 |
| 15 | 长期记忆管理 | 无 HTTP | 同 main（存储层已有服务） | **新增** `GET/POST/PATCH/DELETE /memories`（列表 `kind/scope/q/include_inactive/limit/cursor`；写仅回环） | 操作台「记忆」面板：搜索/类型/作用域筛选、详情弹窗、写入与删除 | 单测 `test_memory_crud_scope_and_loopback_guard`、E2E-08 |
| 16 | 经验（候选/确认/否决） | 无 HTTP | 同 main | **新增** `GET/POST/PATCH/DELETE /experiences` + `POST /experiences/{id}/confirm|reject` + `GET /experiences/{id}?trace=true`（来源追溯只给事件序号与类型，不回正文） | 操作台「经验」面板：状态/类型/作用域筛选、写入、确认/否决、来源与证据弹窗 | 单测 `test_experience_lifecycle_and_reviews`、E2E-08 |
| 17 | 运行信息与能力画像 | 无 | 无 | **新增** `GET /runtime/info`：`backend`（main/ua-2）、`features` 能力表、`llm_budget`、`notice_bus`、`workspace` | 操作台「运行与上下文」面板：后端标识、能力可用/不可用列表、设置预算视图 | 单测 `test_runtime_info_settings_budget_and_ua2_degrade`、E2E-09 |
| 18 | 设置原始预算字段 | `GET /settings` 仅解析后的 `token_guard` | 同 main | **扩展** `GET/PATCH /settings` 追加 `llm_budget{context_window, max_output_tokens, safety_margin_tokens, source, enabled, reason, effective_input_budget, output_reserve}` | 设置页预算预填可读取当前配置 | 单测、E2E-11（预算视图见测试） |
| 19 | 会话任务记忆 / 上下文诊断 | 无 | UA-2 提供 `context_2_0` 任务记忆 | **新增** `GET /sessions/{id}/task-memory`、`GET /sessions/{id}/context`：main 后端返回 `context_2_0:false` 的只读结构（不 503），UA-2 返回真实数据 | 运行面板只读展示任务记忆与上下文诊断（不含提示词正文） | 单测 `test_session_task_memory_and_context_on_old_backend`、E2E-09 |
| 20 | 调度 / 事件规则 / 心跳 / 主动服务 | 无 | UA-2 运行时已具备服务 | **新增只读适配路由**（`/schedules*`、`/triggers`、`/events/rules*`、`/proactive/*`、`/heartbeat/*`）；服务未装配时统一 503 `FEATURE_UNAVAILABLE{feature,message}` | 调度面板按 `runtime/info` 决定可用或如实显示「未装配/不可用」，不模拟数据 | 单测（503 降级）、E2E-09（main 降级 + UA-2 全可用） |
| 21 | 附件上传/下载 | 无 | 无 | **新增** `POST /sessions/{id}/attachments`（base64、MIME/大小/名称校验、仅回环）、`GET /sessions/{id}/attachments/{attachment_id}` | 客户端方法与类型就绪；**不做发送入口**（后端 `/messages`、`/stream` 尚不接受附件引用，`multimodal_send:false`） | 单测 `test_attachment_upload_download_and_validation` |
| 22 | 托管作业队列 | 无 | 无 | 无（`features.managed_jobs=false` 如实声明） | 运行面板显示不可用 | E2E-09 |
| 23 | 统一操作台入口 | 无（记忆/经验/调度/作业/运行无界面） | 同 main | — | **新增** 操作台视图（`view=ops`，顶栏入口）：5 个标签页「记忆 / 经验 / 调度与提醒 / 后台作业 / 运行与上下文」 | E2E-08、E2E-09、E2E-10 |
| 24 | 旧后端兼容降级 | — | — | 新增路由在旧后端不存在时，前端识别 SPA 回退 HTML/404/405/501 并给出可读「接口未提供/能力不可用」提示；任务中心回退 legacy 组合并明示；不伪造数据 | `client.ts` 新增 `ENDPOINT_UNAVAILABLE` 与 `isEndpointUnavailable`；面板按能力隐藏空态假文案 | 单测 `fe04Client.test.ts`、E2E-10 |

---

## 3. 18 项历史缺口处理结果

> 编号与优先级沿用 FE-03 报告第 6 节。核对基线 `main@27d48d2`（本阶段未改 `main`、未改 Agent 核心）；本阶段在**产品接口层**补齐，全部只做适配（调用既有服务/事件投影/查询），未重写状态机、调度器、权限裁决、存储、执行器或核验器。

| 编号 | 优先级 | 处理结论 | 实现位置 | 测试 / E2E 证据 |
| --- | --- | --- | --- | --- |
| TASK-PAUSE-01 | P0 | **已解决** | `routes_tasks.py` `POST /sessions/{id}/goal/pause`（CAS，调既有目标服务） | 单测 `test_goal_pause_resume_clear_and_cas_conflicts`；E2E-02 UI 点击暂停→相位 `paused`、刷新保持 |
| TASK-RESUME-01 | P0 | **已解决** | `routes_tasks.py` `POST /sessions/{id}/goal/resume` | 单测同上；E2E-02 UI 点击恢复→相位 `active` |
| TASK-CANCEL-01 | P0 | **已解决** | `routes_tasks.py` `POST /sessions/{id}/cancel` 扩展 `scope=turn|driver|all`（无 body 保持旧回执形状）；driver 取消经既有驱动停止入口 | 单测 `test_cancel_legacy_shape_and_scope_driver_pauses_goal`；E2E-02（停轮次）、E2E-03（停后台驱动→目标 paused） |
| APPROVAL-META-01 | P0 | **已解决** | `app.py` 审批代理 `pending_payloads` + `product_views.approval_payload`：`approval_id/session_id/requested_at/timeout_at/must_confirm/rememberable`，参数经 `redact_value` 脱敏；`must_confirm=true` 永不 `rememberable` | 单测 `test_approval_metadata_fields_and_cross_session_isolation`；契约 4 例；E2E-04（全自动档不自动批准、无「本会话全部允许」、两次均弹出）；E2E-10（旧后端缺字段按元信息未知保守） |
| APPROVAL-PUSH-01 | P0 | **已解决** | `app.py` `_notify` → 通知总线事件 `task/approval-requested` / `task/approval-decided`（`product_support.py` 常量 + `NoticeHistory` 摘要），超时裁决也发 decided(`by=timeout`) | 单测、E2E-04（通知中心展示后端审批历史）；前端保留轮询降级 |
| EVENT-STREAM-01 | P0 | **已解决** | `routes_tasks.py` `GET /sessions/{id}/events` + `/events/stream`；白名单 `product_views.PRODUCT_EVENT_TYPES` 含 `goal/change`、`todo/update`、`approval/asked`、`approval/decided`、`developer/message`、`task/lifecycle`、`task/memory` 等 19 类；`system/message`、`session/created`、`step/end` 永不外发 | 单测 `test_session_events_replay_is_whitelisted_and_sanitized`；契约 `test_event_whitelist_excludes_internal_events` 等；E2E-06（原始事件含内部事件 `session/created/step/end/system/message`，回放 0 泄漏） |
| TASK-LIST-01 | P1 | **已解决** | `routes_tasks.py` `GET /tasks`（有界扫描、筛选、偏移分页、`truncated`）+ `GET /tasks/{sid}` | 单测 `test_tasks_aggregate_filter_paginate_and_errors`；E2E-01（聚合、`?status=paused`、排除无目标、详情） |
| TASK-RECOVER-01 | P1 | **已解决** | `routes_tasks.py` `GET /sessions/{id}/recovery`；`GET /tasks/{sid}` 内嵌 `recovery` | 单测；E2E-01 详情含恢复诊断；前端 Inspector 展示 |
| TASK-SUBAGENT-01 | P1 | **已解决** | `routes_tasks.py` `GET /sessions/{id}/subagents`（基于 `meta.parent_session`，**只读**） | 单测；前端任务详情子代理区块 + 客户端方法 |
| NOTICE-BG-01 | P1 | **已解决** | `product_support.py` 通知事件 `task/changed`、`schedule/changed`、`task/approval-*` 与既有 `agent/notice` 并存；`App.tsx` 按帧类型刷新任务/通知/调度 | 单测 `test_notice_stream_events_cover_product_push`；E2E-04、E2E-05 |
| JOB-API-01 | P1 | **已解决**（本进程 shell 句柄口径；托管作业队列不在本阶段范围） | `routes_ops.py` `GET /jobs`、`POST /jobs/{id}/cancel` | 单测 `test_reminders_crud_and_jobs_inventory`；E2E-03（真实 `ping` 作业出现并可终止）；`managed_jobs=false` 如实声明 |
| NOTICE-HIST-01 | P1 | **已解决**（进程内有界缓冲；持久化归后端 TASK-09） | `routes_ops.py` `GET /notices/history`、`POST /notices/ack`；`product_support.NoticeHistory(maxlen=200)`；响应 `persistent:false` 与说明 | 单测 `test_notice_history_bounded_summaries_and_since`；E2E-04；前端通知中心以 `historyAvailable`/`persistent` 如实标注 |
| SSE-RESUME-01 | P1 | **已解决**（会话事件流；既有 `/stream` 未改语义） | `routes_tasks.py` `/events/stream`（`id:`/`after_seq`/`Last-Event-ID`）；`frontend/src/core/api/stream.ts` 记录 `lastSeq` | 单测、E2E-06（`after_seq` 与 `Last-Event-ID` 均只返回增量 `[5,7]`） |
| SETTINGS-BUDGET-RAW-01 | P1 | **已解决** | `product_views.settings_with_budget` 为 `GET/PATCH /settings` 追加 `llm_budget`（`context_window/max_output_tokens/safety_margin_tokens/source/...`） | 单测 `test_runtime_info_settings_budget_and_ua2_degrade`；E2E-11 经 `PATCH /settings` 切换模型验证 |
| MEMORY-01 | P2 | **已解决** | `routes_memory.py` `/memories` 列表（`kind/scope/q/include_inactive/limit/cursor`）、创建、详情、PATCH、DELETE；写仅回环（403 `LOCAL_LOOPBACK_ONLY`），只调用既有记忆存储服务 | 单测 `test_memory_crud_scope_and_loopback_guard`；E2E-08（列表/搜索/类型筛选/详情） |
| EXPERIENCE-01 | P2 | **已解决** | `routes_memory.py` `/experiences` 列表（`status/exp_type/scope`）、创建、详情（`trace=true` 来源追溯）、PATCH、confirm/reject、DELETE | 单测 `test_experience_lifecycle_and_reviews`；E2E-08（列表、状态筛选、来源与证据弹窗） |
| SCHEDULE-01 | P2 | **已解决** | `routes_ops.py` `/reminders` CRUD（走既有 `ReminderScheduler`）；另提供 `/schedules`、`/triggers`、`/events/rules`、`/proactive/status|decisions`、`/heartbeat/*` 只读/管理适配（仅 UA-2 服务存在时可用，否则 503 `FEATURE_UNAVAILABLE`） | 单测、E2E-09（main 不可用降级 + UA-2 可用 + 真实创建/取消提醒） |
| ATTACH-01 | P2 | **PARTIAL**：上传/下载接口与校验已补齐；**发送侧**（随消息携带附件、多模态发送、界面附件入口）依赖后端 `/messages`、`/stream` 支持 `attachments`，当前 `multimodal_send=false`，前端不做假入口 | `routes_tasks.py` `POST/GET /sessions/{id}/attachments`；`client.ts::uploadAttachment` | 单测 `test_attachment_upload_download_and_validation`；依赖清单见第 12 节 |

**汇总**：17 项 FULL（P0 6/6、P1 8/8、P2 3/4），1 项 PARTIAL（ATTACH-01，发送侧与界面依赖后端多模态发送）。无「需求失效」项。

---

## 4. FE-03 新发现问题处理

> 来源：FE-03 报告第 7 节 N01–N07（真实执行暴露的契约缺口/缺陷）。本阶段以「接口层适配 / 前后端一致 / 不臆造」原则逐项处理，属于 Agent 核心语义的事项不越权修改，记录在案并列入第 12 节依赖清单。

| 编号 | FE-03 现象 | 本阶段处理 | 当前状态 |
| --- | --- | --- | --- |
| N01 | 待审批瞬间 `GET /sessions/{id}` 读不到内存事件，`/approvals` 无 `must_confirm` → 逐次确认标记缺失 | `/approvals` 代理层从审批请求对象读取 `must_confirm`/`rememberable`/超时（执行器登记 `pending_meta`），响应完整元信息；`/sessions/{id}` 的 `pending_approvals` 同样来自待审批登记表 | **已解决**（E2E-04 全自动档不自动批准、真实弹窗显示「必须逐次确认」） |
| N02 | 刷新/网络抖动导致 `/stream` 断开 → 后端取消在途 turn | 属于 Agent 生命周期既有语义，**未改动**（权限边界内不可改）；前端接入 `/events` 回放 + `after_seq` 续传；E2E-05 改用带外 `POST /messages` 驱动轮次，页面作观察者/审批者，验证刷新/多页面/超时恢复 | **转后端决策**（第 12 节 D-05）；前端侧恢复路径 FULL |
| N03 | 运行中 `GET /sessions/{id}` 不返回内存事件尾部 | `/events/stream` 优先读取常驻会话日志（内存尾部）并可续传；`/events` 回放接口按 `seq` 增量；`/sessions/{id}` 的 `pending_approvals` 由登记表补齐 | **大部分缓解**；`?live=1` 语义留后端决策（第 12 节 D-06） |
| N04 | 前台用户轮次结束后 `task.completion_verified=true` 但 `goal.verification` 仍 `declared` | 前端 `verificationSummary` 已按「落盘快照优先、其次实时投影」统一推导并标记 `live:true`；仍建议后端在 turn 收尾落盘 verify 快照 | **前端已兜底**；后端依赖第 12 节 D-07（E2E-11 的「已完成（已核验）」即来自实时投影） |
| N05 | 修订验收条件后 `phase=complete` 且无重核验入口 | 产品接口层新增 `POST /sessions/{id}/goal/reverify`（用户侧重核验，重新执行既有核验器并落盘）；任务详情 `actions.reverify` 暴露可用性 | **已解决用户侧入口**；修订后自动回 `active` 仍归后端（第 12 节 D-08） |
| N06 | `/goal/confirm` 错误契约不统一（非 complete 目标 400） | 产品接口层对自身新增/扩展路由统一 409 `{code, message, current_goal_id, current_revision}`（`GOAL_REVISION_MISMATCH`/`GOAL_STATE_CONFLICT` 等）；既有 `/goal/confirm` 语义未改 | **部分处理**（新增路由统一；既有 confirm 保持原状，第 12 节 D-09） |
| N07 | UA-2 未合并能力无前端可消费 HTTP 契约 | 新增 `GET /runtime/info` 能力画像 + 只读适配路由（`/schedules*`、`/triggers`、`/events/rules*`、`/proactive/*`、`/heartbeat/*`、`/task-memory`、`/context`），服务未装配时 503 `FEATURE_UNAVAILABLE`；前端按能力如实显示可用/不可用 | **已解决**（在隔离集成 worktree 上验证 UA-2 可用、main 如实降级，E2E-09） |

**FE-03 之后的新 E2E 过程中额外发现并修复的真实前端缺陷（提交 `6712f75`）**：

1. 任务中心 8s 轮询会用列表项覆盖正在查看的完整详情（丢 `recovery/recovery.notes` 等）→ 改为保留同会话详情，轮询时同时刷新完整详情；`loadMore` 过滤补 `driver_inflight`。
2. 旧后端对未知 GET 路径回退 SPA（`200 text/html`），`client.ts::request` 直接 `response.json()` 抛出 `Unexpected token '<'` 展示给用户 → 解析失败时抛 `ApiError(ENDPOINT_UNAVAILABLE)` 可读提示，新增 `isEndpointUnavailable`；调度面板把接口不可用归为 reminders 不可用；记忆/经验空列表提示在出错时隐藏。
3. 记忆详情、经验来源弹窗缺无障碍名称 → 补 `aria-label`（`role="dialog"`）；Playwright 角色查询也因此可用。

---

## 5. 新增及修改 API 清单

### 5.1 新增路由（61 个，全部仅本机回环；写接口要求回环）

**任务与事件（`src/universal_agent/interfaces/api/routes_tasks.py`，13 个注册，其中 `/sessions/{id}/cancel` 为既有路由扩展）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/tasks` | 任务聚合列表：`status`、`goal_id`、`limit`(1..200，默认 50)、`cursor`；返回 `{items, total, next_cursor, truncated, scanned, ...}` |
| GET | `/tasks/{session_id}` | 任务详情（聚合视图 + `recovery` 诊断） |
| POST | `/sessions/{session_id}/goal/pause` | 暂停目标（CAS：`goal_id`+`revision`） |
| POST | `/sessions/{session_id}/goal/resume` | 恢复目标（CAS） |
| POST | `/sessions/{session_id}/goal/clear` | 清除目标（CAS） |
| POST | `/sessions/{session_id}/goal/reverify` | 重跑核验器（`goal_id`+`revision`） |
| POST | `/sessions/{session_id}/cancel` | **扩展**：可选 `{scope: "turn"|"driver"|"all", reason?}`；无 body 保持旧形状 |
| GET | `/sessions/{session_id}/subagents` | 子代理列表（只读） |
| GET | `/sessions/{session_id}/recovery` | 恢复诊断（`{session_id, task, recovery}`） |
| GET | `/sessions/{session_id}/events` | 事件回放：`after_seq`(≥-1)、`limit`(1..2000)；返回 `{session_id, latest_seq, after_seq, has_more, events}` |
| GET | `/sessions/{session_id}/events/stream` | 会话事件 SSE：`after_seq`、`follow`；帧带 `id: <seq>`，支持 `Last-Event-ID` |
| POST | `/sessions/{session_id}/attachments` | 附件上传（base64，MIME/大小/名称校验） |
| GET | `/sessions/{session_id}/attachments/{attachment_id}` | 附件下载（`view-<16hex>` ID 校验） |

**记忆与经验（`routes_memory.py`，12 个）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/memories` | 列表：`kind`、`scope`、`q`(≤500)、`include_inactive`、`limit`(1..500)、`cursor` |
| POST | `/memories` | 创建：`{text, tags, kind: fact|rule|preference, scope?, supersedes?}`（201） |
| GET | `/memories/{memory_id}` | 详情（含 `active`、作用域、来源与事件记录） |
| PATCH | `/memories/{memory_id}` | 修改 `text/tags/kind` |
| DELETE | `/memories/{memory_id}` | 删除（墓碑，`active=false`） |
| GET | `/experiences` | 列表：`status: candidate|confirmed|rejected`、`exp_type`、`scope`、`limit`、`cursor` |
| POST | `/experiences` | 创建（201，新写入一律 candidate）：`{text, type, conditions, applies_to, observed, inference, tags, scope}` |
| GET | `/experiences/{memory_id}` | 详情；`?trace=true` 返回来源事件序号与类型（不回事件正文） |
| PATCH | `/experiences/{memory_id}` | 修改（不改变状态机） |
| POST | `/experiences/{memory_id}/confirm` | 确认（状态机裁决，否决后不可复活） |
| POST | `/experiences/{memory_id}/reject` | 否决 |
| DELETE | `/experiences/{memory_id}` | 删除（墓碑） |

**运维与能力探测（`routes_ops.py`，37 个）**

| 分组 | 方法与路径 |
| --- | --- |
| 运行时 | `GET /runtime/info` |
| 通知 | `GET /notices/history`、`POST /notices/ack` |
| 后台作业 | `GET /jobs`、`POST /jobs/{job_id}/cancel` |
| 提醒 | `GET /reminders`（`include_done`）、`POST /reminders`、`PATCH /reminders/{reminder_id}`、`DELETE /reminders/{reminder_id}` |
| 心跳（UA-2 服务） | `GET /heartbeat/status`、`GET/POST /heartbeat/tasks`、`GET/PATCH /heartbeat/tasks/{task_id}`、`POST /heartbeat/tasks/{task_id}/pause|resume|cancel|run-now|autonomy` |
| 调度（UA-2 服务） | `GET /schedules`、`GET /schedules/{schedule_id}`、`POST /schedules/{schedule_id}/pause|resume|cancel`、`GET /triggers`、`GET /schedules/{schedule_id}/triggers` |
| 事件规则（UA-2 服务） | `GET /events/rules`、`GET /events/rules/{rule_id}`、`POST /events/rules/{rule_id}/pause|resume|cancel`、`GET /events/triggers` |
| 主动服务（UA-2 服务） | `GET /proactive/status`、`GET /proactive/decisions`、`GET /proactive/decisions/{decision_id}` |
| 上下文只读 | `GET /sessions/{session_id}/task-memory`、`GET /sessions/{session_id}/context` |

### 5.2 修改的既有路由（36 个既有路由全部保留，以下为有行为/结构增强的）

| 方法 | 路径 | 变更 |
| --- | --- | --- |
| GET | `/sessions/{session_id}/approvals` | 响应项保持 5 个旧字段并追加 `approval_id/session_id/requested_at/timeout_at/must_confirm/rememberable`；`arguments` 脱敏 |
| POST | `/sessions/{session_id}/cancel` | 可选 body `{scope, reason}`；调用 `resolve_for_session` 防跨会话；无 body 保持旧回执 `{cancelled}` |
| GET | `/sessions/{session_id}` | `pending_approvals` 从待审批登记表取完整元信息 |
| GET/PATCH | `/settings` | 追加 `llm_budget` 原始预算视图（原字段不变） |
| GET | `/notices` | 通知总线新增 `task/approval-requested`、`task/approval-decided`、`task/changed`、`schedule/changed` 事件（与 `agent/notice` 并存） |
| GET | `/sessions/{session_id}/stream` | 未改语义（仍为原对话流）；新增的事件回放走独立 `/events/stream` |

### 5.3 新增后端模块

| 文件 | 行数 | 职责 |
| --- | --- | --- |
| `product_views.py` | 456 | 契约纯函数：任务投影序列化、恢复视图、审批载荷脱敏、事件白名单 `PRODUCT_EVENT_TYPES`/`STREAM_CONTROL_EVENTS`、`sanitize_event_data`、`product_event_view`、`settings_with_budget`、`reverify_goal` |
| `product_support.py` | 315 | `ApiDeps` 注入、`NoticeHistory` 有界缓冲、通知事件常量与摘要、回环校验 `require_loopback`、错误构造（`FEATURE_UNAVAILABLE`/冲突/400）、`redact_value` 递归脱敏、异常映射 |
| `routes_tasks.py` | 624 | 任务聚合/控制/恢复/子代理/事件回放与 SSE/附件 |
| `routes_memory.py` | 581 | 记忆与经验 |
| `routes_ops.py` | 1239 | 运行时信息、通知历史、作业、提醒、心跳/调度/事件规则/主动服务适配、任务记忆与上下文 |

---

## 6. HTTP / SSE / 数据契约变化

1. **任务聚合契约**
   - `GET /tasks`：查询 `status`（枚举校验，非法 400 `INVALID_STATUS`）、`goal_id`、`limit`（1..200，默认 50）、`cursor`（整数偏移字符串，非法 400 `INVALID_CURSOR`）；响应 `{items:[TaskAggregateItem], total, next_cursor, truncated, scanned, ...}`；有界扫描 `_MAX_TASK_SCAN=400`，超出时 `truncated=true` 不静默丢数据；按 `updated_at` 倒序。
   - `TaskAggregateItem` 字段：`session_id, title, cwd, parent_session, created_at, updated_at, goal_id, objective, phase, task_status, drivable, reason, round_no, max_rounds, rounds_started, revision, blocker, completion_verified, verification_state, verification_source, verification_reason, pending_approvals, running, driver_inflight, open_turn, actions{pause,resume,clear,cancel_turn,cancel_driver,confirm,reverify}`；`GET /tasks/{sid}` 另含 `recovery`。
2. **目标控制契约（CAS）**：`GoalControlRequest{goal_id, revision(≥1), note?}`；`ReverifyRequest{goal_id, revision}`；版本/状态冲突统一 HTTP 409 `{detail:{code:"GOAL_REVISION_MISMATCH"|"GOAL_STATE_CONFLICT", message, current_goal_id, current_revision}}`；不匹配时不改状态。
3. **取消作用域**：`CancelRequest{scope: "turn"|"driver"|"all" = "all", reason?}`；`scope=turn` 只停当前在途轮次，`scope=driver` 只停后台驱动并避免误标完成，`all` 两者；无 body 兼容旧调用（`{cancelled}` 形状）。取消接口需回环。
4. **审批元信息契约**：`/approvals` 项为 `{approval_id, session_id, tool_call_id, tool, arguments(脱敏), danger, reason, must_confirm, rememberable, requested_at, timeout_at}`；`must_confirm=true` 时 `rememberable=false`（契约测试强制）；`must_confirm` 缺失（旧后端）前端按「元信息未知」保守门控。超时由后端按 `settings.approval_timeout_s` 裁决（`decided{approved:false, by:"timeout"}`）并清理待审批。
5. **会话事件回放契约**：`GET /sessions/{id}/events?after_seq=-1&limit=500` → `{session_id, latest_seq, after_seq, has_more, events:[{seq, ts, type, data}]}`；仅 19 类白名单事件；`system/message`、`session/created`、`step/end` 永不出现；`approval/asked`/`tool/call` 的 `arguments` 经 `redact_value` 脱敏；`developer/message` 移除 `message` 正文并标 `redacted:true`；`compaction`/`context/trimmed` 去正文；`llm/retry` 去 `message`。
6. **会话事件 SSE 契约**：`GET /sessions/{id}/events/stream?after_seq=-1&follow=true`，`Content-Type: text/event-stream`，每帧 `id: <seq>`、`event: <type>`（数据含 `seq/ts/type/data`）；断线后 `Last-Event-ID` 与 `after_seq` 等价；重连只补增量；流内补帧只补控制面事件（`STREAM_CONTROL_EVENTS`），不重复消息/工具数据。
7. **通知契约**：总线事件 `agent/notice`（既有）、`task/approval-requested`、`task/approval-decided`、`task/changed`、`schedule/changed`；`GET /notices/history?since=&limit=` → `{items:[{id, type, text, source, at, session_id, data}], last_id, ack_id, unread, persistent:false, note}`；`POST /notices/ack {last_id?}` → `{acked, last_id, unread}`。**明确不承诺持久化**（容量 200 条，进程内）。
8. **运行时能力画像**：`GET /runtime/info` → `{backend:"main"|"ua-2", features{...}, llm_budget, workspace, notice_bus, generated_at}`；`features` 含 `tasks/approvals/notices_push/notices_history/reminders/memories/jobs/managed_jobs/attachments/multimodal_send/subagents/task_recovery/event_replay/heartbeat/scheduler/event_rules/proactive/task_memory/context_2_0/runtime_lifecycle`。
9. **统一降级错误**：未装配能力返回 HTTP 503 `{detail:{code:"FEATURE_UNAVAILABLE", feature, message}}`；前端 `isFeatureUnavailable` 与 `isEndpointUnavailable`（404/405/501 或 SPA HTML 回退解析失败）分别处理「能力不可用」与「接口未提供」。
10. **设置预算视图**：`/settings` 原字段不变，追加 `llm_budget{context_window, max_output_tokens, safety_margin_tokens, source, enabled, reason, effective_input_budget, output_reserve}`。
11. **权限与错误**：新增写路由仅接受回环（`LOCAL_LOOPBACK_ONLY`，403）；未知会话 404；`cursor/status` 校验 400；所有冲突 409 带 `code/message`（`error_conflict`）；异常经 `http_error_from_exception` 映射。
12. **前端契约语义**：`ENDPOINT_UNAVAILABLE` 常量与 `isEndpointUnavailable()`；任务服务 `dataSource: "api"|"legacy"` 如实标明来源；通知中心 `persistent` 原样展示，不伪造持久化。

---

## 7. 新增和修复的前端功能

### 7.1 新增

| 模块 | 文件 | 功能 |
| --- | --- | --- |
| API 客户端 | `core/api/client.ts`（+515）、`core/api/stream.ts`（+55）、`core/contracts/types.ts`（+564） | 任务聚合/控制/恢复/子代理、事件回放、`streamSessionEvents`（`after_seq`/`Last-Event-ID`/`lastSeq`）、通知历史/ack、记忆/经验/提醒/作业/心跳/调度/事件规则/主动服务/运行时信息/任务记忆/上下文/附件上传；`ENDPOINT_UNAVAILABLE` 语义 |
| 任务中心 | `features/tasks/TaskCenter.tsx`（+372）、`taskService.ts`（+191）、`taskModel.ts`（+83） | 优先 `/tasks` 聚合（状态/搜索/分页/`truncated` 提示）；旧后端回退 legacy 并明示；详情动作（暂停/恢复/清除/重核验/确认/停轮次/停驱动）；恢复诊断；子代理；核验结论统一推导（待核验/未通过核验/已完成（已核验）） |
| 审批门控 | `features/chat/ApprovalDialog.tsx`（+112） | 元信息展示（审批 ID/发起/超时倒计时/剩余秒数）；`must_confirm` 必须逐次确认（隐藏「本会话全部允许」并解释原因）；元信息未知保守门控；超时后禁用按钮并等待后端同步；`ApprovalRequest` 类型扩展 |
| 通知中心 | `features/chat/NoticeCenter.tsx`（+164） | 优先读后端 `/notices/history`（未读计数、`acked`、`persistent:false` 如实提示、审批通知）；旧后端回退页内记录 |
| 统一操作台 | `features/ops/OpsCenter.tsx`（70）、`MemoryPanel.tsx`（429）、`ExperiencePanel.tsx`（418）、`SchedulePanel.tsx`（592）、`JobsPanel.tsx`（116）、`RuntimePanel.tsx`（300）、`styles/ops.css`（422） | 顶栏「操作台」入口与 5 个标签页：记忆（搜索/筛选/详情/写入/删除）、经验（状态/类型/作用域筛选、写入、确认/否决、来源与证据弹窗）、调度与提醒（提醒 CRUD + 调度/事件规则/心跳/主动服务，未装配如实降级）、后台作业（列表/终止）、运行与上下文（后端标识、能力表、模型预算、任务记忆与上下文诊断只读） |
| 集成 | `app/App.tsx`（+235）、`app/urlState.ts`、`features/chat/Sidebar.tsx`、`features/workspace/InspectorPanel.tsx`（+67） | `view=ops` 路由与 URL 状态；审批推送事件 `task/approval-requested/decided` 触发即时刷新；`task/changed`/`schedule/changed` 分发；后端能力探测与通知历史接入；Inspector 恢复诊断区块 |

### 7.2 修复（`6712f75`）

- 任务中心轮询覆盖完整详情（保留同会话详情，并同步刷新详情）；分页加载过滤保留 `driver_inflight` 的条目。
- `client.ts` 对 SPA 回退 HTML 的可读降级（`ENDPOINT_UNAVAILABLE`）；调度面板接口不可用归类；记忆/经验空列表提示在错误时不显示「没有符合条件的记忆/经验」。
- 记忆详情、经验来源弹窗补 `aria-label`（无障碍改进）。

### 7.3 保留与回归

React / TS / Vite / Client Core / AvatarStage / Design Tokens / 主题 / 鲸鱼娘皮肤 / 专业工作台 / 阿墨全部保留；既有 Vitest 测试文件全部通过（`components.test.tsx`、`app.test.tsx`、`fe03.test.tsx` 按新文案/新契约更新后通过，总 16 文件 191 例）；`real_backend_smoke` 风格视觉回归由既有测试与界面断言覆盖（本轮 E2E 24 图 0 console error）。

---

## 8. UA-2 候选依赖及兼容性

### 8.1 依赖与集成方式

| 项 | 内容 |
| --- | --- |
| 后端依赖提交 | `workbuddy/ua-2-heartbeat@88ee57a`（UA-2 候选最终验证提交；注意该分支 HEAD 已前进到 `fe76b82`，本阶段以 `88ee57a` 为验证对象） |
| 隔离验证方式 | 独立分支 `fe/agent-c-ua2-integration` + worktree `fe-04-ua2`，在其上 `5084708` 合并 `88ee57a` 到 FE-04 源码（`3e09636`），并 `184dbb5` 添加仅该分支的集成测试 `tests/e2e/test_fe04_ua2_integration.py` |
| 是否混入正式分支 | **否**。正式分支 `fe/agent-c-product-api` 的 `src/**` 与 `3e09636` 完全一致（`git diff 3e09636..HEAD -- src` 为空）；集成只用于 E2E-09 的 UA-2 后端验证与 UA-2 集成测试 |
| 启动与兼容 | 产品接口层通过 `ApiDeps` 注入与 `getattr(rt, "heartbeat"|"scheduler"|"proactive"|"events"|"lifecycle", None)` 探测 UA-2 运行时属性，**不 import UA-2 专属模块**；未装配时返回 503 `FEATURE_UNAVAILABLE` 或 `context_2_0:false` 只读结构，旧后端启动与关闭语义不变 |
| 契约测试 | `tests/e2e/test_fe04_ua2_integration.py`（集成分支）：验证 UA-2 运行时下 `/runtime/info` 声明 `backend:"ua-2"` 与能力开启、调度/事件规则/心跳/主动服务接口可用、任务记忆/上下文有数据、main 侧保持降级 |

### 8.2 兼容性结论

| 环境 | `runtime/info` 结果 | 前端表现 |
| --- | --- | --- |
| main 后端（FE-04 源码，无 UA-2 服务） | `backend:"main"`，`heartbeat/scheduler/event_rules/proactive/task_memory/context_2_0=false`，`managed_jobs=false`，`multimodal_send=false` | 调度面板对未装配区块显示「当前后端未装配…需要 UA-2 候选后端提供；界面如实降级，不模拟、不伪造数据」；运行面板显示能力可用/不可用；提醒/记忆/经验/作业/任务中心正常可用（E2E-09 前半） |
| UA-2 候选（隔离 worktree 合并 `88ee57a`） | `backend:"ua-2"`，上述 7 项均为 `true`（`managed_jobs/multimodal_send` 仍 `false`） | 调度、事件规则、心跳、主动服务面板全部可用（无不可用占位）；运行面板显示「后端 UA-2 候选」、任务记忆与 Context 2.0 视图（E2E-09 后半） |
| 旧后端 `main@27d48d2`（E2E-10） | 无 `/runtime/info` 等路由，未知 GET 返回 SPA `200 text/html` | 任务中心回退 legacy 并提示「当前后端未提供任务聚合接口（/tasks）…」；审批按「审批元信息未知」保守门控；操作台显示「当前后端未提供该接口（能力不可用…）」；无 `Unexpected token` 或伪造数据；旧链路对话保持可用 |

---

## 9. 自动化测试

### 9.1 后端静态与质量门

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| ruff lint（全仓） | `ruff check .` | **All checks passed!** |
| ruff format（全仓） | `ruff format --check .` | **365 files already formatted** |
| mypy | `mypy src/universal_agent/interfaces/api`（gate 内） | **PASS**（7 个源文件） |
| 架构测试 | `pytest tests/architecture` | **26 passed** |
| 质量门 L2（HEAD `00e8ee0`，工作区干净） | `E:/ua-extras/scripts/eng/gate.py l2 --repo .` | **GATE L2 FAIL**：`quality: PASS (ruff-check=PASS ruff-format=PASS mypy=PASS)`；`architecture: PASS tests=26 fail=0`；`pytest rc=1 tests=1844 fail=1 err=0 skip=3`；失败项为既有基线 `tests/unit/test_news.py::test_one_dead_source_still_returns_the_rest`；`acceptance: NOT_RUN (earlier stage failed)`。证据：`.ua/gates/l2_00e8ee0-9f33e106862b.json` |

**关于 L2 唯一失败项（既有基线，非本阶段引入）**：

- 失败断言：`assert len(digest.items) == 2` → `0`（`NewsDigest(items=[], scanned=2, feeds_ok=2, feeds_failed=['bb(HTTP 500)'], window_days=7)`）。
- 原因：`tests/unit/test_news.py` 的 RSS 夹具 `pubDate` 固定为 `Wed, 10 Dec 2026 08:00:00 +0800`，运行时 `weekly(days=7)` 以「当前时间」为窗口，运行日（2026-12-18）该条目已在 7 天窗口之外 → 解析正确但被时间窗过滤。属于时间敏感测试，与 FE-04 改动无关。
- 复现：在未改动的 `main@27d48d2`（`E:/industry-agent`）上执行同一用例同样失败（`1 failed`，同一 `assert 0 == 2`）。本阶段未修改该测试与业务代码（越权：属 Agent B 领域且为 baseline；建议 Agent B 改用相对当前时间的 `pubDate`）。
- 影响：L2 因该既有失败无法 PASS，因此 L3 / `merged` 未取得 PASS 证据；本阶段以「L2 各分项结论 + 全量 pytest 结果」如实呈现，不绕过门禁。

### 9.2 后端新增测试（FE-04，22 例全通过）

命令：`PYTHONPATH=src python -m pytest tests/e2e/test_fe04_product_api.py tests/integration/test_fe04_contracts.py -o addopts="" -q` → **22 passed**（4.18s）。

`tests/e2e/test_fe04_product_api.py`（12 例，真实 FastAPI 应用 + `TestClient(client=LOOPBACK)` + 临时工作区真实存储服务）：

1. `test_runtime_info_settings_budget_and_ua2_degrade`：能力画像、`llm_budget`、UA-2 专属路由 503 `FEATURE_UNAVAILABLE`
2. `test_session_task_memory_and_context_on_old_backend`：main 后端任务记忆/上下文返回 `context_2_0:false` 只读结构、未知会话 404
3. `test_tasks_aggregate_filter_paginate_and_errors`：聚合、筛选、分页、非法 status/cursor 400
4. `test_goal_pause_resume_clear_and_cas_conflicts`：暂停/恢复/清除与 CAS 409
5. `test_goal_reverify_rejects_wrong_content_then_passes`：重核验拒绝错误内容后通过
6. `test_cancel_legacy_shape_and_scope_driver_pauses_goal`：取消 legacy 形状与 driver 作用域
7. `test_approval_metadata_fields_and_cross_session_isolation`：审批元信息字段与跨会话隔离
8. `test_session_events_replay_is_whitelisted_and_sanitized`：回放白名单、脱敏、`latest_seq`
9. `test_memory_crud_scope_and_loopback_guard`：记忆 CRUD、作用域、回环校验
10. `test_experience_lifecycle_and_reviews`：经验生命周期与确认/否决状态机
11. `test_reminders_crud_and_jobs_inventory`：提醒 CRUD 与作业清单
12. `test_attachment_upload_download_and_validation`：附件上传下载与校验

`tests/integration/test_fe04_contracts.py`（10 例，契约纯函数）：敏感键递归脱敏与长字符串/深度裁剪、审批载荷脱敏与时间戳、`must_confirm` 禁止记忆与自动批准、事件白名单排除内部事件、事件载荷去正文/脱敏、产品事件视图过滤与时间序列化、通知历史有界摘要与 `since`、回环判定与错误形状、通知推送事件覆盖。

### 9.3 前端自动化（HEAD `00e8ee0`，工作区干净）

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 类型检查 | `./node_modules/.bin/tsc -b --pretty false` | **exit 0，0 error** |
| Lint | `./node_modules/.bin/oxlint src tests` | **exit 0，0 errors，32 warnings**（75 文件，既有 hooks/建议类告警） |
| 单元/集成测试 | `./node_modules/.bin/vitest run` | **16 文件 191 例全部通过**（FE-03 基线为 12 文件 157 例；本阶段新增 `fe04.test.tsx`、`fe04Client.test.ts`、`fe04Ops.test.tsx`、`fe04TaskService.test.ts` 4 个文件并更新 `app.test.tsx`/`components.test.tsx`/`fe03.test.tsx` 既有用例） |
| 生产构建 | `./node_modules/.bin/vite build` | **成功**：`dist/assets/index-DaV1PG4S.js 828.31 kB (gzip 254.81 kB)`、CSS 构建成功；>500 kB chunk 提示为既有告警 |

### 9.4 测试真实性分级说明（不混淆）

| 类型 | 覆盖范围 |
| --- | --- |
| 真实后端 + 真实前端（真实浏览器）+ API 预置数据 | E2E-08（记忆/经验）；其余 E2E 的浏览器与后端进程同样真实 |
| 真实后端 + 模拟模型（OpenAI 兼容脚本模型）+ 真实前端 | E2E-01..E2E-07、E2E-11（模型名记录切换）、E2E-12（核心安全验收）；E2E-03 的真实 shell 作业为真实工具执行；E2E-09 的 main 与 UA-2 后端均为真实后端进程（UA-2 来自隔离 worktree 源码） |
| 真实旧后端（`main@27d48d2` 源码）+ 模拟模型 + 真实前端 | E2E-10（兼容降级） |
| 真实后端 + 真实模型 | 由 FE-03 `frontend/e2e/fe03_e2e.py` 覆盖（同一后端/前端链路、真实模型提供方）；本阶段 E2E 使用模拟模型以保证确定性（尤其 E2E-12 必须先让模型写错内容再声明完成、E2E-04/05 必须精确控制审批调用次数与超时） |
| API 集成测试（真实 FastAPI 应用 + 真实存储服务 + TestClient） | 后端 22 例 |
| 前端 Mock（组件/服务单测，mock fetch/SSE） | Vitest 191 例 |
| 静态检查 | ruff check/format、mypy、tsc、oxlint、vite build、architecture（26 例） |

模拟模型仅替代 LLM 提供方（`frontend/e2e/fe04_mock_llm.py`，`http://127.0.0.1:57901/v1`），**不模拟后端行为**：工具调用由真实后端执行器执行（如 `write_file`/`update_goal`/`shell`），审批/核验/状态机均由真实后端裁决。

---

## 10. 真实 E2E 验收结果（`fe04-full3`）

- 运行：`/e/industry-agent/.venv/Scripts/python.exe frontend/e2e/fe04_e2e.py --out frontend/e2e/out/fe04-full3`
- 结果（`frontend/e2e/out/fe04-full3/report.json`）：`ok=true`、`failed=0`、`blocked=[]`、**checks=96 全通过**、`shots=24`、`console_errors=[]`、`duration_s=99.6`。
- 2026-12-18 全量运行两次（`fe04-full2`、`fe04-full3`）均 96/96 通过，无偶发失败。

| 场景 | 检查数 | 截图 | 分类 | 结论 | 关键断言（实测） |
| --- | --- | --- | --- | --- | --- |
| E2E-01 任务聚合列表与详情 | 8 | 1 | 真实后端+模拟模型+真实前端 | **FULL** | 任务中心走 `/tasks` 并显示聚合接口提示；聚合含 2 个目标会话、排除无目标会话；`?status=paused` 只返回暂停任务；筛选「已结束」不显示进行中；详情含目标/验收条件/轮次/恢复诊断；0 console error |
| E2E-02 任务控制（暂停/恢复/取消/清除） | 7 | 2 | 真实后端+模拟模型+真实前端 | **FULL** | UI 点击暂停→后端 `phase=paused` 且刷新保持（状态来自后端）；UI 恢复→`active`；停当前轮次后端取消在途轮次（`reason=aborted`）且目标仍 `active` 不被误标完成；UI 清除→`goal=null` |
| E2E-03 后台驱动与作业句柄 | 5 | 2 | 真实后端+模拟模型+真实前端 | **FULL** | 后台驱动器自动推进 active 目标；停止后台驱动→目标 `paused` 且不再推进；shell 后台执行生成真实作业 `sh_2a34599e`（`GET /jobs`）；操作台作业面板可见并终止该作业（`status=exited`） |
| E2E-04 审批元信息与强制逐次确认 | 9 | 2 | 真实后端+模拟模型+真实前端 | **FULL** | 本地权限设为全自动后 `must_confirm` 审批**不被自动批准**（弹窗仍在）；弹窗显示「必须逐次确认」且无「本会话全部允许」按钮；`/approvals` 返回 `must_confirm=true/rememberable=false`；第二次同名调用再次弹窗（`call_approval_1`，不复用会话授权）；事件两次 asked+decided(approved) 且 `must_confirm=true`；轮次结束无遗留待审批；通知中心展示后端审批通知 |
| E2E-05 审批刷新/多页面/超时恢复 | 7+4 | 3 | 真实后端+模拟模型+真实前端 | **FULL** | 弹窗显示审批 ID/发起/超时；刷新后从后端 `pending_approvals` 恢复；同会话第二页面也看到待审批；页面 1 批准后两页均清除该审批（无陈旧）；页面 2 批准第二次调用；事件 2 asked+2 decided；**E2E-05b**（`UA_APPROVAL_TIMEOUT=5`）：弹窗显示「剩余 5s」；两次审批均按超时裁决 `approved=false` 并清理 `/approvals`；轮次结束后弹窗自动清空（不残留陈旧审批）。说明：轮次由带外 `POST /messages` 驱动（页面为观察者/审批者），因为既有 `/stream` 断线会取消在途 turn（Agent 既有语义，见第 12 节 D-05），未修改 |
| E2E-06 事件回放与 SSE 续传 | 8 | 1 | 真实后端+模拟模型+真实前端 | **FULL** | 界面展示模拟模型回复与用户消息；回放按 `seq` 严格递增且 `latest_seq` 对齐（`n=5 latest=7`）；回放事件全部在白名单；SSE `Content-Type: text/event-stream` 且每帧带 `id`；`?after_seq=3` 只返回 `[5,7]`；`Last-Event-ID: 3` 等价续传；**原始事件含内部事件 `session/created, step/end, system/message`，回放/流中 0 泄漏** |
| E2E-07 会话与工作区隔离 | 7 | 1 | 真实后端+模拟模型+真实前端 | **FULL** | 会话 A 页面只展示 A 消息；会话 B 的待审批不在 A 弹出；`/events` 按会话隔离（A/B 长度不同）；B 页面恢复 B 审批且不出现 A 消息；B 审批在 B 页面完成；任务聚合跨会话但每项带明确 `session_id` |
| E2E-08 记忆与经验面板 | 8 | 3 | 真实后端+真实前端（API 预置数据） | **FULL** | 记忆面板列出 2 条后端记忆；搜索 `q` 过滤；类型筛选 `rule`；详情弹窗展示后端记录（来源/标签/作用域）；经验面板列出 2 条经验及状态；状态筛选 `confirmed`；来源与证据弹窗展示观察/推断/applies_to/来源会话/trace |
| E2E-09 main 与 UA-2 能力画像与降级 | 9 | 3 | 真实后端（main 与 UA-2 候选隔离集成）+真实前端 | **FULL** | main 后端：`backend=main`、能力如实（heartbeat/scheduler/event_rules/proactive=false、managed_jobs/multimodal_send=false）；调度/事件规则/心跳/主动服务面板显示「不可用」占位并说明原因（不伪造）；提醒经真实后端创建并进入列表、取消后移除。UA-2 后端（隔离 worktree `fe-04-ua2` 源码）：`backend=ua-2` 且 7 项能力为 true；调度/事件规则/心跳/主动服务面板全部可用（无不可用占位）；运行面板显示「后端 UA-2 候选」、能力列表与任务记忆/Context 2.0 只读视图 |
| E2E-10 旧后端兼容降级 | 8 | 3 | 真实旧后端（`main@27d48d2`）+模拟模型+真实前端 | **FULL** | 旧后端 `/tasks` 落到 SPA HTML 回退页（200 `text/html`）而非 JSON；任务中心回退 legacy 组合并明确提示；旧后端对话链路保持可用；`/approvals` 缺元信息 → 弹窗按「审批元信息未知」保守（全自动不自动批准、无「本会话全部允许」），两次均人工逐次允许，落盘事件两次 `must_confirm=true`；操作台/调度面板显示可读「接口未提供/能力不可用」，无原始 JSON 解析错误、不伪造数据 |
| E2E-11 模型切换与任务连续性 | 7 | 1 | 真实后端+模拟模型（按模型名记录调用）+真实前端 | **FULL** | `PATCH /settings` 切到 `mock-model-b`；模拟调用日志确认第 1 轮用 `mock-model-a`、第 2 轮用 `mock-model-b`；同会话/同目标/`turns=[1,2]`/`seq` 连续；`result.txt=OK` 且 `completion_verified=true`；重开页面历史保留、界面显示「已完成（已核验）」（来自实时投影，落盘 `goal.verification` 仍 `declared`，见 D-07）；任务中心同样显示「已完成（已核验）」 |
| E2E-12 完成声明被后端拒绝核验（核心安全验收） | 9 | 2 | 真实后端+模拟模型+真实前端 | **FULL** | 权威条件 `file_equals(result.txt, "OK")`；模拟模型真实写入 `result.txt=WRONG` 并调用 `update_goal complete`（`phase=complete`）；后端 `GET /sessions/{id}` 返回 `task.status="unverified"`、`completion_verified=false`、`verification_state="declared"`、`reason="验收条件未满足：文件 result.txt 的内容与验收条件不一致"`，目标核验结论非 verified；对话页显示「已声明完成（未通过核验）」，**全页文本不含「已完成（已核验）」**；任务卡片显示「待核验」，任务详情显示 `unverified/未通过核验` 且提供「确认已完成/重新核验」人工入口；0 console error |

**E2E-12 重点结论**：在最容易出错的「模型声称完成但产物不符合权威验收条件」路径上，后端拒绝核验（`unverified`、`completion_verified=false`），前端对话页、任务卡片、任务详情三个界面均不展示已核验完成、不把声明当完成；未弱化任何断言（全页文本断言不含「已完成（已核验）」）。

**证据**：`/sessions/{sid}` 返回的 `backend_task`、`backend_verification`、`file_content="WRONG"`、`goal_phase_ui="已声明完成（未通过核验）"` 已保存在 `report.json` 的 `scenarios["E2E-12"]`。

**端口说明**：Windows 保留端口段 `57915–58014` 导致 `winerror 10013`，E2E 后端使用 `57840–57853`，模拟模型使用 `57901`；每个场景独立临时工作区 `ws/<场景>/ws`，不复用。

---

## 11. 截图、日志与运行证据

### 11.1 证据目录（本机工作区，未入 git：`frontend/e2e/out/` 被仓库 `.gitignore` 忽略）

路径：`C:\Users\admin\WorkBuddy\Worktrees\industry-agent\fe-04\frontend\e2e\out\fe04-full3\`

| 项 | 文件 |
| --- | --- |
| 汇总报告 | `report.json`（`ok=true`、`failed=0`、`checks=96`、`blocked=[]`、`shots=24`、`console_errors=[]`、`duration_s=99.6`；含每场景 `category`、会话 ID、任务/核验快照） |
| 截图（24 张） | `e2e01-01-task-center-aggregate.png`、`e2e02-01-running-task-cancel.png`、`e2e02-02-goal-cleared.png`、`e2e03-01-driver-running.png`、`e2e03-02-jobs-cancelled.png`、`e2e04-01-must-confirm-dialog.png`、`e2e04-02-notice-history.png`、`e2e05-01-approval-after-reload.png`、`e2e05-02-multipage-synced.png`、`e2e05-03-approval-timeout.png`、`e2e06-01-event-consistency.png`、`e2e07-01-session-b-approval.png`、`e2e08-01-memory-panel.png`、`e2e08-02-experience-panel.png`、`e2e08-03-experience-trace.png`、`e2e09-01-main-schedule-degraded.png`、`e2e09-02-ua2-schedule-available.png`、`e2e09-03-ua2-runtime.png`、`e2e10-01-old-backend-tasks-legacy.png`、`e2e10-02-old-backend-approval-meta.png`、`e2e10-03-old-backend-ops-degraded.png`、`e2e11-01-model-switch-continuity.png`、`e2e12-01-chat-not-verified.png`、`e2e12-02-task-center-unverified.png` |
| 后端日志 | `logs/e2e01-backend.log` … `logs/e2e12-backend.log`（含 `e2e05b-backend.log`、`e2e09b-backend.log`）、`logs/mock.log` |
| 模拟模型调用日志 | `mock-llm.jsonl`（每条含 `script/step/model/kind/tool/aborted`） |
| 场景工作区 | `ws/<场景>/`（会话数据、工作区文件如 E2E-11 `result.txt`、E2E-12 `result.txt=WRONG`） |
| 质量门证据 | `fe-04/.ua/gates/l2_00e8ee0-9f33e106862b.json`（及 `_arch.xml`、`.xml`） |

### 11.2 复现命令

```bash
cd C:/Users/admin/WorkBuddy/Worktrees/industry-agent/fe-04
# 全量 E2E（约 100 秒；需要能创建本地回环端口 57840-57853、57901）
/e/industry-agent/.venv/Scripts/python.exe frontend/e2e/fe04_e2e.py --out frontend/e2e/out/<新目录>
# 单场景
/e/industry-agent/.venv/Scripts/python.exe frontend/e2e/fe04_e2e.py --out frontend/e2e/out/<新目录> --only e2e12
# 后端测试
PYTHONPATH=src /e/industry-agent/.venv/Scripts/python.exe -m pytest \
  tests/e2e/test_fe04_product_api.py tests/integration/test_fe04_contracts.py -o addopts="" -q
# 前端测试/检查
cd frontend && ./node_modules/.bin/tsc -b --pretty false && ./node_modules/.bin/oxlint src tests \
  && ./node_modules/.bin/vitest run && ./node_modules/.bin/vite build
```

前置：E2E-09 的 UA-2 部分读取 worktree `../fe-04-ua2/src`（集成分支，已合并 `88ee57a`）；E2E-10 读取只读基线 `E:/industry-agent/src`（`main@27d48d2`）。E2E 每个场景自启自停隔离后端，不依赖常驻服务。

---

## 12. 留给 Agent B 的业务依赖清单

> 均为「需后端业务/Agent 核心层实现或决策」事项；本阶段未越权实现，产品接口层已以如实降级/只读适配兜底。

| 编号 | 依赖项 | 当前状态（本阶段） | 需要的后端动作 | 优先级 |
| --- | --- | --- | --- | --- |
| D-01 | 通知持久化（TASK-09） | `/notices/history` 仅进程内有界 200 条缓冲（`persistent:false`，重启清空）；ack 仅进程内 | 通知落盘存储、未读数持久化、历史分页与可靠投递 | P1 |
| D-02 | 托管作业队列（managed jobs） | `features.managed_jobs=false`；`/jobs` 仅本进程 shell 句柄，非持久化 | 持久化作业队列、跨重启恢复、失败原因与重试；接口就绪后产品层适配 | P1 |
| D-03 | 多模态发送 / 附件随消息发送 | `POST/GET /sessions/{id}/attachments` 已可用（上/下载、校验、回环）；`/messages`、`/stream` 尚不接受附件引用，`multimodal_send=false`，前端不做发送入口 | 消息体支持 `attachments` 引用、落盘附件元数据、模型侧图像输入；提供后可补前端 Composer 附件入口 | P2 |
| D-04 | UA-2 运行时合入 main 与正式契约 | heartbeat/scheduler/event_rules/proactive/task_memory/context_2_0 仅在候选分支 `workbuddy/ua-2-heartbeat@88ee57a` 可用；正式分支只保留探测与只读适配 | 合并 UA-2 运行时到 main，并确认调度/心跳/事件规则/主动服务/任务记忆接口契约稳定（本阶段只读适配路由需随后端最终形状同步） | P1 |
| D-05 | `/stream` 断线与 turn 生命周期解耦（N02） | 既有语义：SSE 断开即取消在途 turn（E2E-05 因此改用带外 `/messages` 驱动） | 决策并实现「订阅连接不影响 turn」或「刷新恢复运行」方案；前端 `after_seq` 续传已就绪 | P0（决策） |
| D-06 | 运行中会话事件 live 读取（N03） | `/events/stream` 读常驻日志可续传；`/sessions/{id}` 仍为日志投影 + 待审批登记；`/events` 为日志回放 | 明确 `/sessions/{id}?live=1` 或默认合并内存尾部事件的语义，并保证 `seq` 连续 | P1 |
| D-07 | 前台轮次收尾落盘核验快照（N04） | 用户轮次结束后 `task.completion_verified=true` 但 `goal.verification` 仍 `declared`；前端以实时投影兜底（`live:true`，E2E-11） | 在 turn 收尾统一执行 `record_verification`（与 driver `_apply_followup` 一致），保证刷新/历史/多端一致 | P1 |
| D-08 | 修订验收条件后的重排队（N05 剩余） | 已提供用户侧 `POST /goal/reverify`；修订后 `phase=complete` 且不自动重跑仍为后端现状 | 修订后按语义回到 `active/needs_repair` 或提供重新排队；错误契约统一 409 | P1 |
| D-09 | `/goal/confirm` 错误契约统一（N06） | 非 complete 目标仍 400 文本；新增路由已统一 409 `{code,message,...}` | 统一既有 confirm 的 409 结构化错误（`GOAL_STATE_CONFLICT` 等） | P2 |
| D-10 | 既有基线测试 `tests/unit/test_news.py` | 在 `main@27d48d2` 与本分支均失败（固定 `pubDate` 与 `weekly(days=7)` 时间窗冲突） | 改用相对当前时间的夹具日期或注入时钟；修复后质量门 L2/L3 才能 PASS | P1（门禁阻塞） |
| D-11 | `task-memory` / `context` 在 main 上的语义 | 现返回 `context_2_0:false` 的只读结构（含事件计数与预算诊断）；`context_2_0` 启用时的真实结构以 UA-2 为准 | 若 main 合并 Context 2.0，确认字段与 UA-2 一致 | P2 |
| D-12 | 记忆/经验写入的权限与审查 | 写接口仅回环；状态机与存储沿用既有服务；通知/审计不在本层 | 若后续增加用户身份/权限模型或写入审查，产品层再接入 | P2 |

---

## 13. 遗留问题及安全风险

### 13.1 遗留问题

1. **质量门 L2 FAIL（既有基线）**：唯一失败为 `tests/unit/test_news.py::test_one_dead_source_still_returns_the_rest`（时间敏感夹具，`main@27d48d2` 同样失败）。导致 `gate.py l2` 整体 FAIL、`acceptance` 未运行、L3/merged 无 PASS 证据。本阶段未改该测试（越权）。修复由 Agent B 完成后可直接重跑 `gate.py l2/l3`。
2. **E2E 证据未入 git**：`frontend/e2e/out/fe04-full3/` 被 `.gitignore` 忽略，仅保存在本机工作区；本报告第 11 节列出完整路径、文件名与复现命令。若审阅需要入库证据，需允许把代表性截图/`report.json` 放到非忽略目录或另行打包。
3. **隔离集成分支需后续授权**：`fe/agent-c-ua2-integration`（含 UA-2 合并提交）仅用于验证，未合入正式分支；UA-2 何时并入 main 需审阅/Agent B 决定，之后 `fe-04-ua2` worktree 与分支可清理或重放。
4. **正式分支未合 main**：`fe/agent-c-product-api`（基于未合 main 的 `fe/agent-c-fe03@ed58f5b`）等待审阅与合并授权；合入时会一并带入 FE-03 与前序阶段提交（`main..HEAD` 17 个提交），合并路径需审阅方确认。
5. **E2E-05b 的「已超时」静态分支**：真实浏览器中第一次审批超时后后端立即裁决并移除，第二次审批弹窗随即替换旧弹窗，因此「已超时」禁用态未在真实浏览器中停留可见；该分支由 Vitest（`fe04.test.tsx`）覆盖，后端超时裁决与 `/approvals` 清理已由 E2E-05b 验证。
6. **旧后端审批瞬间元信息缺失（E2E-10）**：`main@27d48d2` 的 `/approvals` 返回 5 字段且 `approval/asked` 落盘晚于弹窗出现，待审批瞬间前端只能显示「审批元信息未知」；安全门控保守（不自动批准、无记忆授权），且最终落盘事件 `must_confirm=true`。随旧后端被替换而消失。
7. **`/stream` 断线取消 turn**：仍为既有语义（未改），刷新会取消前台生成中的轮次；已在前端接入 `/events` 回放与 `after_seq` 续传，进一步改善依赖 D-05。
8. **构建包体积告警**：`index-*.js` 828 kB（gzip 255 kB）超过 500 kB 提示阈值，属既有告警，未在本次范围做代码分割重构。

### 13.2 安全风险与核验

| 风险面 | 措施与证据 |
| --- | --- |
| 强制逐次确认被绕过（本会话批量授权/自动批准） | 后端 `must_confirm=true` → `rememberable=false`（单测 + 契约测试）；前端隐藏「本会话全部允许」、任何权限档位（含全自动）不自动批准 `must_confirm`（E2E-04）；旧后端元信息缺失时保守禁止记忆授权（E2E-10） |
| 元信息未知时扩大授权 | `ApprovalDialog` 三态门控：仅 `must_confirm===false && rememberable===true` 才渲染批量允许；未知显示「审批元信息未知」并只允许本次明确允许/拒绝（单测 + E2E-10） |
| 跨会话/跨工作区越权 | 审批裁决 `resolve_for_session` 校验会话归属；事件回放/流按会话隔离（E2E-07）；任务聚合每项带 `session_id` |
| 内部事件/系统提示词泄漏 | `PRODUCT_EVENT_TYPES` 白名单（排除 `system/message`、`session/created`、`step/end` 等）；E2E-06 实测原始事件含内部事件、回放/流 0 泄漏；`developer/message`、`compaction`、`context/trimmed` 去正文；`/sessions/{id}/context` 与任务记忆只返回计数与诊断，不含提示词 |
| 敏感参数/密钥泄漏 | `redact_value` 递归脱敏（敏感键名 `[REDACTED]`、长字符串与深层裁剪），应用于 `approval/asked`、`tool/call` 的 `arguments` 及审批响应；`llm_budget` 只返回预算数值不含密钥；契约测试 4 例覆盖 |
| 写操作暴露到非本机 | 记忆/经验/提醒/附件/心跳/调度/事件规则/审批等写与敏感读仅接受本机回环（`require_loopback` → 403 `LOCAL_LOOPBACK_ONLY`）；单测覆盖记忆回环守卫 |
| 核验被伪造成完成 | 后端拒绝核验（`unverified`、`completion_verified=false`），前端三处界面均不显示已核验完成（E2E-12）；`/goal/reverify` 绕过旧快照重跑既有核验器并落盘 |
| 破坏既有启动/单写者/关闭语义 | 产品接口层只做路由适配与查询，不改 Agent 核心/Agent Loop/Context 构建与压缩/Memory 内部存储/PersistentTaskDriver/Scheduler/Heartbeat/Proactive/Security 裁决/Completion Verification 核验器/工具注册与执行/CLI 与 Desktop 生命周期；`tests/architecture` 26 例通过 |
| 内存/资源耗尽 | 扫描有界（`_MAX_TASK_SCAN=400`、`_MAX_EVENT_REPLAY=2000`、事件流只补控制面、通知历史 `maxlen=200`）、附件 base64 上限 16 MB 与 MIME 校验、列表 `limit` 上限 500/200；前端对 `truncated`/`has_more` 如实提示 |

---

## 14. 是否具备合并条件

**结论：具备合并条件（建议合并），附 2 项前置/建议。**

### 14.1 支撑依据

1. **范围与权限合规**：`ed58f5b..HEAD` 41 个变更文件全部位于授权范围（`frontend/**`、`src/universal_agent/interfaces/api/**`、`tests/e2e|integration/` FE-04 测试、`development_plan/`）；未修改 Agent 核心、Agent Loop、Context、Memory 内部存储、PersistentTaskDriver、Scheduler、Heartbeat、Proactive、Security 裁决、核验器、工具注册/执行、CLI/Desktop；`tests/architecture` 26 通过。产品接口层为纯适配，无重复状态机/调度/权限裁决/存储/核验/Agent Loop 实现；未在 API 层建第二套持久化（通知历史明确进程内有界并如实标注）。
2. **能力与契约完整**：18 项历史缺口中 17 项 FULL、1 项 PARTIAL（仅发送侧多模态依赖后端）；FE-03 新发现 N01–N07 全部有明确去向（6 项解决/部分解决，1 项 N02 转后端决策且前端恢复路径 FULL）；新增 61 路由、0 删除、既有 36 路由兼容；白名单/脱敏/回环/CAS/503 降级契约均有单测与契约测试守护。
3. **测试与真实 E2E**：后端新增 22 例全通过；前端 Vitest 16 文件 191 例全通过；tsc 0 error；oxlint 0 error；vite build 成功；ruff check/format 全仓通过；mypy 通过；E2E-01..E2E-12 全量 96/96 通过且连续两次稳定，覆盖真实后端、真实前端（Chromium/Playwright）、真实工具执行、旧后端 `main@27d48d2` 兼容降级、UA-2 候选隔离集成；E2E-12 核心安全验收无弱化断言。
4. **降级不冒充**：旧后端/未装配能力全部以 `ENDPOINT_UNAVAILABLE`/`FEATURE_UNAVAILABLE`/`context_2_0:false` 如实降级，不模拟、不伪造数据；通知历史 `persistent:false` 如实标注。
5. **Git 规范**：7 个按职责拆分的内部提交；正式分支工作区干净；隔离集成分支与正式历史分离；未合并 `main`。

### 14.2 前置项与建议

| 项 | 说明 | 是否阻塞合并 |
| --- | --- | --- |
| 前置 1：质量门 L2 基线失败 | `tests/unit/test_news.py::test_one_dead_source_still_returns_the_rest` 在 `main@27d48d2` 即失败（时间敏感夹具），非本分支引入；需 Agent B 修复该测试（相对时间）或审阅方确认「基线失败豁免」后，`gate.py l2/l3` 方可 PASS。本分支无任何失败测试属于本次改动 | **不阻塞代码审阅，阻塞门禁 PASS 结论**；建议由 Agent B 尽快修复并重跑 `gate.py l3` |
| 前置 2：合并路径确认 | `fe/agent-c-product-api` 基于尚未合入 `main` 的 `fe/agent-c-fe03@ed58f5b`，合并会一并带入 FE-03 及前序 10 个提交（`main..HEAD` 共 17 个）；需审阅方确认「先合 FE-03 再合 FE-04」或一次性合入；UA-2 候选（`88ee57a`）是否同时并入另行授权（本分支不包含 UA-2 合并） | **需审阅授权** |
| 建议 1：证据入库方式 | E2E 证据在 `frontend/e2e/out/fe04-full3/`（gitignore）；如需随分支归档，请指定允许的目录或打包方式 | 建议 |
| 建议 2：后端依赖排期 | 第 12 节 D-01..D-12（通知持久化、托管作业队列、`/stream` 断线语义、turn 核验落盘、UA-2 正式契约等）建议纳入 Agent B 计划；产品层已留适配点，后续可增量接入 | 建议 |

**审阅后动作**：收到独立审阅意见与合并授权后，再执行合并；在此之前不合并 `main`、不删除 `fe-04-ua2` 集成分支与 worktree。

---

*报告完成时间：2026-12-18；作者：Agent C（UniversalAgent 产品接口与前端开发 Agent）；分支：`fe/agent-c-product-api` @ `00e8ee0`（报告提交为其后 docs(fe04) 提交）。*
