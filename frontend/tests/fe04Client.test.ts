import { describe, expect, it, vi } from 'vitest'

import { ApiError, api, isEndpointUnavailable, isFeatureUnavailable } from '../src/core/api/client'
import { readSSE, streamSessionEvents, streamTurn } from '../src/core/api/stream'

function jsonResponse(data: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: 'OK',
    json: async () => data,
    text: async () => JSON.stringify(data),
  } as unknown as Response
}

function sseResponse(chunks: string[]): Response {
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
  return { ok: true, status: 200, statusText: 'OK', body: { getReader: () => reader } } as unknown as Response
}

async function capture(url: string, run: () => Promise<unknown>) {
  const fetchMock = vi.fn().mockResolvedValue(jsonResponse({}))
  vi.stubGlobal('fetch', fetchMock)
  await run()
  expect(fetchMock.mock.calls.length).toBe(1)
  const [calledUrl, init] = fetchMock.mock.calls[0] as [string, RequestInit]
  expect(calledUrl).toBe(url)
  return init
}

describe('FE-04 产品 API 客户端', () => {
  it('审批中心和精确查单使用产品投影、不缓存，决定只允许一次并带原版本', async () => {
    const list = await capture('/authz/approvals?product=true', () => api.approvalRecords())
    const one = await capture('/authz/approvals?product=true&record_id=apr_a%2B%3F', () => api.approvalRecords('apr_a+?'))
    expect(list.cache).toBe('no-store')
    expect(one.cache).toBe('no-store')
    const write = await capture('/authz/approvals/apr_a%2B%3F/decide', () => api.decideRecord('apr_a+?', 4, false))
    expect(write.method).toBe('POST')
    expect(JSON.parse(String(write.body))).toEqual({ approved: false, version: 4, scope: 'once' })
  })

  it('项目创建只写一次任务，目录是预期根，总轮数与服务端单轮策略分开', async () => {
    const policy = await capture('/settings/effective', () => api.taskPolicy())
    expect(policy.cache).toBe('no-store')
    const draft = {
      task_id: 'project-test', session_id: 'sid', workspace_root: 'D:\\project',
      name: '文档', objective: '生成报告', deliverables: ['report.md'],
      round_limit: 12, operation_mode: 'limited_edit' as const,
      conditions: [{ kind: 'file_exists' as const, path: 'report.md' }],
    }
    const init = await capture('/tasks', () => api.createTask(draft))
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual(draft)
  })

  it('追加轮数只发增量和已展示的任务修订', async () => {
    const init = await capture('/tasks/task%2B1/round-budget', () => api.extendTaskBudget('task+1', 4, 3))
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({ expected_revision: 4, additional_rounds: 3 })
  })

  it('暂停 / 恢复 / 清除 / 重新核验目标：带真实 goal_id 与 revision', async () => {
    let init = await capture('/sessions/s1/goal/pause', () => api.pauseGoal('s1', 'g1', 3, '先停一下'))
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({ goal_id: 'g1', revision: 3, note: '先停一下' })

    init = await capture('/sessions/s1/goal/resume', () => api.resumeGoal('s1', 'g1', 4))
    expect(JSON.parse(String(init.body))).toEqual({ goal_id: 'g1', revision: 4, note: null })

    init = await capture('/sessions/s1/goal/reverify', () => api.reverifyGoal('s1', 'g1', 5))
    expect(JSON.parse(String(init.body))).toEqual({ goal_id: 'g1', revision: 5 })
  })

  it('取消范围：无 scope 保持旧形状（无 body），带 scope 才发 JSON', async () => {
    let init = await capture('/sessions/s1/cancel', () => api.cancel('s1'))
    expect(init.method).toBe('POST')
    expect(init.body).toBeUndefined()

    init = await capture('/sessions/s1/cancel', () => api.cancel('s1', 'driver'))
    expect(JSON.parse(String(init.body))).toEqual({ scope: 'driver' })
  })

  it('任务聚合：查询参数用 snake_case 且跳过空值', async () => {
    await capture('/task-views?status=paused&limit=50', () =>
      api.tasks({ status: 'paused', goalId: undefined, limit: 50 }),
    )
    await capture('/task-views?goal_id=g1&cursor=abc', () =>
      api.tasks({ goalId: 'g1', cursor: 'abc' }),
    )
    await capture('/task-views/s1', () => api.task('s1'))
    const history = await capture('/tasks/a%20b%23%3F/history', () => api.taskHistory('a b#?'))
    expect(history.cache).toBe('no-store')
    await capture('/sessions/s1/subagents', () => api.subagents('s1'))
    await capture('/sessions/s1/events?after_seq=7&limit=100', () =>
      api.events('s1', { afterSeq: 7, limit: 100 }),
    )
  })

  it('通知历史 / 确认 / 运行信息 / 作业 / 提醒', async () => {
    const inbox = await capture('/notifications', () => api.notifications())
    expect(inbox.cache).toBe('no-store')
    for (const read of [true, false]) {
      const feedback = await capture('/notifications/a%2Fb/feedback', () => api.markNotificationRead('a/b', read))
      expect(feedback.method).toBe('POST')
      expect(JSON.parse(String(feedback.body))).toEqual({ action: read ? 'mark_read' : 'mark_unread' })
    }
    await capture('/notices/history?limit=50', () => api.noticesHistory({ limit: 50 }))
    const ack = await capture('/notices/ack', () => api.ackNotices(12))
    expect(JSON.parse(String(ack.body))).toEqual({ last_id: 12 })
    await capture('/runtime/info', () => api.runtimeInfo())
    await capture('/jobs', () => api.jobs())
    await capture('/jobs/job_1/cancel', () => api.cancelJob('job_1'))
    await capture('/reminders', () => api.reminders(false))
    await capture('/reminders?include_done=true', () => api.reminders(true))
    const created = await capture('/reminders', () =>
      api.createReminder({ text: '喝水', due_at: '2026-12-18T09:00:00.000Z', kind: 'once' }),
    )
    expect(JSON.parse(String(created.body))).toMatchObject({ text: '喝水', kind: 'once' })
  })

  it('记忆与经历：筛选、写入、确认/否决、详情带 trace', async () => {
    await capture('/memories?kind=rule&scope=workspace&q=git&limit=100', () =>
      api.memories({ kind: 'rule', scope: 'workspace', q: 'git', limit: 100 }),
    )
    const created = await capture('/memories', () =>
      api.createMemory({ text: '偏好中文', tags: ['偏好'], kind: 'preference' }),
    )
    expect(JSON.parse(String(created.body))).toEqual({
      text: '偏好中文',
      tags: ['偏好'],
      kind: 'preference',
    })
    await capture('/memories/m1', () => api.memory('m1'))
    const patched = await capture('/memories/m1', () => api.patchMemory('m1', { text: '改过' }))
    expect(patched.method).toBe('PATCH')
    await capture('/experiences?status=candidate&exp_type=pitfall&limit=100', () =>
      api.experiences({ status: 'candidate', expType: 'pitfall', limit: 100 }),
    )
    await capture('/experiences/e1?trace=true', () => api.experience('e1', true))
    await capture('/experiences/e1/confirm', () => api.confirmExperience('e1'))
    await capture('/experiences/e1/reject', () => api.rejectExperience('e1'))
  })

  it('UA-2 能力：心跳 / 调度 / 触发 / 事件规则 / 主动服务', async () => {
    await capture('/heartbeat/status', () => api.heartbeatStatus())
    await capture('/heartbeat/tasks?status=active', () => api.heartbeatTasks('active'))
    await capture('/heartbeat/tasks/hb_1/pause', () => api.heartbeatAction('hb_1', 'pause', '手动'))
    await capture('/heartbeat/tasks/hb_1/autonomy', () => api.heartbeatAutonomy('hb_1', true))
    await capture('/schedules?kind=task&limit=50', () =>
      api.schedules({ kind: 'task', includeCancelled: true, limit: 50 }),
    )
    await capture('/schedules/sc_1/pause', () => api.scheduleAction('sc_1', 'pause'))
    await capture('/triggers?rule_id=r1&limit=30', () => api.triggers({ ruleId: 'r1', limit: 30 }))
    await capture('/schedules/sc_1/triggers?limit=10', () => api.scheduleTriggers('sc_1', { limit: 10 }))
    await capture('/events/rules?status=active', () => api.eventRules({ status: 'active' }))
    await capture('/events/triggers?rule_id=r1&status=failed&limit=30', () =>
      api.eventTriggers({ ruleId: 'r1', status: 'failed', limit: 30 }),
    )
    await capture('/proactive/status', () => api.proactiveStatus())
    await capture('/proactive/decisions?decision_of=notify&status=active&limit=30', () =>
      api.proactiveDecisions({ decisionOf: 'notify', status: 'active', limit: 30 }),
    )
    await capture('/sessions/s1/task-memory', () => api.sessionTaskMemory('s1'))
    await capture('/sessions/s1/context', () => api.sessionContext('s1'))
  })

  it('旧后端 SPA 回退页（200 + HTML）识别为接口不可用，而不是把解析错误抛给界面', async () => {
    const html = '<!doctype html><html><body>SPA</body></html>'
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        statusText: 'OK',
        json: async () => {
          throw new SyntaxError(`Unexpected token '<'`)
        },
        text: async () => html,
      } as unknown as Response),
    )
    const err = await api.memories({ limit: 100 }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('ENDPOINT_UNAVAILABLE')
    expect(isEndpointUnavailable(err)).toBe(true)
    expect(isFeatureUnavailable(err)).toBe(false)
    expect((err as ApiError).message).toContain('未提供该接口')
    expect((err as ApiError).message).toContain('不可用')
  })
})

describe('FE-04 SSE（事件 id 与断线续传）', () => {
  it('readSSE 解析 id: 行并挂到帧上', async () => {
    const frames: Array<{ type: string; id?: string; data?: unknown }> = []
    const chunk = {
      type: 'task/changed',
      data: { session_id: 's1', task_status: 'paused' },
    }
    const raw = `id: 12\ndata: ${JSON.stringify(chunk)}\n\n`
    await readSSE(sseResponse([raw]), (frame) => frames.push(frame as never))
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('12')
    expect(frames[0].type).toBe('task/changed')
  })

  it('streamSessionEvents 带 after_seq 与 Last-Event-ID，逐帧回调并触发 onOpen', async () => {
    const frame = { type: 'task/approval-requested', data: { approval_id: 'c1' } }
    const fetchMock = vi.fn().mockResolvedValue(sseResponse([`id: 8\ndata: ${JSON.stringify(frame)}\n\n`]))
    vi.stubGlobal('fetch', fetchMock)
    const frames: Array<{ id?: string; type: string }> = []
    const onOpen = vi.fn()
    await streamSessionEvents('s1', {
      afterSeq: 7,
      onOpen,
      onFrame: (item) => frames.push(item as never),
    })
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/sessions/s1/events/stream?after_seq=7')
    expect(init.headers).toMatchObject({
      Accept: 'text/event-stream',
      'Last-Event-ID': '7',
    })
    expect(onOpen).toHaveBeenCalledTimes(1)
    expect(frames[0].id).toBe('8')
  })

  it('streamTurn 在 afterSeq>=0 时附带 after_seq 查询参数', async () => {
    const fetchMock = vi.fn().mockResolvedValue(sseResponse([]))
    vi.stubGlobal('fetch', fetchMock)
    await streamTurn('s1', '继续', { permission: 'ask', onFrame: () => undefined, afterSeq: 5 })
    expect(fetchMock.mock.calls[0][0]).toBe('/sessions/s1/stream?after_seq=5')
  })
})
