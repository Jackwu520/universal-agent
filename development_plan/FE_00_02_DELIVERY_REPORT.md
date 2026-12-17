# UniversalAgent FE-00 / FE-01 / FE-02 交付报告

> 交付角色：Agent C（前端主开发） · 交付范围：FE-00 基线保护与能力审计、FE-01 公共客户端架构与设计系统、FE-02 智能体工作区与任务管理（含 TASK-01 ~ TASK-11）
> 交付日期：2026-12-17 · 状态：已完成，等待独立审阅与合并授权

---

## 1. Git 基线、分支与提交记录

| 项 | 值 |
| --- | --- |
| 工作区 | `C:/Users/admin/WorkBuddy/Worktrees/industry-agent/main-0bff66d5`（worktree） |
| 开发分支 | `fe/agent-c-fe00-02`（基于 `main` 的 `27d48d2 merge: 合并 UA-1 最终候选版本…`） |
| 远端 | 无 git remote（纯本地仓库） |
| `git stash` | 空 |

提交记录（时间正序）：

| 提交 | 说明 | 范围 |
| --- | --- | --- |
| `9013e7b` | `chore(fe): 保护 FE-00 基线前的既有前端成果` | 仅 `frontend/**` + `FRONTEND_STATUS.md`；这是 FE-00 之前的可回退基线 |
| `0d1dd11` | `refactor(fe): FE-00/01/02 前端分层架构、统一设计系统与任务中心` | 60 个文件，+6939 / −864（仅 `frontend/**`） |
| `580657b` | `test(fe): Vitest 自动化测试（127 例）与真实后端联调冒烟脚本` | `frontend/tests/**` + `frontend/e2e/real_backend_smoke.py` |
| 本报告所在提交 | `docs(fe): FE-00_02 交付报告` | 仅 `development_plan/FE_00_02_DELIVERY_REPORT.md` |

**工作区里刻意未提交的他人成果（不得混入前端提交）：**

- `src/universal_agent/interfaces/cli/cli.py`（`M`，已修改未暂存）
- `src/universal_agent/interfaces/cli/tui.py`（`??`，未跟踪）

以上两项属于后端 / CLI 侧改动，三次提交均未包含（每次 `git diff --cached --name-only` 核对过，全部为 `frontend/` 或 `development_plan/`）。

**环境处理：**

- `frontend/node_modules` 通过 Windows Junction 指向主仓 `E:/industry-agent/frontend/node_modules`（已被 `.gitignore` 忽略，不入库）。
- 为避免 Vite 预构建缓存改动主仓 `node_modules/.vite`，`vite.config.ts` 设置 `cacheDir: '.vite'`，`frontend/.gitignore` 已忽略 `.vite` 与 `e2e/out`。
- 测试依赖（`vitest@^3`、`@testing-library/react@^16`、`@testing-library/jest-dom@^6`、`@testing-library/user-event@^14`、`jsdom@^26`）已写入 `frontend/package.json` 与 `package-lock.json`，并提交。

---

## 2. 旧前端成果保护情况

- 基线提交 `9013e7b` 完整冻结了 FE-00 之前的全部前端成果（`App.tsx`、`styles.css`、`Fish.tsx`、`SettingsDialog.tsx`、`chat.ts`、`home/**`、`public/whale-girl.png` 等），任何回退只需回到 `9013e7b`。
- **鲸鱼娘视觉与阿墨素材**：`frontend/public/whale-girl.png`（CC BY-NC-SA 4.0）仍是阿墨唯一形象来源；九种自主动作、三档频率、喂食/消化/饱腹体型、摸头、拖动三点吸附、打盹唤醒、气泡、双击额度账本全部保留，只把 `Fish` 包进 `AvatarStage` 渲染边界（`avatar/AvatarStage.tsx`），组件与素材本身未替换。
- **历史 localStorage 兼容**：旧 `ua.theme` + `ua.theme.chosen` 在 `readAppearance()` 中迁移到 `ua.appearance.colorMode`，`writeAppearance()` 反向同步旧键；`ua.fish.mode`、`ua.fish.anchor`、`ua.fish.belly`（含更旧 `ua.fish.fed` 迁移）、`ua.permission` 键名和语义不变。
- **旧链接兼容**：`?view=code&file=…` 与 `?file=…` 一样滑出文件抽屉；`?view=home`、`?settings=1|model|caps|look|advanced`、`?permission=`、`?reset=1` 保持原语义；新增 `?view=tasks`、`?skin=`、`?avatar=`、`?motion=`。
- **样式保护**：原 `styles.css` 6770 行整段拆成 `styles/tokens.css`（§1 令牌 119 行）+ `styles/base.css`（§2~§26，6651 行，仅加一行头注释）；专业主题全部以 `:root[data-skin='professional']` 叠加覆盖，不改鲸鱼工坊规则。`styles/index.css` 的导入顺序保证主题覆盖在 base 之后。

---

## 3. 实际前端架构与目录

技术栈不变：React 19 + TypeScript ~7 + Vite 8 + react-markdown/remark-gfm/rehype-highlight/dompurify + 原生 fetch SSE（未引入状态库、路由库或 UI 框架）。

```
frontend/
├─ index.html                  首帧内联脚本：解析 ua.appearance / 旧键 / URL → data-skin/theme/motion
├─ vite.config.ts              Vite（代理 API 路由，cacheDir: .vite）
├─ vitest.config.ts            测试配置（显式 esbuild jsx: automatic，独立于 vite 配置避免 vitest/vite 类型冲突）
├─ e2e/real_backend_smoke.py   真实后端联调脚本（Playwright，只读）
├─ tests/                      Vitest + Testing Library（10 个文件，127 例）
└─ src/
   ├─ main.tsx
   ├─ app/                     App.tsx (966) · urlState.ts (97) · useNotices.ts (103)
   ├─ core/
   │  ├─ api/                  client.ts (184) · stream.ts (130)
   │  ├─ contracts/            types.ts (456)
   │  └─ state/                chat.ts (679) · goal.ts (60) · todo.ts (46) · theme.ts (169)
   ├─ features/
   │  ├─ chat/                 Composer · Sidebar · ProcessBlock · Message · ToolCard · ApprovalDialog · PermissionPicker · GoalBar · TodoBar
   │  ├─ tasks/                taskModel.ts (210) · taskService.ts (102) · TaskCenter.tsx (511)
   │  ├─ workspace/            FileDrawer · CodeView · FileBadge · InspectorPanel (313) · WorkspaceSwitcher (120)
   │  ├─ settings/             SettingsDialog.tsx (887，含新的 LookPane)
   │  └─ home/                 HomeApp · Dashboard · DeviceDetail · SystemStatus · Sparkline (+api/types/shared/useSamples，原样迁入)
   ├─ avatar/                  Fish.tsx (710) · fishBrain.ts (229) · QuotaCard.tsx (191) · AvatarStage.tsx (51)
   ├─ shared/                  Icon · Markdown · WidgetView · bus · lang · summary
   └─ styles/                  index.css · tokens.css · base.css · features.css (1194) · themes/professional.css (356)
```

行数变化（仅 `src/`，共 54 个文件 17912 行）：

| 原文件 | 行数 | 拆分 / 迁移去向 |
| --- | --- | --- |
| `src/App.tsx` | 806 | `app/App.tsx`（966）+ `app/urlState.ts` + `app/useNotices.ts` + `core/state/theme.ts` + `features/tasks/*` + `features/workspace/InspectorPanel.tsx` + `WorkspaceSwitcher.tsx` + `avatar/AvatarStage.tsx` |
| `src/styles.css` | 6770 | `styles/tokens.css`(119) + `styles/base.css`(6651) + 新增 `styles/features.css`(1194) + `styles/themes/professional.css`(356) |
| `src/components/Fish.tsx` | 710 | `avatar/Fish.tsx`（保留，仅改 import 路径） |
| `src/components/SettingsDialog.tsx` | 828 | `features/settings/SettingsDialog.tsx`（887，LookPane 重写为 皮肤×明暗×角色×动效） |
| `src/lib/chat.ts` | 679 | `core/state/chat.ts` |
| `src/lib/api.ts` | 679→184+130 | `core/api/client.ts` + `core/api/stream.ts` |

说明：`App.tsx` 仍偏大（966 行），因为它同时承担"当前会话 / 视图 / 外观 / 文件抽屉 / 设置 / 审批 / 通知连接"的编排；各功能块已拆成独立组件与纯函数模块，`App` 只做装配。无空目录残留（`components/ home/ lib/ workspace/ core/events/` 已清理）。

---

## 4. 前后端能力矩阵

依据：`src/universal_agent/interfaces/api/app.py`（1499 行）、`agent/runtime/task/{driver,acceptance,jobs}.py`、`platform/bootstrap/persistent.py`、`agent/kernel/types/goal.py`、`agent/runtime/agent_loop/loop.py`。

图例：✅ 已接入真实接口并验证 · ⚠️ 部分接入 / 有契约限制 · ❌ 后端缺口（已记录接口需求） · — 属后续 FE 阶段

| 产品能力 | 后端现状（接口/实现） | 前端接入 | 状态 |
| --- | --- | --- | --- |
| Chat 流式对话 | `POST /sessions/{id}/stream` SSE（`agent/turn-start|step-start|chunk|assistant|tool-start|tool-finish|compacted|drift|notice|turn-end`） | `core/api/stream.ts` 的 `streamTurn` + `readSSE`；`chatReducer` 合并 delta / 工具卡 / 注记；`ProcessBlock` 运行展开、结束折叠 | ✅ |
| 历史会话恢复 / 回放 | `GET /sessions/{id}` → `{meta, events, metrics, todos, goal, task}` | `applyDetail`（单一 hydrate 入口）→ `rebuild(events)` 与流式同构；刷新/重同步/多标签/任务中心全走它 | ✅ |
| 会话列表 / 新建 / 重命名 / 删除 | `GET|POST /sessions`、`PATCH|DELETE /sessions/{id}` | `Sidebar`（搜索、按天分组、行内重命名、删除）+ `App` | ✅ |
| 运行中追加指令 | `POST /sessions/{id}/steer`（非 RUNNING→409）、`POST /sessions/{id}/inject` | `Composer` 运行中回车 → `api.steer` → 轻提示「已插话：下一个 step 边界生效（队列 N）」；`api.inject` 已封装、暂无 UI 入口（无明确使用场景） | ✅ / ⚠️ inject 仅封装 |
| 停止任务 / 取消轮次 | `POST /sessions/{id}/cancel` → `{cancelled}`，只作用于 `state.runners` 中的前台轮次 | `Composer` 停止（先 cancel 后 abort）、任务中心「停止任务」；`cancelled=false` 时如实提示"该会话当前没有在运行，未发送停止" | ⚠️ 后台驱动轮次无取消端点（TASK-CANCEL-01） |
| 工具审批（带外轮询） | `GET /sessions/{id}/approvals`、`POST /sessions/{id}/approvals/{call_id}` | `App` 轮询（流式 900ms / 空闲 3000ms）；`permission=allow` 自动批准；`ApprovalDialog` 三按钮（拒绝 / 允许 / 本会话全部允许） | ✅ |
| 任务相位投影 | `GET /sessions/{id}` 的 `task: {status, drivable, reason, completion_verified}`（`assess_task`：`no_goal|active|paused|blocked|complete|unverified|exhausted|needs_repair`） | `taskModel.deriveTaskStatus` 映射为 UI 状态并显示中文标签；**前端不推断完成**，`complete` 与 `unverified` 分开 | ✅ |
| 任务聚合列表 | 无 `GET /tasks`；`PersistentTaskDriver` 仅进程内轮询驱动，`reports/rounds/inflight` 是内存只读视图 | `taskService.loadTaskOverview`：取最近 24 个会话 → `GET /sessions/{id}`（并发 4）→ 有 goal 或投影非 `no_goal` 再查 `/status`，running 再查 `/approvals`；任务中心 8s 轮询、页面隐藏暂停 | ✅（组合实现）· ❌ 需 TASK-LIST-01 |
| 任务暂停 / 继续 / 恢复 | 目标 `phase` 只能由模型工具 `update_goal` 改；`PersistentTaskDriver` 对 `drivable`（active / needs_repair）自动续跑；无 HTTP 端点 | `paused` 显示「已暂停」并说明后端未提供前端继续/恢复接口；`background` 说明后台驱动器在推进；`interrupted`（needs_repair）显示「中断待恢复」 | ❌ 需 TASK-PAUSE-01 / TASK-RESUME-01 |
| 人工确认完成（核验） | `POST /sessions/{id}/goal/confirm`（带 `goal_id` + `revision`，CAS；409 码 `GOAL_ID_MISMATCH / GOAL_REVISION_MISMATCH / GOAL_ALREADY_VERIFIED / GOAL_STATE_CONFLICT`；400 无 completed goal） | 任务中心仅对「已完成但未核验且不在运行」的任务展示确认表单，提交真实 goal.id + revision + 备注；409 按 code 给精确文案并刷新；`confirmConflictMessage` 有单测 | ✅ |
| 验收条件 / 核验结论展示 | `Goal.verification`（state/reason/checked_at/evidence/source/manual）与 `Goal.acceptance`（`file_exists|file_equals|file_contains`，路径限工作区） | 任务详情展示核验状态（人工/程序）、原因、时间、证据；权威验收条件列表；无条件时提示"只能人工确认" | ✅ |
| 目标创建 / 验收条件修订 | `POST /sessions/{id}/goal`（单进程回环限定，锁冲突 409 "session is already running a turn"）、`POST /sessions/{id}/goal/acceptance`（CAS） | 本轮未暴露前端创建/修订入口（任务目标主要由模型工具与可信入口产生；`taskService` 检测 409 时按普通错误展示）；API 未封装 | —（FE-03） |
| 崩溃恢复 / 工具结果未知提示 | `recovery_notes(events)` 返回最近中断轮中 `TOOL_OUTCOME_UNKNOWN / TOOL_NOT_STARTED` 的工具调用；`_open_turn` → `needs_repair` | `needs_repair` 映射为「中断待恢复」红色卡片；流断且未收到 `turn-end` 时显示重同步条「不视为完成」；**逐工具"执行结果未知"提示无投影端点** | ⚠️ · ❌ 需 TASK-RECOVER-01 |
| 子代理记录归主任务 | 未发现子代理记录聚合成主任务字段 | 未做 | ❌ 需 TASK-SUBAGENT-01 |
| Persistent 后台执行状态 | `PersistentTaskDriver` 装配于 `app.py` 约 341 行；`sweep_once / await_rounds / max_concurrent_rounds=1` | 通过 `task` 投影 + `/status` 间接呈现：`active & drivable` 且当前空闲 → 「后台运行」；刷新/断线不会改成完成 | ✅（只读） |
| 后台任务事件通知 | `JobManager`（`job/started`、`job/finished`）仅进程内 asyncio，无 HTTP 路由；`GET /notices` SSE 推送 `agent/notice` | `useNotices` 常驻连接（1s→2s→4s→8s→15s 退避，离线等 `online`），重连成功触发 `onReconnect` 全量重同步并显示「通知连接已恢复」；notice 触发 toast + 刷新列表/当前会话/任务中心；**JobManager 状态未暴露** | ⚠️ · ❌ 需 NOTICE-BG-01 / JOB-API-01 |
| Model 配置与用量 | `GET|PATCH /settings`、`GET /usage`（remote + local） | 设置›模型（既有增强）、`QuotaCard` 阿墨账本（双击阿墨/底部按钮）、检视面板运行信息显示 `provider · model` | ✅ |
| Workspace 切换与浏览 | `GET|POST /workspaces`、`POST /workspace/switch`、`GET /workspace/tree`、`GET /workspace/file` | 侧栏底部 `WorkspaceSwitcher`（路径不存在禁用）；`FileDrawer` 只读预览/目录树；切换后文件抽屉换 key 失效重挂；检视面板产物可点击直开文件抽屉 | ✅ |
| Skills / Tools / Worlds | `GET /skills`、`GET /skills/errors`、`GET /tools`、`GET|POST /worlds[/{name}]` | 既有：设置›能力/高级展示工具/技能/World 开关；未扩展为能力中心 | —（FE-03） |
| 设备 / 家里（Home） | `GET /api/home/entities[/{id}]`、`/api/home/status`、`POST .../actions`、`GET /api/home/stream` | 既有 `HomeApp` 原样迁入 `features/home/`，顶栏「家里」入口保留（仅 `home_world.enabled` 时出现）；未扩展设备管理 | —（FE-03） |
| 长期记忆 | 本次审计范围内未发现 HTTP 接口 | 未做（不展示虚假入口） | ❌ FE-03 前置需 MEMORY-01 |
| 主动服务 / 调度 | 仅观察到 `/notices` 通知通道，无调度规则 CRUD 接口 | 未做 | ❌ FE-03 前置需 SCHEDULE-01 |
| 附件能力 | `SettingsView.images` 存在，但 `SendMessage` / `StreamRequest` 只有 `text`，无上传端点 | 未做附件按钮（不展示不可用入口） | ❌ 需 ATTACH-01 |
| 多标签页一致性 | —（纯前端） | `localStorage` 修订键 `ua.sessions.rev` + `storage` 事件：其他标签页新建/改名/删除/发消息后刷新列表与当前会话；`ua.appearance` 变化跨标签同步 | ✅ |
| 连接恢复 / 错误处理 | 连不上后端时 fetch reject | `ApiError(0, OFFLINE_HINT)` 统一文案；SSE 断流不重发有副作用请求，重拉 `GET /sessions/{id}` 以落盘事实为准；`AbortController` 取消旧请求、会话快速切换用 `openSeq` 防竞态 | ✅ |

---

## 5. 已实施的全部功能（按 TASK 对照）

**TASK-01 Git 基线与成果保护**：切分支 `fe/agent-c-fe00-02`；盘点全部改动区分前端/后端/构建产物；重建 `node_modules` junction；基线 `tsc -b` + `vite build`（`index-CZjjd7xM.js 702.64 kB`）+ `oxlint` 通过；提交 `9013e7b` 只含前端与 `FRONTEND_STATUS.md`。

**TASK-02 能力对齐**：完整阅读前后端源码建立第 4 节矩阵；结论直接驱动实现——任务中心用 `GET /sessions/{id}` 投影 + `/status` + `/approvals` 组合，不用模拟状态；缺端点全部写入第 7 节。

**TASK-03 工程架构整理**：按目标结构迁移并重写 import；拆 `App.tsx / styles.css / chat.ts / client.ts`；新增 `core/api/stream.ts`、`core/state/theme.ts`、`features/tasks/*`、`features/workspace/InspectorPanel.tsx / WorkspaceSwitcher.tsx`、`avatar/AvatarStage.tsx`、`app/urlState.ts / useNotices.ts`、`styles/{tokens,features,themes/professional}`。

**TASK-04 统一设计系统**：
- `AppearanceConfig { themeId, colorMode, avatarId, avatarEnabled, motionEnabled }`；`Whale Atelier`（`whale`，默认，完整保留）与 `Professional`（`professional`）两套皮肤 × 亮/暗/跟随系统；`system` 监听 `prefers-color-scheme`；URL 参数临时覆盖（`?skin=&theme=&avatar=&motion=`）优先于 localStorage，便于截图/分享；旧键迁移。
- DOM 契约：`<html data-skin="whale|professional" data-theme="light|dark" data-motion="on|off">`；`index.html` 首帧内联脚本与 `core/state/theme.ts` 规则一致，避免闪屏。
- 专业主题：中性灰纸面/墨色、蓝色强调、无装饰背景图、方角徽标显示 `UA`、无衬线正文、圆角统一 `--pro-radius`；为 Markdown/代码块/输入台/对话框/抽屉/设置标签给出一致克制样式。
- 减少动效：`data-motion="off"` 时 `features.css` 将动画/过渡压到 0.01ms；阿墨本身另遵循 `prefers-reduced-motion`。
- 主题切换、角色开关、跟随系统、减少动效、持久化均有自动化测试（`theme.test.ts`、`components.test.tsx`、`app.test.tsx`）。

**TASK-05 操作中台布局**：
- 左侧栏：`新建会话`、`搜索会话`、`主导航 › 任务中心`、`历史会话`（按今天/昨天/本周/更早分组）、底部 `WorkspaceSwitcher` + 会话计数 + `设置`。未完成能力（记忆/设备中心等）**不出现入口**。
- 顶栏：目的地切换 `对话 / 任务 / 家里`（家里仅后端启用时出现）、检视面板开关、文件浏览、主题明暗切换、设置。
- 中央工作区：流式消息、Markdown、代码高亮、工具卡、过程自动折叠（运行展开、结束/历史收成一行摘要）、审批弹窗、错误条、重同步条、目标/计划条、输入台（权限档位、阿墨/账本、插话/停止、字数）。
- 右侧可折叠 `InspectorPanel`：标签 `当前任务 / 执行活动 / 任务产物 / 运行信息`，宽 328px（≤1180 时 268px，≤1024 隐藏为轨道按钮），标签允许换行；与文件抽屉互斥展开（展开一方收起另一方，并记住 `ua.inspector.open`）。

**TASK-06 智能体工作区**：保留并增强：历史恢复（`?session=`）、流式输出、消息复制（既有）、工具参数/结果/耗时/审批决定展示、过程自动折叠、turn-end 错误展示、模型设置、工作区切换、三档权限、文件浏览与只读预览、执行中追加指令（steer + 回执 toast）、停止（cancel + abort）。附件：后端无接口，未做（记录 ATTACH-01）。会话通知 toast 与跨标签刷新已接。

**TASK-07 任务中心**：`TaskCenter` 独立视图（`?view=tasks`，侧栏/顶栏均可进入）：列表 + 筛选 chips（全部 / 需要我处理 / 进行中 / 已结束，带计数与"待核验"提示）、8s 轮询（页面隐藏停）、部分失败 banner、选中跟随刷新；详情展示任务目标、所属会话（标题 + id）、执行轮次（已开始/上限 + 目标相位 + revision）、执行时间、核验结论（state/source/reason/时间/证据）、权威验收条件、Todo 计划（完成数）、等待审批列表、人工确认表单、操作（打开会话 / 停止任务 / paused 与 background 说明）。状态集合：`执行中 / 等待审批 / 后台运行 / 已暂停 / 阻塞 / 待核验 / 已完成（已核验）/ 已达轮次上限 / 中断待恢复 / 普通会话`；`turn-end`、模型自述均不参与完成判定。

**TASK-08 持续运行与安全交互**：后台运行、暂停、阻塞、待核验、已达轮次上限、中断待恢复均来自后端真实投影；人工确认使用真实 `goal.id + goal.revision` 并按 409 `code` 精确提示且刷新（不误报成功）；审批弹窗只展示真实 `/approvals`；断线/崩溃恢复以 `GET /sessions/{id}` 落盘事件为准，未完成轮显示「未完成」；未提供的能力（暂停/继续、逐工具恢复提示、后台取消）不做假按钮，只做说明。

**TASK-09 通信可靠性**：`readSSE` 兼容 `\n\n`/`\r\n\r\n`、跨 chunk 拼帧、跳过 keepalive、坏帧丢弃；`useNotices` 指数退避重连 + 离线等待 + 重连后全量重同步；流结束未见 `turn-end` → 不视为完成 + 重同步条 + 重拉详情；重复事件（多标签 storage、notice）通过重拉 `GET /sessions/{id}` 幂等收敛；会话快速切换 `AbortController` + `openSeq`；卸载清理连接与计时器；不自动重发有副作用的 `POST /stream`。

**TASK-10 阿墨能力保护**：见第 2 节；新增 `AvatarStage`/`AVATARS` 注册表与 `AvatarRendererProps`（`mood/typing/onPoke/paused/onQuota`），后续 Live2D/口型/视觉跟随只需新增渲染器；未引入 Live2D/ASR/TTS/摄像头依赖。`fishBrain` 17 个单测覆盖饱腹消化、三档、动作池、台词分档、迁移。

**TASK-11 测试与质量**：第 8、9 节。

---

## 6. 组件拆分与设计系统落点

- **状态与纯函数优先**：`core/state/chat.ts`（事件→渲染项折叠）、`taskModel.ts`（后端信号→UI 状态，纯函数）、`taskService.ts`（数据加载，仅依赖 `api`）、`urlState.ts`（URL 读写）、`theme.ts`（外观解析/应用）均可脱离 React 单测。
- **组件职责**：`App` 编排；`Composer` 只管输入与角色挂载；`AvatarStage` 是角色渲染边界；`InspectorPanel` 只读展示；`TaskCenter` 自持加载/轮询/操作；`Sidebar` 导航 + 会话列表；`WorkspaceSwitcher` / `FileDrawer` 独立数据加载。
- **CSS 分层**：`tokens.css`（基础令牌）→ `base.css`（鲸鱼工坊全部既有规则，含 `[data-theme='light|dark']`）→ `themes/professional.css`（仅 `[data-skin='professional']` 覆盖）→ `features.css`（新功能 BEM 样式与响应式、`data-motion='off'`）。
- **响应式断点**：`1180px`（检视面板收窄）、`1360px`（隐藏输入台键盘提示）、`1024px`（隐藏检视面板为轨道）、`900px`（任务中心单列）、`720px`（外观网格单列、任务详情字段单列、确认表单纵向；移动端无文件抽屉/无检视面板）。

---

## 7. 后端接口需求清单（统一格式）

以下按任务书统一格式记录；全部**不阻塞** FE-00~02 本轮已交付内容，但影响 FE-03 及任务体验完整性。

### TASK-LIST-01 · 任务聚合列表端点
- 所属产品能力：任务中心（Task / Persistent）
- 现有后端实现：`assess_task(events, workspace)` 已产出每会话 `task` 投影；`PersistentTaskDriver` 内存中持有 `reports/rounds/inflight`；`GET /sessions/{id}` 已返回 `task/goal/todos`。
- 现有接口缺口：无跨会话任务查询；前端只能逐个会话拉详情（当前上限 24 个、并发 4），会议多时扫描慢且可能漏掉更早仍活跃的任务；无 `updated_at` 排序字段，只能按 `created` 排。
- 建议请求：`GET /tasks?status=active|blocked|waiting_approval|unverified|complete|all&limit=50&cursor=…`
- 建议响应：`{ items: Array<{ session_id, title, goal_id, objective, phase, task_status, drivable, reason, rounds_started, max_rounds, revision, completion_verified, verification_state, pending_approvals, updated_at, created_at }>, next_cursor }`
- 事件需求：复用 `/notices` 推 `task/changed`（`{session_id, task_status, goal_id, revision}`）
- 权限要求：仅本机回环可读（与现有读接口一致）
- 前端影响：`taskService.loadTaskOverview` 可退化为单次请求，`TaskCenter` 无需改 UI
- 是否阻塞：否

### TASK-PAUSE-01 / TASK-RESUME-01 · 目标级暂停 / 继续
- 所属产品能力：任务中心 · 持续运行
- 现有后端实现：`GoalPhase = active|paused|blocked|complete`；模型工具 `update_goal` 可暂停/恢复；`PersistentTaskDriver` 只驱动 `drivable`（active/needs_repair）会话。
- 现有接口缺口：无用户侧 HTTP 暂停/恢复端点。
- 建议请求：`POST /sessions/{id}/goal/pause {goal_id, revision, note?}`；`POST /sessions/{id}/goal/resume {goal_id, revision, note?}`
- 建议响应：`{ goal, audit: {goal_id, revision, action, at, note} }`；冲突沿用 409 `{detail:{code,message}}`（`GOAL_ID_MISMATCH/GOAL_REVISION_MISMATCH/GOAL_STATE_CONFLICT`）
- 事件需求：`/notices` → `quest/changed` 或 `task/changed`
- 权限要求：本机回环；写操作审计（人工操作来源）
- 前端影响：任务详情 `paused` 卡片出现「继续」按钮，`background` 出现「暂停」按钮
- 是否阻塞：否（当前只显示说明文字）

### TASK-CANCEL-01 · 后台驱动轮次取消
- 所属产品能力：任务中心 · 持续运行
- 现有后端实现：`POST /sessions/{id}/cancel` 只查 `state.runners`；后台 `PersistentTaskDriver` 驱动的轮次不在其中，返回 `cancelled=false`。
- 现有接口缺口：无法取消后台正在跑的轮次 / 让驱动器停止续跑（需要区分「取消当前轮」「暂停目标」）。
- 建议请求：`POST /sessions/{id}/cancel?scope=turn|driver`（或新增 `POST /sessions/{id}/driver/cancel`）
- 建议响应：`{ cancelled: boolean, scope: 'turn'|'driver', driver_stopped?: boolean }`
- 事件需求：`agent/turn-end`（reason=aborted）与 `task/changed`
- 权限要求：本机回环
- 前端影响：任务中心「停止任务」根据回执精确提示
- 是否阻塞：否

### TASK-RECOVER-01 · 崩溃 / 中断恢复提示投影
- 所属产品能力：Recovery / 任务中心
- 现有后端实现：`recovery_notes(events)` 解析 `TOOL_OUTCOME_UNKNOWN/TOOL_NOT_STARTED`；`assess_task` 对 `_open_turn` 返回 `needs_repair`。
- 现有接口缺口：`GET /sessions/{id}` 未返回 `recovery` 字段，前端只能显示「中断待恢复」，无法逐工具提示「执行结果未知，需确认后再继续」。
- 建议请求：`GET /sessions/{id}` 增加 `recovery: { pending_turn, notes: [{tool, tool_call_id, code, arguments}] }`（或独立 `GET /sessions/{id}/recovery`）
- 建议响应：同上结构
- 事件需求：`/notices` → `task/changed`（needs_repair）
- 权限要求：本机回环
- 前端影响：任务详情与对话时间线对未知结果工具卡加警示徽标
- 是否阻塞：否

### TASK-SUBAGENT-01 · 子代理记录归属主任务
- 所属产品能力：任务中心
- 现有后端实现：`SessionMeta.parent_session` 字段存在；未见子代理轮次汇总进主任务的字段。
- 现有接口缺口：主任务详情无法列出子代理调用、状态与产物。
- 建议请求：`GET /tasks/{session_id}` 或 `GET /sessions/{id}/subagents` → `{ items: [{child_session_id, role, status, started_at, ended_at, summary, artifacts}] }`
- 建议响应：同上
- 事件需求：`/notices` → `subagent/changed`
- 权限要求：本机回环
- 前端影响：任务详情新增「子代理」分组（本轮未做该分组）
- 是否阻塞：否

### NOTICE-BG-01 / JOB-API-01 · 后台任务与审批事件通知
- 所属产品能力：Persistent 后台执行 / 主动通知
- 现有后端实现：`JobManager` 发出 `job/started`、`job/finished`（仅进程内）；`/notices` 推 `agent/notice {text}`；审批靠前端轮询 `/approvals`。
- 现有接口缺口：无结构化后台任务/审批事件，前端在非当前会话时无法即时得知审批请求或任务状态变化（只能 3~8s 轮询）。
- 建议请求：`/notices` 增加事件类型 `task/approval-requested`、`job/state`；可选 `GET /jobs?active=1`（带 `JobInfo` 与所属 `session_id`）
- 建议响应：`{type:'task/approval-requested', data:{session_id, tool_call_id, tool, danger, reason}}`；`{type:'job/state', data:{id, name, state, session_id, error?, finished?}}`
- 事件需求：同上（SSE）
- 权限要求：本机回环
- 前端影响：`onNoticeFrame` 收到后直接弹出审批/刷新对应会话，减少轮询
- 是否阻塞：否

### ATTACH-01 · 附件上传与发送
- 所属产品能力：Chat 输入 / 多模态
- 现有后端实现：`SettingsView.images` 开关存在；`SendMessage` 与 `StreamRequest` 仅 `text`。
- 现有接口缺口：无上传/附件引用端点，无消息附件字段。
- 建议请求：`POST /sessions/{id}/attachments`（multipart 或 base64 JSON）→ `{attachment_id, name, mime, size}`；`POST /sessions/{id}/stream` 支持 `attachments: [attachment_id]`
- 建议响应：上传返回附件元数据；流请求照旧 SSE
- 事件需求：无（随 `user/message` 落盘附件元数据）
- 权限要求：本机回环；大小/类型限制与 `settings.images` 联动
- 前端影响：`Composer` 增加附件按钮与预览条（本轮按「不展示不可用入口」原则未加）
- 是否阻塞：否

### 其他约束记录（不另开编号）
- `POST /sessions/{id}/goal` 仅回环地址可调用（本机桌面端不受影响）。
- `POST /sessions/{id}/goal/confirm` 冲突以 409 + `detail.code` 返回，前端已按 code 处理（不依赖 message 文案）。
- `GET /sessions` 返回全部会话（无分页/无 `updated_at`），任务中心本地按 `created` 取最近 24 个；若后端新增 `updated_at` 与分页，前端可平滑升级（并入 TASK-LIST-01）。

---

## 8. 自动化测试结果

命令（在 `frontend/` 下）：`npm test`（`vitest run`）、`npm run build`（`tsc -b && vite build`）、`npx oxlint src tests`。

| 测试文件 | 用例数 | 覆盖点 |
| --- | --- | --- |
| `tests/taskModel.test.ts` | 14 | 任务状态映射（全部 10 种 UI 状态与优先级）、核验/可确认前提、审批原因优先级、排序、标题、409 冲突文案 |
| `tests/taskService.test.ts` | 6 | 候选任务过滤、running 才查 approvals、普通会话不查 status、部分失败 partial、limit 扫描最近 N、status 失败退化 |
| `tests/theme.test.ts` | 20 | 默认外观、脏值夹紧、旧键迁移、URL 覆盖、写入广播与旧键同步、system 解析、`data-*` 写入、watchSystemTheme、isSkinId |
| `tests/chat.test.ts` | 15 | 历史回放 `rebuild`（user/assistant/思考/tool/error/code）、未结束轮保持 `incomplete`、压缩注记定位与归属、流式 delta 合并、新 assistant 段、notice、finish 兜底、hydrate 覆盖、statusOfReason、describeTurnError、formatDuration |
| `tests/sse.test.ts` | 13 | 跨分片拼帧、CRLF、keepalive、坏 JSON 丢弃、无 body、streamTurn 请求体/编码/409 code/离线/AbortError、streamNotices、sendMessage |
| `tests/client.test.ts` | 10 | ApiError detail 字符串/对象 code、非 JSON 错误体、离线提示、204、confirm CAS 请求体、decide/steer、409 code 暴露 |
| `tests/fishBrain.test.ts` | 17 | 饱腹/消化/离线扣除/上限、旧键迁移、坏存储、三档频率与事件、锚点、时间常量、台词分档、动作池（重/安静/活泼）、间隔、九种动作时长 |
| `tests/useNotices.test.tsx` | 4 | 连接 frame 转发、断开→offline、`online` 重连并触发 onReconnect、报错记录、卸载中止 |
| `tests/components.test.tsx` | 21 | AvatarStage 关闭不挂载/开启渲染阿墨；Composer 发送、Shift+Enter、运行中插话、停止、账本读取；ApprovalDialog 三按钮；Sidebar 导航/搜索/设置；WorkspaceSwitcher 选项/禁用/切换；InspectorPanel 四标签/产物过滤/运行信息/收起轨道；TaskCenter 真实状态渲染、人工确认参数、409 冲突、停止回执、打开会话、筛选；SettingsDialog LookPane 皮肤/明暗/角色/动效/频率；FileDrawer 预览与浏览模式 |
| `tests/app.test.tsx` | 7 | App 集成：`?session=` 历史回放与过程展开、`?view=tasks` 与切回对话、审批弹窗拒绝回传并关闭、SSE 实时渲染 + 断流未收 turn-end 显示「未完成」并重同步、顶栏主题切换写 `data-theme` 与 `ua.appearance`、`?skin=professional&theme=light&avatar=off&motion=off` 首屏、打开/关闭文件抽屉 |
| **合计** | **127（10 文件，全绿）** | 连续运行 4 次均通过（已修复一处详情落位竞态） |

质量门禁：

| 项 | 结果 |
| --- | --- |
| `npx tsc -b` | 0 error（`vitest.config.ts` 独立于 `vite.config.ts`，避免 vitest3/vite8 插件类型冲突） |
| `npm run build` | 成功；`dist/assets/index-C5xQWxbJ.js 737.39 kB`（gzip 231.96 kB）；仅有 chunk >500kB 提示（既有） |
| `npx oxlint src tests` | 0 error，17 warning（全部为既有代码的 hooks 建议类规则，如 `set-state-in-effect`，非阻塞）；测试文件无 error |
| 测试执行时间 | 约 5.6s（jsdom） |

**Mock 与真实边界**：以上 127 例全部是 Mock（mock `api` / `stream` / `fetch`）的确定性测试，用于验证逻辑与契约；真实后端联调见第 9 节，两者分开陈述，生产代码不含任何 Mock 数据。

---

## 9. 真实后端联调结果

- 后端：桌面端后台进程 `127.0.0.1:57702`（`/healthz` 200，settings `model=deepseek-v4.1-flash, provider=opencode-go`）。
- 开发服务器：`UA_BACKEND=http://127.0.0.1:57702 npx vite --port 5199 --strictPort`（`http://localhost:5199`；注意 Vite 仅监听 localhost，不是 127.0.0.1）。
- 联调脚本：`frontend/e2e/real_backend_smoke.py`（只读：不审批、不取消、不改任何真实会话），命令：
  ```bash
  python frontend/e2e/real_backend_smoke.py
  # 可选：UA_FE_URL / UA_E2E_OUT / UA_CHROME / UA_E2E_SESSION
  ```
  （`npm run e2e` 等价；输出目录默认 `frontend/e2e/out`，已 gitignore。）
- 结果：**27 张截图，0 个 console/page error，0 处横向溢出**，`report.json` 记录每张图的 `skin/theme/motion/fish/inspector/sidebar/scrollWidth/innerWidth`。
- 真实样本会话 `s_20261217T123112_c94a43`（标题「前端联调 · 任务中心」，目标「整理前端联调清单并核对 README 存在」，`max_rounds=2`，验收 `file_exists README.md`）：由后端 `PersistentTaskDriver` 自动进入执行；后续因真实待审批 `shell` 在 300s 内无人处理，后端自动置为 `blocked`（`TOOL_DENIED: approval for shell timed out after 300.0s`，`goal phase=blocked, revision=3, rounds_started=1`，238 条事件，4 条 Todo）。前端任务中心实测展示「阻塞」卡片与完整详情（所属会话、轮次 1/2、阻塞原因、验收条件、Todo、打开会话），对话页历史回放实测展示「已拦截 step budget exhausted (24) · 24 步 · 49 个工具 · 12m 47s · 展开过程」的折叠摘要，右侧检视面板展示同一任务的阻塞原因与 Todo。
- 该真实样本**未做任何修改**（未审批、未取消、未删除），保留在后端作为 `blocked` 状态的真实数据；是否清理由后端侧决定。
- 结论：历史会话恢复、SSE 实时渲染、通知长连接、任务中心真实相位（含等待审批→阻塞变化）、人工确认入口条件（仅 `unverified` 显示）、文件抽屉（工作区树/文件）、工作区切换、设置读取均与真实后端联通。

---

## 10. 桌面、平板、手机及四种主题截图

位置：`C:/Users/admin/WorkBuddy/Worktrees/industry-agent/main-0bff66d5/.workbuddy/preview/fe02/`（**本地证据目录，已被 gitignore，不入库**；脚本可随时复现，见第 9 节）。

| 组 | 文件 | 说明 |
| --- | --- | --- |
| 4 视口 × 4 主题（16 张） | `{desktop,laptop,tablet,phone}-{whale,professional}-{light,dark}.png` | 视口 1920×1080 / 1200×820 / 768×1024 / 390×760；采集到 `skin/theme` 与参数一致、`motion=on`、无横向溢出；桌面与 1200 宽展示右侧检视面板，平板/手机收起为轨道或隐藏；手机不挂载文件抽屉入口外的多余列 |
| 任务中心（5 张） | `tasks-{desktop,laptop,tablet,phone}-professional-light.png`、`tasks-desktop-whale-dark.png` | 真实后端样本显示「阻塞」卡片（联调当时曾显示「等待审批」）；桌面/平板双列，手机单列；鲸鱼深色下同样可用 |
| 历史会话回放（3 张） | `history-desktop-whale-dark.png`、`history-desktop-professional-light.png`、`history-phone-whale-dark.png` | `?session=s_20261217T123112_c94a43`，展示用户消息、目标/计划条、折叠过程摘要、工具数、任务进度 |
| 专业主题 + 关闭角色 + 减少动效（2 张） | `noavatar-desktop-professional-light.png`、`noavatar-phone-professional-light.png` | 验证 `avatar=off` 时不挂载阿墨、`motion=off`，主题仍为专业浅色 |
| 设置 › 外观（3 张） | `settings-look-desktop-whale-dark.png`（脚本）、`settings-look-1920.png`、`settings-look-390.png`（补充） | 主题皮肤卡片、颜色模式三项、显示角色开关、频率三档、动效开关；桌面 880×640 面板内滚动，手机 560 高度内滚动，均无溢出 |

视觉检查记录：修复了首轮截图发现的四处问题并复验——①侧栏底部会话计数/设置被挤成竖排 → 改为列向容器 + 横向 footrow；②检视面板第 4 个标签被裁切 → 面板 328px + 标签允许换行；③1200 宽下输入台 `Enter 发送` 提示与按钮重叠 → ≤1360px 隐藏 kbd 提示；④专业主题顶栏徽标为空白方块 → `::before content:"UA"`。

---

## 11. 遗留问题、风险及回滚方式

**遗留问题 / 风险**

1. **任务列表为组合实现**：`loadTaskOverview` 只扫最近 24 个会话，会话很多时更早的活跃任务可能不出现（详情页仍可通过 `?view=tasks&session=` 直接拉取）；等 `TASK-LIST-01` 后替换。
2. **无暂停/继续/后台取消/逐工具恢复提示**：界面如实显示说明，不是缺陷伪造；依赖 `TASK-PAUSE-01/RESUME-01/CANCEL-01/RECOVER-01`。
3. **轮询成本**：当前会话审批 0.9s/3s 轮询、任务中心 8s 轮询；页面隐藏时任务中心停止轮询，对话页轮询未因隐藏暂停（影响很小，后续可统一）。
4. **App.tsx 仍 ~966 行**：功能已拆组件，但编排集中；FE-03 引入更多目的地（记忆/设备中心）前建议把"外观/文件抽屉/审批/任务刷新"抽成 hooks。
5. **专业主题覆盖范围**：Home（家里）页与部分旧组件（ToolCard/WidgetView/GoalBar 等）主要继承基础令牌，专业主题下可用但未逐一做专项微调；后续 FE-03 视觉巡检补齐。
6. **`/sessions` 无 `updated_at`**：任务中心与侧栏只按 `created` 排序（原有行为）。
7. **真实后端联调样本**：`s_20261217T123112_c94a43` 现为 `blocked`，留在后端；联调过程未产生新的未处理审批（原审批已超时关闭）。
8. **构建体积**：主 chunk 737 kB（gzip 232 kB），高于 500 kB 提示阈值；非本轮引入（基线 702 kB），FE-08 可做路由级拆分（Home/Tasks 懒加载）。
9. **测试环境**：`frontend/tests` 不在 `tsconfig.app.json` include 内（`tsc -b` 只查 `src`）；测试类型由 vitest 转译 + oxlint 兜底，如需严格类型检查可增加 `tsconfig.test.json`。
10. **Worktree 依赖**：`node_modules` 是指向主仓的 Junction，属于本机环境约定；新机器需 `npm install`（`package-lock.json` 已更新）。

**回滚方式**

- 整批回滚：`git reset --hard 9013e7b`（仅在前端分支 `fe/agent-c-fe00-02` 上操作；不会触碰工作区里未提交的 `cli.py`/`tui.py`，但 `reset --hard` 会覆盖已跟踪文件，回滚前先确认或 stash）。
- 按提交回退（推荐，保留历史）：`git revert 580657b`（移除测试/脚本）、`git revert 0d1dd11`（回到基线前端）；`development_plan/` 报告可单独 `git revert`。
- 单功能降级：外观默认仍为 `whale + dark`，不受影响；`?skin=whale&theme=dark&avatar=on&motion=on` 可强制回到原视觉；`data-motion="off"` 仅减少动效。
- 数据无迁移破坏：新 localStorage 键 `ua.appearance`、`ua.inspector.open`、`ua.sessions.rev` 与旧键并存；删除 `ua.appearance` 后自动回到旧键/默认值。

---

## 12. 后续 FE-03 ~ FE-08 建议

- **FE-03 主动服务 / 记忆 / 扩展 / 设备中心**：先与 Agent B 对齐第 7 节的 `MEMORY-01`、`SCHEDULE-01`、`NOTICE-BG-01`、`JOB-API-01` 接口设计；在左侧导航用"能力分组"容纳记忆、设备、技能/工具（仅在对应接口可用时展示入口）；设备中心复用既有 `home/*` 组件与 `/api/home/*`，避免重写。
- **FE-04 Avatar 独立化与角色系统**：直接扩展 `avatar/AvatarStage.tsx` 的 `AVATARS` 注册表与 `AvatarRendererProps`；角色包 manifest 建议包含 `id/label/preview/recommendedThemeId/assetLicense`；`AppearanceConfig.avatarId` 已支持多角色类型扩展；把 `themeId` 推荐逻辑放在角色包选择时提示，不强制改主题。
- **FE-05 桌面人物与高级动画**：沿用 `AvatarStage` 作为渲染边界，桌面模式（透明置顶/拖动吸附）作为新渲染宿主接入；不改中台与 `fishBrain` 的 localStorage 契约；新增 `motionEnabled` 与 `prefers-reduced-motion` 双重约束。
- **FE-06 语音与视觉交互**：在 `AvatarRendererProps` 增加 `speechState/onVadStart…` 等可选字段，由独立 hook 接入 ASR/TTS/VAD（参考 Open-LLM-VTuber 分层），不把语音依赖塞进 `Composer`/`App`；注意隐私开关与本地优先。
- **FE-07 多设备协同**：届时 `/notices` 需结构化设备/任务事件（第 7 节）、`GET /tasks` 提供跨端一致列表；前端 `ua.sessions.rev` 机制可升级为 BroadcastChannel + 服务端事件驱动；手机端补充审批入口（当前审批只在对话页弹窗）。
- **FE-08 产品体验与完整验收**：补路由级代码拆分（Home/Tasks 懒加载）降低主 chunk；补齐专业主题对 Home 与边缘组件的视觉巡检；补 E2E 真实后端自动断言（审批/确认 409 需后端测试会话或隔离工作区，避免污染真实会话）；完善错误恢复的用户引导（重连提示已就位，可加手动重试按钮）；持续运行验收矩阵建议覆盖 `waiting_approval / background / paused / blocked / unverified / verified / exhausted / interrupted` 八态的真实后端样本。
