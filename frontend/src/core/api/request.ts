/** 非 2xx 的 HTML 回退页 / 200 的 SPA 回退页：说明该路由在当前后端不存在。 */
export const ENDPOINT_UNAVAILABLE = 'ENDPOINT_UNAVAILABLE'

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

export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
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
  if (!response.ok) throw await toApiError(response, path !== '/api/auth/session')
  if (response.status === 204) return undefined as T
  try {
    return (await response.json()) as T
  } catch {
    // 旧后端没有 SPA 的 catch-all 之外的 FE-04 路由时，未知 GET 路径会落到静态回退页
    // （200 + `index.html`）。这不是有效 API 应答：明确报「接口未提供/能力不可用」，
    // 而不是把 `Unexpected token '<'` 抛给操作台。
    throw new ApiError(
      response.status,
      '当前后端未提供该接口（能力不可用：旧后端不支持此路由，或该接口尚未上线）',
      { code: ENDPOINT_UNAVAILABLE },
    )
  }
}

export interface ParsedApiErrorBody {
  /** 错误体里的结构化 detail 或原始 body 文本，供 `ApiError.detail` 使用。 */
  detail: unknown
  /** 从错误体字段取出的可读文案；未匹配到字段时为 undefined（语音层据此按状态码兜底）。 */
  message: string | undefined
  /** 错误体里的 code：detail.code；语音层额外识别顶层 code。 */
  code: string | null
}

/**
 * 纯解析错误响应体：`{"detail": "..."}` 或 `{"detail": {"code": "...", "message": "..."}}`。
 * `allowEnvelopeFields` 只给语音层开启顶层 `code/message` 识别，避免改变其它接口
 * 对非标准错误体的文案。
 */
export function parseApiErrorBody(
  body: string,
  options: { allowEnvelopeFields?: boolean } = {},
): ParsedApiErrorBody {
  let detail: unknown = body
  let message: string | undefined
  let code: string | null = null
  try {
    const parsed = JSON.parse(body) as {
      detail?: unknown
      code?: unknown
      message?: unknown
    }
    if (typeof parsed.detail === 'string') {
      detail = parsed.detail
      message = parsed.detail
    } else if (parsed.detail && typeof parsed.detail === 'object') {
      detail = parsed.detail
      const fields = parsed.detail as { code?: unknown; message?: unknown }
      if (typeof fields.code === 'string') code = fields.code
      if (typeof fields.message === 'string') message = fields.message
    }
    if (options.allowEnvelopeFields) {
      if (!code && typeof parsed.code === 'string') code = parsed.code
      if (message === undefined && typeof parsed.message === 'string') message = parsed.message
    }
  } catch {
    // 非 JSON 错误体（代理返回的 HTML）就用原文。
    message = body
  }
  return { detail, message, code }
}

// 不携带凭据或业务数据。连接异常先查身份，不能把普通 403 当作退出。
export const AUTH_CHECK = 'ua:check-device-session'
// A write receipt may require a newer read than any in-flight background check.
export function requestAuthCheck(fresh = false) {
  window.dispatchEvent(new CustomEvent(AUTH_CHECK, { detail: fresh }))
}

/** 把非 2xx 响应转成 ApiError；`/stream` 与 `/notices` 也复用它，保证错误文案一致。 */
export async function toApiError(response: Response, notify = true): Promise<ApiError> {
  const body = await response.text()
  const parsed = parseApiErrorBody(body)
  if (notify && (response.status === 401 || parsed.code === 'ADMIN_TOKEN_INVALID')) requestAuthCheck()
  return new ApiError(response.status, (parsed.message ?? body) || response.statusText, parsed.detail)
}
