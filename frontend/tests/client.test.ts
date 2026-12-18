import { describe, expect, it, vi } from 'vitest'

import { ApiError, OFFLINE_HINT, api, errorText, toApiError } from '../src/core/api/client'

function jsonResponse(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 204 ? 'No Content' : 'OK',
    json: async () => data,
    text: async () => JSON.stringify(data),
  } as unknown as Response
}

describe('ApiError / toApiError', () => {
  it('detail 为字符串时直接作为 message', async () => {
    const err = await toApiError({
      status: 404,
      statusText: 'Not Found',
      text: async () => JSON.stringify({ detail: '会话不存在' }),
    } as unknown as Response)
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(404)
    expect(err.message).toBe('会话不存在')
    expect(err.code).toBeNull()
  })

  it('detail 为对象时取 message 并把 code 暴露出来（人工确认 409 冲突靠它判断）', async () => {
    const err = await toApiError({
      status: 409,
      statusText: 'Conflict',
      text: async () =>
        JSON.stringify({
          detail: {
            code: 'GOAL_REVISION_MISMATCH',
            message: '目标修订号已变化',
            expected_revision: 2,
            actual_revision: 3,
          },
        }),
    } as unknown as Response)
    expect(err.status).toBe(409)
    expect(err.code).toBe('GOAL_REVISION_MISMATCH')
    expect(err.message).toBe('目标修订号已变化')
    expect(err.detail).toMatchObject({ expected_revision: 2, actual_revision: 3 })
  })

  it('非 JSON 错误体（代理返回的 HTML）保留原文', async () => {
    const err = await toApiError({
      status: 502,
      statusText: 'Bad Gateway',
      text: async () => '<html>Bad Gateway</html>',
    } as unknown as Response)
    expect(err.message).toBe('<html>Bad Gateway</html>')
    expect(err.code).toBeNull()
  })

  it('errorText 把任意异常压成一句可读文字', () => {
    expect(errorText(new Error('出错了'))).toBe('出错了')
    expect(errorText('纯字符串')).toBe('纯字符串')
  })
})

describe('api 请求封装', () => {
  it('GET 请求走同一套 JSON 封装', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([{ session_id: 's1' }]))
    vi.stubGlobal('fetch', fetchMock)
    const result = await api.listSessions()
    expect(fetchMock.mock.calls[0][0]).toBe('/sessions')
    expect(result).toEqual([{ session_id: 's1' }])
  })

  it('连不上后端时抛离线提示而不是原始 TypeError', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    await expect(api.listSessions()).rejects.toMatchObject({
      status: 0,
      message: OFFLINE_HINT,
    })
  })

  it('204 返回 undefined 而不是解析空 body 报错', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(null, 204)))
    await expect(api.cancel('s1')).resolves.toBeUndefined()
  })

  it('人工确认携带后端真实 goal_id 与 revision（CAS）', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ goal: null, confirmed: true, audit: {} }))
    vi.stubGlobal('fetch', fetchMock)
    await api.confirmCompletion('s1', 'g_1', 3, '人工核对通过')
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/sessions/s1/goal/confirm')
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({
      goal_id: 'g_1',
      revision: 3,
      note: '人工核对通过',
    })
  })

  it('审批决定与插话走真实端点', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ resolved: true }))
    vi.stubGlobal('fetch', fetchMock)
    await api.decide('s1', 'call/1', false, undefined)
    expect(fetchMock.mock.calls[0][0]).toBe('/sessions/s1/approvals/call%2F1')
    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({
      approved: false,
      note: null,
    })

    const fetchSteer = vi.fn().mockResolvedValue(jsonResponse({ id: 'i1', kind: 'steer', pending_next_step: 1 }))
    vi.stubGlobal('fetch', fetchSteer)
    const receipt = await api.steer('s1', '换个思路')
    expect(fetchSteer.mock.calls[0][0]).toBe('/sessions/s1/steer')
    expect(receipt.pending_next_step).toBe(1)
  })

  it('409 冲突通过 ApiError.code 暴露给调用方', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({ detail: { code: 'GOAL_ALREADY_VERIFIED', message: '目标已经核验通过' } }, 409),
      ),
    )
    const error = await api.confirmCompletion('s1', 'g1', 1).catch((err) => err)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(409)
    expect((error as ApiError).code).toBe('GOAL_ALREADY_VERIFIED')
  })
})
