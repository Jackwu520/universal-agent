import type {
  ApprovalRequest,
  ConfirmCompletionResult,
  FilePreview,
  GoalAmendInput,
  GoalCreateInput,
  GoalMutationResult,
  InboxReceipt,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  SettingsPatch,
  SettingsView,
  SkillError,
  SkillInfo,
  ToolInfo,
  TreeResponse,
  UsageView,
  WorldInfo,
  WorkspacesView,
} from '../contracts/types'

/**
 * 后端返回的错误体形如 `{"detail": "..."}` 或
 * `{"detail": {"code": "GOAL_REVISION_MISMATCH", "message": "...", ...}}`。
 * 统一包一层带上状态码，结构化 detail 另存在 `detail` 与 `code` 上，供审批/核验的
 * 409 冲突分支做精确判断（不能靠匹配 message 文案）。
 */
export class ApiError extends Error {
  readonly status: number
  readonly detail: unknown
  readonly code: string | null

  constructor(status: number, message: string, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail ?? null
    this.code =
      detail && typeof detail === 'object' && 'code' in detail
        ? String((detail as { code?: unknown }).code)
        : null
  }
}

/** 从任意错误里取出给人看的一句话（ApiError 已自带可读 message）。 */
export function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

/** 连不上后端时给用户的唯一一句话。`fetch` 自己的 "Failed to fetch" 什么也没说。 */
export const OFFLINE_HINT =
  '连不上后端：桌面端可能已退出，或重启后换了端口。刷新页面；还是不行就关掉这个窗口重新打开。'

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response
  try {
    response = await fetch(path, {
      ...init,
      headers: { 'Content-Type': 'application/json', ...(init.headers ?? {}) },
    })
  } catch {
    // `fetch` 只在**连都没连上**时抛 TypeError。桌面端每次启动端口不同，
    // 页面还停在上一轮的地址上就会这样——浏览器那句 "Failed to fetch"
    // 既没说连的哪儿，也没说该怎么办，对使用者等于零信息。
    throw new ApiError(0, OFFLINE_HINT)
  }
  if (!response.ok) throw await toApiError(response)
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

/** 把非 2xx 响应转成 ApiError；`/stream` 与 `/notices` 也复用它，保证错误文案一致。 */
export async function toApiError(response: Response): Promise<ApiError> {
  const body = await response.text()
  let detail: unknown = body
  let text = body
  try {
    const parsed = JSON.parse(body) as { detail?: unknown }
    if (typeof parsed.detail === 'string') {
      detail = parsed.detail
      text = parsed.detail
    } else if (parsed.detail && typeof parsed.detail === 'object') {
      detail = parsed.detail
      const message = (parsed.detail as { message?: unknown }).message
      if (typeof message === 'string') text = message
    }
  } catch {
    // 非 JSON 错误体（代理返回的 HTML）就用原文。
  }
  return new ApiError(response.status, text || response.statusText, detail)
}

export const api = {
  health: () => request<{ status: string }>('/healthz'),

  listSessions: () => request<SessionMeta[]>('/sessions'),

  createSession: (title?: string) =>
    request<SessionMeta>('/sessions', {
      method: 'POST',
      body: JSON.stringify({ title: title ?? null }),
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

  /** 入队但不唤醒：等下一次 turn 启动后在 step 边界消费。 */
  inject: (id: string, text: string) =>
    request<InboxReceipt>(`/sessions/${encodeURIComponent(id)}/inject`, {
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

  cancel: (id: string) =>
    request<{ cancelled: boolean }>(`/sessions/${encodeURIComponent(id)}/cancel`, { method: 'POST' }),

  approvals: (id: string) =>
    request<ApprovalRequest[]>(`/sessions/${encodeURIComponent(id)}/approvals`),

  decide: (id: string, callId: string, approved: boolean, note?: string) =>
    request<{ resolved: boolean }>(
      `/sessions/${encodeURIComponent(id)}/approvals/${encodeURIComponent(callId)}`,
      { method: 'POST', body: JSON.stringify({ approved, note: note ?? null }) },
    ),

  tools: () => request<ToolInfo[]>('/tools'),

  worlds: () => request<WorldInfo[]>('/worlds'),

  settings: () => request<SettingsView>('/settings'),

  patchSettings: (patch: SettingsPatch) =>
    request<SettingsView>('/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),

  usage: () => request<UsageView>('/usage'),

  setWorld: (name: string, enabled: boolean) =>
    request<WorldInfo>(`/worlds/${encodeURIComponent(name)}`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),

  skills: () => request<SkillInfo[]>('/skills'),

  /** 加载失败被跳过的技能文件列表（非致命，但用户需要知道哪个技能没生效）。 */
  skillErrors: () => request<SkillError[]>('/skills/errors'),

  workspaces: () => request<WorkspacesView>('/workspaces'),

  switchWorkspace: (path: string) =>
    request<{ path: string; name: string }>('/workspace/switch', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),

  tree: (path = '.') => request<TreeResponse>(`/workspace/tree?path=${encodeURIComponent(path)}`),

  file: (path: string) =>
    request<FilePreview>(`/workspace/file?path=${encodeURIComponent(path)}`),
}
