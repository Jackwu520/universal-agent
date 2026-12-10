import type {
  ApprovalRequest,
  FilePreview,
  PermissionMode,
  SessionDetail,
  SessionMeta,
  SettingsPatch,
  SettingsView,
  SkillInfo,
  StreamFrame,
  ToolInfo,
  TreeResponse,
  UsageView,
  WorldInfo,
  WorkspacesView,
} from './types'

/** 后端返回的错误体形如 `{"detail": "..."}`，统一包一层带上状态码。 */
export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/** 连不上后端时给用户的唯一一句话。`fetch` 自己的 "Failed to fetch" 什么也没说。 */
const OFFLINE_HINT =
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
  if (!response.ok) {
    const body = await response.text()
    let detail = body
    try {
      const parsed = JSON.parse(body) as { detail?: unknown }
      if (typeof parsed.detail === 'string') detail = parsed.detail
    } catch {
      // 非 JSON 错误体（代理返回的 HTML）就用原文。
    }
    throw new ApiError(response.status, detail || response.statusText)
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export const api = {
  health: () => request<{ status: string }>('/healthz'),

  listSessions: () => request<SessionMeta[]>('/sessions'),

  createSession: (title?: string) =>
    request<SessionMeta>('/sessions', {
      method: 'POST',
      body: JSON.stringify({ title: title ?? null }),
    }),

  getSession: (id: string) => request<SessionDetail>(`/sessions/${encodeURIComponent(id)}`),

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

/**
 * 打开一轮对话的 SSE 流。
 *
 * 用 fetch 而不是 EventSource：EventSource 只支持 GET，而发送消息必须是 POST
 * （要带消息体）。代价是自己解析 `data:` 帧——不值得为此把接口改成 GET+query。
 *
 * `permission` 跟着**这一轮**走，不改服务端配置：同一进程里两个会话可以
 * 一个只读分析、一个全自动重构，互不影响。
 */
export async function streamTurn(
  sessionId: string,
  text: string,
  {
    onFrame,
    permission,
    signal,
  }: {
    onFrame: (frame: StreamFrame) => void
    permission?: PermissionMode
    signal?: AbortSignal
  },
): Promise<void> {
  let response: Response
  try {
    response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, permission: permission ?? null }),
      signal,
    })
  } catch (exc) {
    // 用户自己按了停止 → AbortError，这条不算故障，原样往上抛。
    if ((exc as { name?: string } | null)?.name === 'AbortError') throw exc
    throw new ApiError(0, OFFLINE_HINT)
  }

  if (!response.ok) {
    const body = await response.text()
    let detail = body
    try {
      const parsed = JSON.parse(body) as { detail?: unknown }
      if (typeof parsed.detail === 'string') detail = parsed.detail
    } catch {
      // 保留原文
    }
    throw new ApiError(response.status, detail || response.statusText)
  }
  if (!response.body) throw new ApiError(500, '响应没有 body')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    // SSE 以空行分帧。keepalive 是 `: keepalive`，没有 `data:` 前缀，直接跳过。
    let boundary = buffer.indexOf('\n\n')
    while (boundary >= 0) {
      const rawFrame = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      for (const line of rawFrame.split('\n')) {
        if (!line.startsWith('data:')) continue
        const payload = line.slice(5).trim()
        if (!payload) continue
        try {
          onFrame(JSON.parse(payload) as StreamFrame)
        } catch {
          // 单帧坏掉不该中断整轮对话：丢掉它，后面的 token 还能继续渲染。
        }
      }
      boundary = buffer.indexOf('\n\n')
    }
  }
}
