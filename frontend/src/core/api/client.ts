import type {
  AgentHubView,
  ApprovalRequest,
  AttachmentUploadResult,
  CustomAgentInput,
  CancelResult,
  ChangeApplyResult,
  ChangeListResponse,
  ChangeRevertAllResult,
  ChangeRevertResult,
  ConfirmCompletionResult,
  EventRuleView,
  ExperienceCreateInput,
  ExperienceDetailView,
  ExperienceListPage,
  ExperienceRecordView,
  ExtensionsStatus,
  FilePreview,
  GoalAmendInput,
  GoalControlResult,
  GoalCreateInput,
  GoalMutationResult,
  GroupDispatchResult,
  GroupRouting,
  GroupState,
  GroupTaskMutationResult,
  HeartbeatStatusView,
  HeartbeatTaskDetail,
  InboxReceipt,
  JobsView,
  LocalPlugin,
  LocalPluginPreview,
  LoginDevice,
  OwnerSession,
  LlmContextEvents,
  LlmTraceDetail,
  LlmTraceDiff,
  LlmTraceStatus,
  LlmTraceSummary,
  MemoryCreateInput,
  MemoryDeleteResult,
  MemoryListPage,
  MemoryPatchInput,
  MemoryRecordView,
  ModelProfileInput,
  ModelProfilePatch,
  ModelsView,
  ModelTestResult,
  NoticeAckResult,
  InboxNotification,
  NoticeHistoryView,
  PendingQuestion,
  ProactiveDecisionView,
  ProactiveStatusView,
  ProjectTaskInput,
  ProjectTaskReceipt,
  RecoveryView,
  ReminderList,
  ReminderView,
  ReplayEventsView,
  ReverifyResult,
  RuntimeInfo,
  ScheduleView,
  SessionContextView,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  SettingsPatch,
  SettingsView,
  SkillError,
  SkillInfo,
  SubagentsView,
  TaskHistoryEntry,
  TaskMemoryView,
  TaskPolicy,
  TaskRoundBudget,
  TasksPage,
  TaskViewRecord,
  ToolInfo,
  TreeResponse,
  TriggerView,
  UsageView,
  WorldInfo,
  WorkspaceOption,
  UpdateStatusView,
  WorkspacesView,
  WorktreeInfo,
} from '../contracts/types'

import { ApiError, ENDPOINT_UNAVAILABLE, request } from './request'
export { ApiError, ENDPOINT_UNAVAILABLE, OFFLINE_HINT, errorText, parseApiErrorBody, toApiError, type ParsedApiErrorBody } from './request'

/** 拼查询串：跳过 undefined / null / 空串，避免把 "undefined" 发给后端。 */
function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

/** FE-04：后端 503 FEATURE_UNAVAILABLE（旧后端 / UA-2 能力缺失）判定。 */
export function isFeatureUnavailable(err: unknown): boolean {
  return err instanceof ApiError && err.status === 503 && err.code === 'FEATURE_UNAVAILABLE'
}

/** 接口不支持（旧后端缺路由、未上线接口或明确 503 未装配）：界面应如实降级而非报原始解析错。 */
export function isEndpointUnavailable(err: unknown): boolean {
  return (
    err instanceof ApiError &&
    (err.code === ENDPOINT_UNAVAILABLE ||
      err.status === 404 ||
      err.status === 405 ||
      err.status === 501 ||
      isFeatureUnavailable(err))
  )
}

/**
 * 工具态六栏：只读后端 `/tools` 返回的字段（以及未来后端可能补充的同名字段）
 * 并展示；缺字段一律 `unknown`，不按 world/source/danger 推断任何状态。
 */
export type ToolStateKey =
  | 'installed'
  | 'allowed'
  | 'started'
  | 'discoverable'
  | 'declared'
  | 'invoked'

export const TOOL_STATE_LABELS: Record<ToolStateKey, string> = {
  installed: '已安装',
  allowed: '已允许',
  started: '已启动',
  discoverable: '可发现',
  declared: '本请求已声明',
  invoked: '实际调用',
}

export const TOOL_STATE_KEYS: readonly ToolStateKey[] = [
  'installed',
  'allowed',
  'started',
  'discoverable',
  'declared',
  'invoked',
]

const TOOL_STATE_FIELDS: Record<ToolStateKey, readonly string[]> = {
  installed: ['installed'],
  allowed: ['allowed'],
  started: ['started'],
  discoverable: ['discoverable'],
  declared: ['declared_in_request', 'declared'],
  invoked: ['invoked', 'called'],
}

function formatState(value: unknown): string {
  if (typeof value === 'boolean') return value ? 'yes' : 'no'
  if (typeof value === 'number' || typeof value === 'string') return String(value)
  return 'unknown'
}

/** 读后端字段；字段不存在时返回 `unknown`，绝不编造。 */
export function readToolState(tool: ToolInfo, key: ToolStateKey): string {
  const record = tool as unknown as Record<string, unknown>
  for (const field of TOOL_STATE_FIELDS[key]) {
    const value = record[field]
    if (value !== undefined && value !== null) return formatState(value)
  }
  return 'unknown'
}

/** 受限环境变量的公开视图：后端永不返回 value。 */
export interface EnvVarView {
  name: string
  description: string
  has_value: boolean
  created_at: string
  updated_at: string
}

export const api = {
  identity: () => request<OwnerSession>('/api/auth/session', { cache: 'no-store' }),
  pairDevice: (code: string, name: string) => request<OwnerSession>('/api/auth/session', {
    method: 'POST', body: JSON.stringify({ code, device_name: name }),
  }),
  logout: () => request<void>('/api/auth/session', { method: 'DELETE' }),
  pairCode: () => request<{ code: string; expires_in: number }>('/api/auth/pair-codes', { method: 'POST' }),
  loginDevices: () => request<{ current_id: string; devices: LoginDevice[] }>('/api/auth/devices', { cache: 'no-store' }),
  revokeDevice: (id: string) => request<void>(`/api/auth/devices/${encodeURIComponent(id)}/revoke`, { method: 'POST' }),

  listSessions: () => request<SessionMeta[]>('/sessions'),

  /**
   * 新建会话。旧调用传字符串仍建个人会话；项目会话显式传 personal:false + workspaceRoot；
   * `modelId` 可选，新会话从第一轮起就绑定该模型档案（缺省跟随默认模型）。
   */
  createSession: (
    input?:
      | string
      | {
          title?: string
          personal?: boolean
          workspaceRoot?: string
          modelId?: string | null
          worktree?: boolean
          agentId?: string | null
          /** 群聊（M2）：kind=group 时带参与者与路由，不能同时带 agentId。 */
          kind?: 'chat' | 'group'
          participants?: Array<{
            agent_id: string
            name?: string | null
            model?: string
            role?: 'host' | 'member'
          }>
          routing?: GroupRouting
          turnBudget?: number
        },
  ) => {
    const options: {
      title?: string
      personal?: boolean
      workspaceRoot?: string
      modelId?: string | null
      worktree?: boolean
      agentId?: string | null
      kind?: 'chat' | 'group'
      participants?: Array<{
        agent_id: string
        name?: string | null
        model?: string
        role?: 'host' | 'member'
      }>
      routing?: GroupRouting
      turnBudget?: number
    } =
      typeof input === 'string' || input === undefined
        ? { title: input, personal: true }
        : input
    return request<SessionMeta>('/sessions', {
      method: 'POST',
      body: JSON.stringify({
        title: options.title ?? null,
        personal: options.personal ?? true,
        ...(options.workspaceRoot ? { workspace_root: options.workspaceRoot } : {}),
        ...(options.modelId ? { model_id: options.modelId } : {}),
        ...(options.worktree ? { worktree: true } : {}),
        ...(options.agentId ? { agent_id: options.agentId } : {}),
        ...(options.kind === 'group' ? { kind: 'group' } : {}),
        ...(options.participants ? { participants: options.participants } : {}),
        ...(options.routing ? { routing: options.routing } : {}),
        ...(typeof options.turnBudget === 'number' ? { turn_budget: options.turnBudget } : {}),
      }),
    })
  },

  /** 会话创建后挂载/切换/取消工作区；path 为 null 或 detach=true 表示取消挂载。 */
  setSessionWorkspace: (
    sessionId: string,
    input: { path: string | null; worktree?: boolean; detach?: boolean },
  ) =>
    request<SessionMeta>(`/sessions/${encodeURIComponent(sessionId)}/workspace`, {
      method: 'POST',
      body: JSON.stringify({
        path: input.path,
        ...(input.worktree ? { worktree: true } : {}),
        ...(input.detach ? { detach: true } : {}),
      }),
    }),

  getSession: (id: string, signal?: AbortSignal) =>
    request<SessionDetail>(`/sessions/${encodeURIComponent(id)}`, { signal }),

  sessionStatus: (id: string, signal?: AbortSignal) =>
    request<SessionStatus>(`/sessions/${encodeURIComponent(id)}/status`, { signal }),

  /** 运行中插话：下一个 step 边界进上下文。空闲时后端返回 409。 */
  steer: (id: string, text: string) =>
    request<InboxReceipt>(`/sessions/${encodeURIComponent(id)}/steer`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),

  /**
   * 用户侧创建目标（仅本机回环；远程请求后端返回 403 `LOCAL_LOOPBACK_ONLY`）。
   * 会话正在跑一轮时返回 409。验收条件只有这条入口能写，模型工具改不了。
   */
  createGoal: (id: string, input: GoalCreateInput) =>
    request<GoalMutationResult>(`/sessions/${encodeURIComponent(id)}/goal`, {
      method: 'POST',
      body: JSON.stringify({
        objective: input.objective,
        max_rounds: input.max_rounds ?? null,
        conditions: input.conditions ?? [],
        source: 'user:api',
        note: input.note ?? null,
      }),
    }),

  /** 修订目标（CAS：带当前 goal_id + revision）；改原文或条件会让后端作废旧核验。 */
  amendGoal: (id: string, input: GoalAmendInput) =>
    request<GoalMutationResult>(`/sessions/${encodeURIComponent(id)}/goal/acceptance`, {
      method: 'POST',
      body: JSON.stringify({
        goal_id: input.goal_id,
        revision: input.revision,
        ...(input.objective !== undefined ? { objective: input.objective } : {}),
        ...(input.max_rounds !== undefined ? { max_rounds: input.max_rounds } : {}),
        ...(input.conditions !== undefined ? { conditions: input.conditions } : {}),
        source: 'user:api',
        note: input.note ?? null,
      }),
    }),

  // —— 变更审阅（GAP-P0-B）：列表只读；应用/撤销/全部撤销仅本机回环 ——

  /** 本会话的变更台账（含 pending 提议），按创建时间倒序。 */
  listChanges: (sessionId: string) =>
    request<ChangeListResponse>(`/sessions/${encodeURIComponent(sessionId)}/changes`),

  /** 应用一条 pending 提议；文件在提议后被改过时 409 + code=FS_STALE_VERSION。 */
  applyChange: (sessionId: string, changeId: string) =>
    request<ChangeApplyResult>(
      `/sessions/${encodeURIComponent(sessionId)}/changes/${encodeURIComponent(changeId)}/apply`,
      { method: 'POST' },
    ),

  /** pending → 丢弃（不改盘）；applied → 回滚到变更前；stale 未 force 时 409 FS_STALE_VERSION。 */
  revertChange: (sessionId: string, changeId: string, force = false) =>
    request<ChangeRevertResult>(
      `/sessions/${encodeURIComponent(sessionId)}/changes/${encodeURIComponent(changeId)}/revert`,
      { method: 'POST', body: JSON.stringify({ force }) },
    ),

  /** 倒序撤销本会话全部 applied 变更（跳过 revert_change 自身），遇首败即停。 */
  revertAllChanges: (sessionId: string, force = false) =>
    request<ChangeRevertAllResult>(
      `/sessions/${encodeURIComponent(sessionId)}/changes/revert-all`,
      { method: 'POST', body: JSON.stringify({ force }) },
    ),

  /** 人工确认完成：必须带后端真实 goal_id + revision（CAS），冲突返回 409 + code。 */
  confirmCompletion: (id: string, goalId: string, revision: number, note?: string) =>
    request<ConfirmCompletionResult>(`/sessions/${encodeURIComponent(id)}/goal/confirm`, {
      method: 'POST',
      body: JSON.stringify({ goal_id: goalId, revision, note: note ?? null }),
    }),

  renameSession: (id: string, title: string) =>
    request<SessionMeta>(`/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify({ title }),
    }),

  deleteSession: (id: string) =>
    request<{ deleted: boolean }>(`/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  /**
   * 取消会话。无 `scope` 时保持旧形状（仅 `{cancelled}`），带 scope 时返回扩展字段：
   * turn=停止当前前台轮次；driver=停止后台驱动；all=两者并拒绝待审批。
   */
  cancel: (id: string, scope?: 'turn' | 'driver' | 'all') =>
    request<CancelResult>(`/sessions/${encodeURIComponent(id)}/cancel`, {
      method: 'POST',
      ...(scope ? { body: JSON.stringify({ scope }) } : {}),
    }),

  /** 目标控制（CAS：带 goal_id + revision；409 code 见 confirmConflictMessage）。 */
  pauseGoal: (id: string, goalId: string, revision: number, note?: string) =>
    request<GoalControlResult>(`/sessions/${encodeURIComponent(id)}/goal/pause`, {
      method: 'POST',
      body: JSON.stringify({ goal_id: goalId, revision, note: note ?? null }),
    }),

  resumeGoal: (id: string, goalId: string, revision: number, note?: string) =>
    request<GoalControlResult>(`/sessions/${encodeURIComponent(id)}/goal/resume`, {
      method: 'POST',
      body: JSON.stringify({ goal_id: goalId, revision, note: note ?? null }),
    }),

  clearGoal: (id: string, goalId: string, revision: number, note?: string) =>
    request<GoalControlResult>(`/sessions/${encodeURIComponent(id)}/goal/clear`, {
      method: 'POST',
      body: JSON.stringify({ goal_id: goalId, revision, note: note ?? null }),
    }),

  /** 人工触发重新核验：绕过已落盘结论重跑核验器（仅对已声明完成且未通过核验的目标）。 */
  reverifyGoal: (id: string, goalId: string, revision: number) =>
    request<ReverifyResult>(`/sessions/${encodeURIComponent(id)}/goal/reverify`, {
      method: 'POST',
      body: JSON.stringify({ goal_id: goalId, revision }),
    }),

  /** 跨会话任务聚合（后端有界扫描 + 偏移分页；旧后端 404 → 调用方回退）。 */
  tasks: (params: { status?: string; goalId?: string; limit?: number; cursor?: string } = {}, signal?: AbortSignal) =>
    request<TasksPage>(
      `/task-views${qs({
        status: params.status,
        goal_id: params.goalId,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal, cache: 'no-store' },
    ),

  taskPolicy: () => request<TaskPolicy>('/settings/effective', {
    cache: 'no-store', signal: AbortSignal.timeout(15000),
  }),

  createTask: (input: ProjectTaskInput) => request<{ task: ProjectTaskReceipt }>('/tasks', {
    method: 'POST', body: JSON.stringify(input), signal: AbortSignal.timeout(30000),
  }),

  /** 单条任务视图：`taskId` 为正式任务 ID；兼容 `goal:<session_id>` 只读投影。 */
  task: (taskId: string, signal?: AbortSignal) =>
    request<TaskViewRecord & { recovery?: RecoveryView }>(
      `/task-views/${encodeURIComponent(taskId)}`,
      { signal, cache: 'no-store' },
    ),

  taskHistory: (taskId: string, signal?: AbortSignal) =>
    request<{ history: TaskHistoryEntry[] }>(
      `/tasks/${encodeURIComponent(taskId)}/history`,
      { signal, cache: 'no-store' },
    ),

  /** 按 task_id 控制统一任务（暂停/恢复/取消/归档）。 */
  taskControl: (
    taskId: string,
    action: 'pause' | 'resume' | 'cancel' | 'archive',
    reason?: string,
  ) =>
    request<{ task: unknown; cancellation?: unknown }>(
      `/tasks/${encodeURIComponent(taskId)}/control/${action}`,
      { method: 'POST', body: JSON.stringify({ reason: reason ?? '' }) },
    ),

  extendTaskBudget: (id: string, revision: number, additional: number) =>
    request<{ task: { id: string; revision: number; status: string; round_budget: TaskRoundBudget } }>(
      `/tasks/${encodeURIComponent(id)}/round-budget`, {
        method: 'POST', signal: AbortSignal.timeout(30000),
        body: JSON.stringify({ expected_revision: revision, additional_rounds: additional }),
      },
    ),

  /** 按 task_id 修改任务书（改要求，expected_revision 做 CAS）。 */
  taskAmend: (
    taskId: string,
    patch: {
      objective?: string
      requirements?: string[]
      expected_revision?: number
      reason?: string
    },
  ) =>
    request<{ task: unknown }>(`/tasks/${encodeURIComponent(taskId)}/brief`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),

  /** 按 task_id 写入人工核验结论。 */
  taskVerify: (
    taskId: string,
    input: { verified: boolean; reason?: string; evidence?: string[] },
  ) =>
    request<{ task: unknown }>(`/tasks/${encodeURIComponent(taskId)}/verify`, {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  /** B3/D1：按 task_id 触发后端权威重新核验（SYSTEM 重算，前端不得伪造 verified）。 */
  taskReverify: (taskId: string, reason?: string) =>
    request<{
      task: {
        verification?: { verified?: boolean; reason?: string; source?: string } | null
      }
    }>(`/tasks/${encodeURIComponent(taskId)}/reverify`, {
      method: 'POST',
      body: JSON.stringify({ reason: reason ?? '' }),
    }),

  /** FIX-05：确认模型提出的要求变更提案（管理会话身份，服务端校验 hash/令牌/版本）。 */
  /** FIX-05/CLOSE-03：确认变更提案——必须携带页面展示的 proposal_hash，
   * 后端不一致返回 409（提案已被替换或已处理）。 */
  taskBriefChangeConfirm: (taskId: string, proposalHash: string, reason?: string) =>
    request<{ task: unknown }>(
      `/tasks/${encodeURIComponent(taskId)}/brief-change/confirm`,
      { method: 'POST', body: JSON.stringify({ proposal_hash: proposalHash, reason: reason ?? '' }) },
    ),

  /** FIX-05/CLOSE-03：拒绝变更提案——与确认遵循同一版本一致性规则。 */
  taskBriefChangeReject: (taskId: string, proposalHash: string, reason?: string) =>
    request<{ task: unknown }>(
      `/tasks/${encodeURIComponent(taskId)}/brief-change/reject`,
      { method: 'POST', body: JSON.stringify({ proposal_hash: proposalHash, reason: reason ?? '' }) },
    ),

  subagents: (sessionId: string, signal?: AbortSignal) =>
    request<SubagentsView>(`/sessions/${encodeURIComponent(sessionId)}/subagents`, { signal }),

  /** 按 seq 增量回放白名单内的产品事件（断线/轮询补洞）。 */
  events: (
    sessionId: string,
    params: { afterSeq?: number; limit?: number; signal?: AbortSignal } = {},
  ) =>
    request<ReplayEventsView>(
      `/sessions/${encodeURIComponent(sessionId)}/events${qs({
        after_seq: params.afterSeq,
        limit: params.limit,
      })}`,
      { signal: params.signal },
    ),

  /** 上传附件（全格式：文本/文档/图片；仅回环）。落盘后返回可随消息发送的引用。 */
  uploadAttachment: (
    sessionId: string,
    input: { name: string; mime: string; dataBase64: string },
  ) =>
    request<AttachmentUploadResult>(
      `/sessions/${encodeURIComponent(sessionId)}/attachments`,
      {
        method: 'POST',
        body: JSON.stringify({
          name: input.name,
          mime: input.mime,
          data_base64: input.dataBase64,
        }),
      },
    ),

  // —— 通知历史 / 后台作业 / 运行信息（FE-04） ——

  runtimeInfo: (signal?: AbortSignal) =>
    request<RuntimeInfo>('/runtime/info', { signal }),

  notifications: (signal?: AbortSignal) =>
    request<InboxNotification[]>('/notifications', { signal, cache: 'no-store' }),

  markNotificationRead: (id: string, read: boolean) =>
    request<{ ok: boolean }>(`/notifications/${encodeURIComponent(id)}/feedback`, {
      method: 'POST',
      signal: AbortSignal.timeout(20000),
      body: JSON.stringify({ action: read ? 'mark_read' : 'mark_unread' }),
    }),

  noticesHistory: (params: { since?: number; limit?: number } = {}, signal?: AbortSignal) =>
    request<NoticeHistoryView>(
      `/notices/history${qs({ since: params.since, limit: params.limit })}`,
      { signal, cache: 'no-store' },
    ),

  ackNotices: (lastId?: number) =>
    request<NoticeAckResult>('/notices/ack', {
      method: 'POST',
      signal: AbortSignal.timeout(20000),
      body: JSON.stringify({ last_id: lastId ?? null }),
    }),

  jobs: (signal?: AbortSignal) => request<JobsView>('/jobs', { signal }),

  cancelJob: (jobId: string) =>
    request<{ cancelled: boolean; job_id: string }>(
      `/jobs/${encodeURIComponent(jobId)}/cancel`,
      { method: 'POST' },
    ),

  reminders: (includeDone = false, signal?: AbortSignal) =>
    request<ReminderList>(`/reminders${qs({ include_done: includeDone ? true : undefined })}`, {
      signal,
    }),

  createReminder: (input: {
    text: string
    due_at: string
    kind?: 'once' | 'recurring'
    interval_seconds?: number
  }) =>
    request<{ reminder: ReminderView }>('/reminders', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  deleteReminder: (id: string) =>
    request<{ cancelled: boolean; reminder_id: string }>(
      `/reminders/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    ),

  // —— 记忆与经历（复用 MemoryStore；写入仅回环） ——

  memories: (
    params: {
      kind?: string
      scope?: string
      q?: string
      includeInactive?: boolean
      limit?: number
      cursor?: string
    } = {},
    signal?: AbortSignal,
  ) =>
    request<MemoryListPage>(
      `/memories${qs({
        kind: params.kind,
        scope: params.scope,
        q: params.q,
        include_inactive: params.includeInactive ? true : undefined,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  createMemory: (input: MemoryCreateInput) =>
    request<{ memory: MemoryRecordView }>('/memories', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  memory: (id: string, signal?: AbortSignal) =>
    request<{ memory: MemoryRecordView }>(`/memories/${encodeURIComponent(id)}`, { signal }),

  patchMemory: (id: string, patch: MemoryPatchInput) =>
    request<{ memory: MemoryRecordView }>(`/memories/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),

  deleteMemory: (id: string) =>
    request<MemoryDeleteResult>(`/memories/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  experiences: (
    params: { status?: string; expType?: string; scope?: string; limit?: number; cursor?: string } = {},
    signal?: AbortSignal,
  ) =>
    request<ExperienceListPage>(
      `/experiences${qs({
        status: params.status,
        exp_type: params.expType,
        scope: params.scope,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  createExperience: (input: ExperienceCreateInput) =>
    request<{ experience: ExperienceRecordView; status: string }>('/experiences', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  experience: (id: string, trace = true, signal?: AbortSignal) =>
    request<{ experience: ExperienceDetailView }>(
      `/experiences/${encodeURIComponent(id)}${qs({ trace })}`,
      { signal },
    ),

  confirmExperience: (id: string) =>
    request<{ experience: ExperienceRecordView; status: string }>(
      `/experiences/${encodeURIComponent(id)}/confirm`,
      { method: 'POST' },
    ),

  rejectExperience: (id: string) =>
    request<{ experience: ExperienceRecordView; status: string }>(
      `/experiences/${encodeURIComponent(id)}/reject`,
      { method: 'POST' },
    ),

  deleteExperience: (id: string) =>
    request<MemoryDeleteResult>(`/experiences/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  // —— 会话任务记忆 / 上下文运行信息（只读投影） ——

  sessionTaskMemory: (sessionId: string, signal?: AbortSignal) =>
    request<TaskMemoryView>(`/sessions/${encodeURIComponent(sessionId)}/task-memory`, {
      signal,
    }),

  sessionContext: (sessionId: string, signal?: AbortSignal) =>
    request<SessionContextView>(`/sessions/${encodeURIComponent(sessionId)}/context`, { signal }),

  // —— 模型请求追踪（管理面：本机回环 + 管理凭据）——

  llmTraceStatus: (signal?: AbortSignal) =>
    request<LlmTraceStatus>('/llm-trace/status', { signal }),

  llmTraceRequests: (
    filters: {
      session_id?: string
      role?: string
      turn_id?: number
      step_id?: number
      task_id?: string
      retry_group?: string
      limit?: number
      offset?: number
    } = {},
    signal?: AbortSignal,
  ) => request<{ total: number; items: LlmTraceSummary[] }>(`/llm-trace/requests${qs(filters)}`, { signal }),

  llmTraceDetail: (requestId: string, signal?: AbortSignal) =>
    request<LlmTraceDetail>(`/llm-trace/requests/${encodeURIComponent(requestId)}`, { signal }),

  llmTraceContextEvents: (requestId: string, signal?: AbortSignal) =>
    request<LlmContextEvents>(
      `/llm-trace/requests/${encodeURIComponent(requestId)}/context-events`,
      { signal },
    ),

  llmTraceCompare: (before: string, after: string, signal?: AbortSignal) =>
    request<LlmTraceDiff>(`/llm-trace/compare${qs({ before, after })}`, { signal }),

  // —— UA-2 候选后端：心跳 / 调度 / 事件规则 / 主动服务（缺失时 503 FEATURE_UNAVAILABLE） ——

  heartbeatStatus: (signal?: AbortSignal) =>
    request<HeartbeatStatusView>('/heartbeat/status', { signal }),

  heartbeatTasks: (status?: string, signal?: AbortSignal) =>
    request<HeartbeatTaskDetail[]>(
      `/heartbeat/tasks${qs({ status })}`,
      { signal },
    ),

  heartbeatAction: (id: string, action: 'pause' | 'resume' | 'cancel' | 'run-now', reason?: string) =>
    request<Record<string, unknown>>(
      `/heartbeat/tasks/${encodeURIComponent(id)}/${action}`,
      { method: 'POST', body: JSON.stringify({ reason: reason ?? null }) },
    ),

  heartbeatAutonomy: (id: string, enabled: boolean, reason?: string) =>
    request<Record<string, unknown>>(
      `/heartbeat/tasks/${encodeURIComponent(id)}/autonomy`,
      { method: 'POST', body: JSON.stringify({ enabled, reason: reason ?? null }) },
    ),

  schedules: (
    params: {
      kind?: string
      status?: string
      includeCancelled?: boolean
      limit?: number
      cursor?: string
    } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: ScheduleView[]
      total: number
      limit: number
      next_cursor: string | null
      now: string
    }>(
      `/schedules${qs({
        kind: params.kind,
        status: params.status,
        include_cancelled: params.includeCancelled === false ? false : undefined,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  scheduleAction: (id: string, action: 'pause' | 'resume' | 'cancel') =>
    request<Record<string, unknown>>(`/schedules/${encodeURIComponent(id)}/${action}`, {
      method: 'POST',
    }),

  triggers: (
    params: {
      scheduleId?: string
      kind?: string
      status?: string
      origin?: string
      ruleId?: string
      limit?: number
      cursor?: string
    } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: TriggerView[]
      total: number
      limit: number
      next_cursor: string | null
      now?: string
    }>(
      `/triggers${qs({
        schedule_id: params.scheduleId,
        kind: params.kind,
        status: params.status,
        origin: params.origin,
        rule_id: params.ruleId,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  scheduleTriggers: (
    id: string,
    params: { limit?: number; cursor?: string } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: TriggerView[]
      total: number
      limit: number
      next_cursor: string | null
      now?: string
    }>(`/schedules/${encodeURIComponent(id)}/triggers${qs(params)}`, { signal }),

  eventRules: (
    params: { status?: string; limit?: number; cursor?: string } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: EventRuleView[]
      total: number
      limit: number
      next_cursor: string | null
    }>(`/events/rules${qs(params)}`, { signal }),

  eventRule: (ruleId: string) =>
    request<{ rule: EventRuleView }>(`/events/rules/${encodeURIComponent(ruleId)}`),

  eventRuleAction: (ruleId: string, action: 'pause' | 'resume' | 'cancel') =>
    request<Record<string, unknown>>(
      `/events/rules/${encodeURIComponent(ruleId)}/${action}`,
      { method: 'POST' },
    ),

  eventTriggers: (
    params: { ruleId?: string; status?: string; limit?: number; cursor?: string } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: TriggerView[]
      total: number
      limit: number
      next_cursor: string | null
    }>(
      `/events/triggers${qs({
        rule_id: params.ruleId,
        status: params.status,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  proactiveStatus: (signal?: AbortSignal) =>
    request<ProactiveStatusView>('/proactive/status', { signal }),

  proactiveDecisions: (
    params: {
      decisionOf?: string
      status?: string
      triggerId?: string
      limit?: number
      cursor?: string
    } = {},
    signal?: AbortSignal,
  ) =>
    request<{
      items: ProactiveDecisionView[]
      total: number
      limit: number
      next_cursor: string | null
      enabled: boolean
    }>(
      `/proactive/decisions${qs({
        decision_of: params.decisionOf,
        status: params.status,
        trigger_id: params.triggerId,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal },
    ),

  approvals: (id: string) =>
    request<ApprovalRequest[]>(`/sessions/${encodeURIComponent(id)}/approvals`, { cache: 'no-store', signal: AbortSignal.timeout(15000) }),

  /** 仅取白名单产品投影；精确回查也用相同列表契约，但必须验证恰好返回原记录。 */
  approvalRecords: (id?: string) => request<ApprovalRequest[]>(
    `/authz/approvals?product=true${id === undefined ? '' : `&record_id=${encodeURIComponent(id)}`}`,
    { cache: 'no-store', signal: AbortSignal.timeout(15000) },
  ),
  decideRecord: (id: string, version: number, approved: boolean) =>
    request<{ resolved: boolean; approval_id: string }>(
      `/authz/approvals/${encodeURIComponent(id)}/decide`,
      { method: 'POST', body: JSON.stringify({ approved, scope: 'once', version }), signal: AbortSignal.timeout(20000) },
    ),

  decide: (id: string, callId: string, approved: boolean, note?: string) =>
    request<{ resolved: boolean; approval_id?: string }>(
      `/sessions/${encodeURIComponent(id)}/approvals/${encodeURIComponent(callId)}`,
      { method: 'POST', body: JSON.stringify({ approved, note: note ?? null }), signal: AbortSignal.timeout(20000) },
    ),

  /** P1-B `ask_user`：该会话当前待答的结构化问题（前端轮询；与审批分表）。 */
  questions: (id: string) =>
    request<PendingQuestion[]>(`/sessions/${encodeURIComponent(id)}/questions`),

  /** 提交某条待答问题的回答（按问题顺序每题一个答案；唤醒等待中的工具）。 */
  answerQuestion: (id: string, questionId: string, answers: string[]) =>
    request<{ resolved: boolean; question_id: string }>(
      `/sessions/${encodeURIComponent(id)}/questions/${encodeURIComponent(questionId)}/answer`,
      { method: 'POST', body: JSON.stringify({ answers }) },
    ),

  /** sessionId 可选：传了才返回该会话真实的 declared/invoked 证据。 */
  tools: (sessionId?: string) =>
    request<ToolInfo[]>(sessionId ? `/tools?session_id=${encodeURIComponent(sessionId)}` : '/tools'),

  worlds: () => request<WorldInfo[]>('/worlds'),

  settings: () => request<SettingsView>('/settings'),

  patchSettings: (patch: SettingsPatch) =>
    request<SettingsView>('/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),

  groupResources: (signal?: AbortSignal) => request<{
    host: {cpu_percent: number | null; memory_bytes: number | null}
    codex_shared?: {cpu_percent: number | null; memory_bytes: number | null} | null
    members: Array<{
      session_id: string
      agent_id: string
      active: boolean
      cpu_percent: number | null
      memory_bytes: number | null
      tokens: number | null
      worktree?: string | null
    }>
  }>('/group-resources', { signal }),
  usage: () => request<UsageView>('/usage'),

  // —— 多模型档案（models.json）：列表 / 增删改 / 测试连接 / 默认与辅助模型 ——

  models: () => request<ModelsView>('/models'),

  createModel: (input: ModelProfileInput) =>
    request<ModelsView>('/models', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  patchModel: (id: string, patch: ModelProfilePatch) =>
    request<ModelsView>(`/models/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),

  deleteModel: (id: string) =>
    request<ModelsView>(`/models/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  /** 切换默认模型 / 辅助任务模型；`aux_id: null` = 辅助任务跟随默认。 */
  setModelPreferences: (prefs: { default_id?: string; aux_id?: string | null }) =>
    request<ModelsView>('/models/preferences', {
      method: 'PUT',
      body: JSON.stringify(prefs),
    }),

  /** 对已保存的档案发一次最小补全请求测试连接。 */
  testModel: (id: string) =>
    request<ModelTestResult>(`/models/${encodeURIComponent(id)}/test`, { method: 'POST' }),

  /** 切换会话使用的模型（下一轮生效）；`modelId=null` 回到跟随默认模型。 */
  setSessionModel: (sessionId: string, modelId: string | null) =>
    request<SessionMeta>(`/sessions/${encodeURIComponent(sessionId)}/model`, {
      method: 'PATCH',
      body: JSON.stringify({ model_id: modelId }),
    }),

  /** 切换会话绑定的智能体：agentId=null 回到内置阿墨（下一轮生效）。 */
  setSessionAgent: (sessionId: string, agentId: string | null) =>
    request<SessionMeta>(`/sessions/${encodeURIComponent(sessionId)}/agent`, {
      method: 'PATCH',
      body: JSON.stringify({ agent_id: agentId }),
    }),

  setWorld: (name: string, enabled: boolean) =>
    request<WorldInfo>(`/worlds/${encodeURIComponent(name)}`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),

  skills: () => request<SkillInfo[]>('/skills'),

  /** 加载失败被跳过的技能文件列表（非致命，但用户需要知道哪个技能没生效）。 */
  skillErrors: () => request<SkillError[]>('/skills/errors'),

  /** 统一扩展能力视图：Skill 与 MCP 的启停/状态（旧后端无此端点时调用方需如实降级）。 */
  extensions: () => request<ExtensionsStatus>('/extensions'),
  plugins: () => request<LocalPlugin[]>('/plugins'),
  previewPlugin: (path: string) => request<LocalPluginPreview>('/plugins/preview', {
    method: 'POST', body: JSON.stringify({ path }),
  }),
  installPlugin: (path: string, trusted: boolean) => request<LocalPlugin>('/plugins/install', {
    method: 'POST', body: JSON.stringify({ path, trusted }),
  }),
  uninstallPlugin: (id: string) => request<{ ok: boolean; data_preserved: boolean; warning?: string | null }>(`/plugins/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  callPlugin: (id: string, tool: string, args: Record<string, unknown>) => request<{ text: string; is_error: boolean }>(`/plugins/${encodeURIComponent(id)}/call`, {
    method: 'POST', body: JSON.stringify({ tool, arguments: args }),
  }),

  workspaces: () => request<WorkspacesView>('/workspaces'),

  /** 各会话当前绑定的 Git Worktree。 */
  worktrees: () => request<{ items: WorktreeInfo[] }>('/worktrees'),

  pickWorkspaceFolder: (initial?: string | null) =>
    request<{ path: string | null }>('/workspaces/pick', {
      method: 'POST',
      body: JSON.stringify({ initial: initial ?? null }),
    }),

  addWorkspace: (path: string) =>
    request<WorkspaceOption>('/workspaces', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),

  /** 从候选列表隐藏目录（不删磁盘文件、不改配置）；返回更新后的完整工作区视图。 */
  hideWorkspace: (path: string) =>
    request<WorkspacesView>('/workspaces', {
      method: 'DELETE',
      body: JSON.stringify({ path }),
    }),

  /** 永久删除工作区目录及全部内容；仅在用户确认完整路径后调用。 */
  deleteWorkspace: (path: string) =>
    request<WorkspacesView>('/workspaces/delete', {
      method: 'POST',
      body: JSON.stringify({ path, confirm_path: path }),
    }),

  /** 恢复已隐藏的候选；path 省略时恢复全部。 */
  restoreWorkspace: (path?: string) =>
    request<WorkspacesView>('/workspaces/restore', {
      method: 'POST',
      body: JSON.stringify({ path: path ?? null }),
    }),

  createWorkspace: (name: string, parent: string | null = null) =>
    request<WorkspaceOption>('/workspaces/create', {
      method: 'POST',
      body: JSON.stringify({ name, parent }),
    }),

  updateStatus: () => request<UpdateStatusView>('/update/status'),

  updateCheck: () => request<UpdateStatusView>('/update/check', { method: 'POST' }),

  updateApply: () =>
    request<{ ok: boolean; version?: string; message: string }>('/update/apply', {
      method: 'POST',
    }),

  switchWorkspace: (path: string) =>
    request<{ path: string; name: string }>('/workspace/switch', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),

  tree: (path = '.', root?: string | null) =>
    request<TreeResponse>(
      `/workspace/tree?path=${encodeURIComponent(path)}${root ? `&root=${encodeURIComponent(root)}` : ''}`,
    ),

  file: (path: string, root?: string | null) =>
    request<FilePreview>(
      `/workspace/file?path=${encodeURIComponent(path)}${root ? `&root=${encodeURIComponent(root)}` : ''}`,
    ),

  /** 工具附图（read_image / read_video 抽帧）只读预览：只回工作区与抽帧目录内的图片。 */
  mediaFile: (path: string, sessionId?: string | null) =>
    request<FilePreview>(`/media/file?path=${encodeURIComponent(path)}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ''}`),

  /** 受限环境变量：列表/创建只含名称、描述与是否已填值，永不返回值。 */
  envList: () => request<{ count: number; variables: EnvVarView[] }>('/env'),

  envCreate: (name: string, description: string) =>
    request<{ variable: EnvVarView }>('/env', {
      method: 'POST',
      body: JSON.stringify({ name, description }),
    }),

  envSetValue: (name: string, value: string) =>
    request<{ variable: EnvVarView; value_written: boolean }>(
      `/env/${encodeURIComponent(name)}`,
      { method: 'PUT', body: JSON.stringify({ value }) },
    ),

  /** 智能体发现：本机探测到的编码 CLI 列表（只读探测，不读取凭据）。 */
  agentHub: () => request<AgentHubView>('/agenthub/agents'),

  // —— 多智能体群聊（Agent Hub M2/M3） ——

  /** 按路由把一句话派发给选中的参与者；整批跑完才返回（默认只读）。 */
  groupDispatch: (
    sessionId: string,
    input: {
      prompt: string
      targets?: string[]
      mode?: 'readonly' | 'write'
      routing?: GroupRouting
    },
  ) =>
    request<GroupDispatchResult>(
      `/sessions/${encodeURIComponent(sessionId)}/group/dispatch`,
      {
        method: 'POST',
        body: JSON.stringify({
          prompt: input.prompt,
          ...(input.targets && input.targets.length > 0 ? { targets: input.targets } : {}),
          ...(input.mode ? { mode: input.mode } : {}),
          ...(input.routing ? { routing: input.routing } : {}),
        }),
      },
    ),

  /** 全体暂停 / 恢复：暂停时中断在途参与者，之后不再发起新调用。 */
  groupPauseAll: (sessionId: string, paused: boolean) =>
    request<{ paused: boolean; interrupted: string[]; group: GroupState }>(
      `/sessions/${encodeURIComponent(sessionId)}/group/pause-all`,
      { method: 'POST', body: JSON.stringify({ paused }) },
    ),

  /** 中断某位参与者当前在途调用（不影响其他参与者）。 */
  groupInterrupt: (sessionId: string, participantId: string) =>
    request<{ interrupted: boolean; participant: string }>(
      `/sessions/${encodeURIComponent(sessionId)}/participants/${encodeURIComponent(participantId)}/interrupt`,
      { method: 'POST' },
    ),

  /** 领取写任务：分配独立 Git worktree 与写令牌。 */
  groupClaimTask: (
    sessionId: string,
    taskId: string,
    input: { participant: string; title?: string },
  ) =>
    request<GroupTaskMutationResult>(
      `/sessions/${encodeURIComponent(sessionId)}/group/tasks/${encodeURIComponent(taskId)}/claim`,
      {
        method: 'POST',
        body: JSON.stringify({
          participant: input.participant,
          title: input.title ?? '',
        }),
      },
    ),

  /** 提交写任务：冻结 worktree 改动，生成待审 diff。 */
  groupSubmitTask: (sessionId: string, taskId: string, input: { summary?: string } = {}) =>
    request<GroupTaskMutationResult>(
      `/sessions/${encodeURIComponent(sessionId)}/group/tasks/${encodeURIComponent(taskId)}/submit`,
      { method: 'POST', body: JSON.stringify({ summary: input.summary ?? '' }) },
    ),

  /** 合并写任务：逐文件经变更台账落入群聊工作区（可用既有撤销接口回滚）。 */
  groupMergeTask: (sessionId: string, taskId: string, input: { note?: string } = {}) =>
    request<GroupTaskMutationResult>(
      `/sessions/${encodeURIComponent(sessionId)}/group/tasks/${encodeURIComponent(taskId)}/merge`,
      { method: 'POST', body: JSON.stringify({ note: input.note ?? null }) },
    ),

  /** 拒绝写任务：不落盘，回收该参与者的写令牌。 */
  groupRejectTask: (sessionId: string, taskId: string, input: { note?: string } = {}) =>
    request<GroupTaskMutationResult>(
      `/sessions/${encodeURIComponent(sessionId)}/group/tasks/${encodeURIComponent(taskId)}/reject`,
      { method: 'POST', body: JSON.stringify({ note: input.note ?? null }) },
    ),

  scanAgentHub: () => request<AgentHubView>('/agenthub/scan', { method: 'POST' }),

  setAgentEnabled: (agentId: string, enabled: boolean) =>
    request<AgentHubView>(`/agenthub/agents/${encodeURIComponent(agentId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ enabled }),
    }),

  setAgentCommand: (agentId: string, command: string | null) =>
    request<AgentHubView>(`/agenthub/agents/${encodeURIComponent(agentId)}/command`, {
      method: 'PUT',
      body: JSON.stringify({ command }),
    }),

  addCustomAgent: (input: CustomAgentInput) =>
    request<AgentHubView>('/agenthub/agents/custom', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  removeCustomAgent: (agentId: string) =>
    request<AgentHubView>(`/agenthub/agents/${encodeURIComponent(agentId)}`, {
      method: 'DELETE',
    }),

  envDelete: (name: string) =>
    request<{ deleted: boolean; name: string }>(`/env/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
}
