import type { AttachmentRef, PermissionMode, StreamFrame } from '../contracts/types'
import { ApiError, OFFLINE_HINT, toApiError } from './client'

/**
 * 逐帧解析 `text/event-stream` 响应。
 *
 * 用 fetch 而不是 EventSource：EventSource 只支持 GET，而发送消息必须是 POST
 * （要带消息体），`/notices` 也需要 AbortSignal 取消。代价是自己解析 `data:` 帧。
 * keepalive 帧是 `: keepalive`（注释行），没有 `data:` 前缀，自然被跳过。
 */
export async function readSSE(
  response: Response,
  onFrame: (frame: StreamFrame) => void,
): Promise<void> {
  if (!response.body) throw new ApiError(500, '响应没有 body')
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    // SSE 以空行分帧；兼容 \r\n\r\n 与 \n\n。
    let boundary = findBoundary(buffer)
    while (boundary !== null) {
      const rawFrame = buffer.slice(0, boundary.index)
      buffer = buffer.slice(boundary.index + boundary.length)
      let frameId: string | undefined
      for (const line of rawFrame.split(/\r?\n/)) {
        // 事件 id（SSE 断线续传用）：`id: 42`。没有 id 的帧（/stream、/notices）保持 undefined。
        if (line.startsWith('id:')) {
          const raw = line.slice(3).trim()
          if (raw) frameId = raw
          continue
        }
        if (!line.startsWith('data:')) continue
        const payload = line.slice(5).trim()
        if (!payload) continue
        try {
          const parsed = JSON.parse(payload) as StreamFrame
          onFrame(frameId !== undefined ? { ...parsed, id: frameId } : parsed)
        } catch {
          // 单帧坏掉不该中断整轮对话：丢掉它，后面的 token 还能继续渲染。
        }
      }
      boundary = findBoundary(buffer)
    }
  }
}

function findBoundary(buffer: string): { index: number; length: number } | null {
  const lf = buffer.indexOf('\n\n')
  const crlf = buffer.indexOf('\r\n\r\n')
  if (lf < 0 && crlf < 0) return null
  if (crlf >= 0 && (lf < 0 || crlf < lf)) return { index: crlf, length: 4 }
  return { index: lf, length: 2 }
}

/**
 * 打开一轮对话的 SSE 流（POST `/sessions/{id}/stream`）。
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
    afterSeq,
    attachments,
  }: {
    onFrame: (frame: StreamFrame) => void
    permission?: PermissionMode
    signal?: AbortSignal
    /** FE-04：只补发该 seq 之后的控制帧（重连补洞用）。 */
    afterSeq?: number
    /** 随消息发送的附件引用（已上传，字节留在后端磁盘上）。 */
    attachments?: AttachmentRef[]
  },
): Promise<void> {
  let response: Response
  const query = afterSeq !== undefined && afterSeq >= 0 ? `?after_seq=${afterSeq}` : ''
  try {
    response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/stream${query}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        permission: permission ?? null,
        attachments: attachments ?? [],
      }),
      signal,
    })
  } catch (exc) {
    // 用户自己按了停止 → AbortError，这条不算故障，原样往上抛。
    if ((exc as { name?: string } | null)?.name === 'AbortError') throw exc
    throw new ApiError(0, OFFLINE_HINT)
  }
  if (!response.ok) throw await toApiError(response)
  await readSSE(response, onFrame)
}

/**
 * 会话事件 SSE（`GET /sessions/{id}/events/stream`）：只含白名单内的产品事件，
 * 每帧带 `id: <seq>`。断线后用 `afterSeq` 或 `Last-Event-ID` 从上次 seq 续传。
 */
export async function streamSessionEvents(
  sessionId: string,
  {
    afterSeq = -1,
    follow = true,
    onFrame,
    onOpen,
    signal,
  }: {
    afterSeq?: number
    follow?: boolean
    onFrame: (frame: StreamFrame) => void
    onOpen?: () => void
    signal?: AbortSignal
  },
): Promise<void> {
  let response: Response
  const query = `?after_seq=${afterSeq}${follow ? '' : '&follow=false'}`
  try {
    response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/events/stream${query}`, {
      headers: {
        Accept: 'text/event-stream',
        ...(afterSeq >= 0 ? { 'Last-Event-ID': String(afterSeq) } : {}),
      },
      signal,
    })
  } catch (exc) {
    if ((exc as { name?: string } | null)?.name === 'AbortError') throw exc
    throw new ApiError(0, OFFLINE_HINT)
  }
  if (!response.ok) throw await toApiError(response)
  onOpen?.()
  await readSSE(response, onFrame)
}

/**
 * 常驻通知长连接（GET `/notices`）：会话外的提醒 / 命令结果 / 错误。
 * 只负责一次连接的生命周期（断开即 reject/return），重连与退避由调用方决定。
 */
export async function streamNotices({
  onFrame,
  onOpen,
  signal,
}: {
  onFrame: (frame: StreamFrame) => void
  onOpen?: () => void
  signal?: AbortSignal
}): Promise<void> {
  let response: Response
  try {
    response = await fetch('/notices', {
      headers: { Accept: 'text/event-stream' },
      signal,
    })
  } catch (exc) {
    if ((exc as { name?: string } | null)?.name === 'AbortError') throw exc
    throw new ApiError(0, OFFLINE_HINT)
  }
  if (!response.ok) throw await toApiError(response)
  onOpen?.()
  await readSSE(response, onFrame)
}

/** 非流式一次性对话（脚本/降级路径用不到前端界面；保留给自测与工具脚本）。 */
export async function sendMessage(
  sessionId: string,
  text: string,
  permission?: PermissionMode,
): Promise<unknown> {
  const response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, permission: permission ?? null }),
  })
  if (!response.ok) throw await toApiError(response)
  return response.json()
}
