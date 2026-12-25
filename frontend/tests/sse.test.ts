import { describe, expect, it, vi } from 'vitest'

import { ApiError, OFFLINE_HINT } from '../src/core/api/client'
import { readSSE, sendMessage, streamNotices, streamTurn } from '../src/core/api/stream'
import type { StreamFrame } from '../src/core/contracts/types'

/** 用同步产出的分片伪造一个 SSE 响应，不依赖真实网络。 */
function sseResponse(chunks: string[], init: { ok?: boolean } = {}): Response {
  const encoder = new TextEncoder()
  let index = 0
  const reader = {
    read: async () => {
      if (index >= chunks.length) return { done: true, value: undefined }
      const value = encoder.encode(chunks[index])
      index += 1
      return { done: false, value }
    },
  }
  return {
    ok: init.ok ?? true,
    status: 200,
    statusText: 'OK',
    body: { getReader: () => reader },
  } as unknown as Response
}

function errorResponse(status: number, statusText: string, body: string): Response {
  return {
    ok: false,
    status,
    statusText,
    text: async () => body,
    json: async () => JSON.parse(body),
  } as unknown as Response
}

function jsonResponse(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: 'OK',
    json: async () => data,
    text: async () => JSON.stringify(data),
  } as unknown as Response
}

const CHUNK_FRAME: StreamFrame = {
  type: 'agent/chunk',
  data: {
    turn: 1,
    step: 1,
    chunk: { type: 'text-delta', text: '你好' },
  },
} as unknown as StreamFrame

const TURN_END_FRAME: StreamFrame = {
  type: 'agent/turn-end',
  data: { turn: 1, reason: 'completed', steps: 1 },
} as unknown as StreamFrame

describe('readSSE', () => {
  it('跨分片拼帧，按空行切分并逐帧回调', async () => {
    const frames: StreamFrame[] = []
    const raw =
      `data: ${JSON.stringify(CHUNK_FRAME)}\n\n` + `data: ${JSON.stringify(TURN_END_FRAME)}\n\n`
    // 故意在 JSON 中间断开，验证缓冲拼接。
    const chunks = [raw.slice(0, 15), raw.slice(15, 40), raw.slice(40)]
    await readSSE(sseResponse(chunks), (frame) => frames.push(frame))
    expect(frames.map((frame) => frame.type)).toEqual(['agent/chunk', 'agent/turn-end'])
  })

  it('兼容 \\r\\n\\r\\n 分帧', async () => {
    const frames: StreamFrame[] = []
    const raw = `data: ${JSON.stringify(CHUNK_FRAME)}\r\n\r\n`
    await readSSE(sseResponse([raw]), (frame) => frames.push(frame))
    expect(frames).toHaveLength(1)
    expect(frames[0].type).toBe('agent/chunk')
  })

  it('跳过 keepalive 注释行与空 data 行', async () => {
    const frames: StreamFrame[] = []
    const raw = `: keepalive\n\ndata: \n\ndata: ${JSON.stringify(CHUNK_FRAME)}\n\n`
    await readSSE(sseResponse([raw]), (frame) => frames.push(frame))
    expect(frames).toHaveLength(1)
  })

  it('单帧坏 JSON 被丢弃，不中断后续帧', async () => {
    const frames: StreamFrame[] = []
    const raw =
      `data: {broken\n\n` +
      `data: ${JSON.stringify(TURN_END_FRAME)}\n\n`
    await readSSE(sseResponse([raw]), (frame) => frames.push(frame))
    expect(frames.map((frame) => frame.type)).toEqual(['agent/turn-end'])
  })

  it('响应没有 body 时抛 ApiError', async () => {
    await expect(
      readSSE({ ok: true, status: 200, body: null } as unknown as Response, () => undefined),
    ).rejects.toMatchObject({ status: 500 })
  })
})

describe('streamTurn', () => {
  it('POST /sessions/{id}/stream，带 text 与 permission，逐帧回调', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      sseResponse([
        `data: ${JSON.stringify(CHUNK_FRAME)}\n\n`,
        `data: ${JSON.stringify(TURN_END_FRAME)}\n\n`,
      ]),
    )
    vi.stubGlobal('fetch', fetchMock)
    const frames: StreamFrame[] = []
    await streamTurn('s_1', '帮我看看', {
      permission: 'ask',
      onFrame: (frame) => frames.push(frame),
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/sessions/s_1/stream')
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({
      text: '帮我看看',
      permission: 'ask',
      attachments: [],
    })
    expect(frames.map((frame) => frame.type)).toEqual(['agent/chunk', 'agent/turn-end'])
  })

  it('会话 id 被 URL 编码', async () => {
    const fetchMock = vi.fn().mockResolvedValue(sseResponse([]))
    vi.stubGlobal('fetch', fetchMock)
    await streamTurn('a/b', 'x', { onFrame: () => undefined })
    expect(fetchMock.mock.calls[0][0]).toBe('/sessions/a%2Fb/stream')
  })

  it('非 2xx 时按后端错误体抛 ApiError（带结构化 code）', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        errorResponse(
          409,
          'Conflict',
          JSON.stringify({ detail: { code: 'SESSION_BUSY', message: '会话已有轮次在运行' } }),
        ),
      ),
    )
    const error = await streamTurn('s_1', 'x', { onFrame: () => undefined }).catch((err) => err)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(409)
    expect((error as ApiError).code).toBe('SESSION_BUSY')
    expect((error as ApiError).message).toBe('会话已有轮次在运行')
  })

  it('连不上后端时抛离线提示', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    const error = await streamTurn('s_1', 'x', { onFrame: () => undefined }).catch((err) => err)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(0)
    expect((error as ApiError).message).toBe(OFFLINE_HINT)
  })

  it('用户主动中止的 AbortError 原样抛出', async () => {
    const abort = new Error('aborted')
    abort.name = 'AbortError'
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(abort))
    await expect(streamTurn('s_1', 'x', { onFrame: () => undefined })).rejects.toBe(abort)
  })
})

describe('streamNotices', () => {
  it('GET /notices，连接建立后触发 onOpen 并分发通知帧', async () => {
    const frame: StreamFrame = {
      type: 'agent/notice',
      data: { text: '后台任务已完成' },
    } as unknown as StreamFrame
    const fetchMock = vi.fn().mockResolvedValue(
      sseResponse([`data: ${JSON.stringify(frame)}\n\n`]),
    )
    vi.stubGlobal('fetch', fetchMock)
    const onOpen = vi.fn()
    const frames: StreamFrame[] = []
    await streamNotices({ onOpen, onFrame: (item) => frames.push(item) })
    expect(fetchMock.mock.calls[0][0]).toBe('/notices')
    expect(onOpen).toHaveBeenCalledTimes(1)
    expect(frames).toHaveLength(1)
    expect(frames[0].type).toBe('agent/notice')
  })

  it('非 2xx 时 reject，不触发 onOpen', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(errorResponse(503, 'Service Unavailable', '后端还没起来')),
    )
    const onOpen = vi.fn()
    await expect(
      streamNotices({ onOpen, onFrame: () => undefined }),
    ).rejects.toMatchObject({ status: 503, message: '后端还没起来' })
    expect(onOpen).not.toHaveBeenCalled()
  })
})

describe('sendMessage', () => {
  it('POST /sessions/{id}/messages', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    await sendMessage('s_1', '你好', 'readonly')
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/sessions/s_1/messages')
    expect(JSON.parse(String(init.body))).toEqual({ text: '你好', permission: 'readonly' })
  })
})
