import { describe, expect, it } from 'vitest'

import type { SessionEvent, StreamFrame } from '../src/core/contracts/types'
import {
  chatReducer,
  describeTurnError,
  emptyChat,
  formatDuration,
  rebuild,
  statusOfReason,
  timelineOf,
  type AssistantItem,
  type ChatState,
  type NoteItem,
  type ToolItem,
} from '../src/core/state/chat'

const TS = '2026-12-17T10:00:00.000Z'

function ev(seq: number, type: string, data: Record<string, unknown>, ts = TS): SessionEvent {
  return { seq, ts, type, data: data as SessionEvent['data'] }
}

const HISTORY: SessionEvent[] = [
  ev(1, 'user/message', {
    message: { role: 'user', content: [{ type: 'text', text: '帮我看看 README' }] },
  }),
  ev(2, 'turn/start', { turn: 1, permission: 'ask' }),
  ev(3, 'step/start', { turn: 1, step: 1 }),
  ev(4, 'assistant/message', {
    message: {
      role: 'assistant',
      content: [
        { type: 'reasoning', text: '先想一想' },
        { type: 'text', text: '好，我来查。' },
      ],
    },
  }),
  ev(5, 'tool/call', { tool_call_id: 'c1', name: 'read_file', arguments: { path: 'README.md' } }),
  ev(6, 'tool/result', {
    message: { role: 'tool', tool_call_id: 'c1', content: [{ type: 'text', text: '# Demo' }] },
    duration_ms: 12,
  }),
  ev(7, 'turn/end', { turn: 1, reason: 'completed' }),
]

describe('rebuild：历史会话回放', () => {
  it('把落盘事件折叠成与流式同构的渲染项', () => {
    const { items, turns } = rebuild(HISTORY)
    expect(items.map((item) => item.kind)).toEqual(['user', 'assistant', 'tool'])

    const user = items[0]
    expect(user.kind === 'user' && user.text).toBe('帮我看看 README')

    const assistant = items[1] as AssistantItem
    expect(assistant.text).toBe('好，我来查。')
    expect(assistant.reasoning).toBe('先想一想')
    expect(assistant.streaming).toBe(false)
    expect(assistant.turn).toBe(1)

    const tool = items[2] as ToolItem
    expect(tool.name).toBe('read_file')
    expect(tool.args).toEqual({ path: 'README.md' })
    expect(tool.status).toBe('ok')
    expect(tool.content).toBe('# Demo')
    expect(tool.durationMs).toBe(12)
    expect(tool.turn).toBe(1)

    expect(turns[1].status).toBe('done')
    expect(turns[1].reason).toBe('completed')
    expect(turns[1].steps).toBe(1)
    expect(turns[1].startedAt).toBe(Date.parse(TS))
    expect(turns[1].endedAt).toBe(Date.parse(TS))
  })

  it('timelineOf 把同一轮的过程收成一个 turn 段，用户消息单独成段', () => {
    const { items, turns } = rebuild(HISTORY)
    const segments = timelineOf({ items, turns, finished: true })
    expect(segments.map((seg) => seg.kind)).toEqual(['user', 'turn'])
    const turn = segments[1]
    expect(turn.kind === 'turn' && turn.turn).toBe(1)
    expect(turn.kind === 'turn' && turn.meta.status).toBe('done')
    expect(turn.kind === 'turn' && turn.items.length).toBe(2)
  })

  it('历史 tool/result 里的图片块变成工具附图，抽帧时间戳补进 caption', () => {
    const events: SessionEvent[] = [
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'tool/call', {
        tool_call_id: 'v1',
        name: 'read_video',
        arguments: { path: 'clip.mp4', frames: 2 },
      }),
      ev(3, 'tool/result', {
        message: {
          role: 'tool',
          tool_call_id: 'v1',
          content: [
            { type: 'text', text: '已从视频 clip.mp4 均匀抽取 2 帧' },
            { type: 'image', media_type: 'image/png', url: 'file:///tmp/frames/frame_01.png' },
            { type: 'image', media_type: 'image/png', url: 'file:///tmp/frames/frame_02.png' },
          ],
        },
        value: {
          frames: [
            { index: 1, timestamp_s: 1.5, path: '/tmp/frames/frame_01.png' },
            { index: 2, timestamp_s: 4.5, path: '/tmp/frames/frame_02.png' },
          ],
        },
      }),
      ev(4, 'turn/end', { turn: 1, reason: 'completed' }),
    ]
    const { items } = rebuild(events)
    const tool = items[0] as ToolItem
    expect(tool.images).toEqual([
      {
        path: 'file:///tmp/frames/frame_01.png',
        mediaType: 'image/png',
        caption: '第 1/2 帧 · 1.50s',
      },
      {
        path: 'file:///tmp/frames/frame_02.png',
        mediaType: 'image/png',
        caption: '第 2/2 帧 · 4.50s',
      },
    ])
  })

  it('工具返回带 code 时记为 error', () => {
    const events: SessionEvent[] = [
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'tool/call', { tool_call_id: 'c9', name: 'shell', arguments: {} }),
      ev(3, 'tool/result', {
        message: { role: 'tool', tool_call_id: 'c9', content: [{ type: 'text', text: '权限不足' }] },
        code: 'DENIED',
      }),
      ev(4, 'turn/end', { turn: 1, reason: 'completed' }),
    ]
    const { items } = rebuild(events)
    const tool = items[0] as ToolItem
    expect(tool.status).toBe('error')
    expect(tool.content).toBe('权限不足')
  })

  it('turn/end 的失败原因被压成一句话，状态映射正确', () => {
    const failed = rebuild([
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'turn/end', { turn: 1, reason: 'error', error: { message: '模型调用超时' } }),
    ])
    expect(failed.turns[1].status).toBe('error')
    expect(failed.turns[1].error).toBe('模型调用超时')

    const blocked = rebuild([
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'turn/end', { turn: 1, reason: 'blocked' }),
    ])
    expect(blocked.turns[1].status).toBe('blocked')
    expect(blocked.turns[1].error).toBe('被运行时拦下')

    const aborted = rebuild([
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'turn/end', { turn: 1, reason: 'aborted' }),
    ])
    expect(aborted.turns[1].status).toBe('stopped')
    expect(aborted.turns[1].error).toBe('')
  })

  it('只有 turn/start 没有 turn/end 的轮次保持 incomplete（刷新不把中断轮当成完成）', () => {
    const { turns } = rebuild([
      ev(1, 'user/message', { message: { role: 'user', content: [{ type: 'text', text: 'hi' }] } }),
      ev(2, 'turn/start', { turn: 1 }),
      ev(3, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '写到一半' }] },
      }),
    ])
    expect(turns[1].status).toBe('incomplete')
    expect(turns[1].endedAt).toBeNull()
  })

  it('压缩注记插在被取代的历史位置，并跟着该轮折叠', () => {
    const events: SessionEvent[] = [
      ...HISTORY,
      ev(
        8,
        'compaction',
        { start_seq: 4, before_chars: 12000, after_chars: 800 },
        '2026-12-17T10:01:00.000Z',
      ),
    ]
    const { items } = rebuild(events)
    expect(items.map((item) => item.kind)).toEqual(['user', 'note', 'assistant', 'tool'])
    const note = items[1] as NoteItem
    expect(note.text).toBe('模型上下文已压缩（约 12.0k → 800 字符）')
    expect(note.turn).toBe(1)
  })

  it('锚点是用户消息时压缩注记独立成条（turn=-1），不把一轮过程劈开', () => {
    const events: SessionEvent[] = [
      ...HISTORY,
      ev(8, 'compaction', { start_seq: 1, before_chars: 500, after_chars: 100 }),
    ]
    const { items, turns } = rebuild(events)
    const note = items.find((item) => item.kind === 'note') as NoteItem | undefined
    expect(note).toBeDefined()
    expect(note?.turn).toBe(-1)
    expect(note?.text).toBe('模型上下文已压缩（约 500 → 100 字符）')
    // 注记落在锚点（用户消息）之前，独立成条，不进入任何一轮的折叠块
    const segments = timelineOf({ items, turns, finished: true })
    expect(segments.map((seg) => seg.kind)).toEqual(['plain', 'user', 'turn'])
  })
})

describe('chatReducer：SSE 实时帧', () => {
  const frame = (type: string, data: Record<string, unknown>): StreamFrame =>
    ({ type, data } as unknown as StreamFrame)

  function play(frames: StreamFrame[]): ChatState {
    let state = chatReducer(emptyChat, { type: 'local-user', text: '查一下目录' })
    for (const f of frames) state = chatReducer(state, { type: 'frame', frame: f })
    return state
  }

  it('流式 text/reasoning delta 合并到同一条 assistant，tool 卡 settled，turn-end 收尾', () => {
    const state = play([
      frame('agent/turn-start', { turn: 1, permission: 'ask' }),
      frame('agent/step-start', { turn: 1, step: 1 }),
      frame('agent/chunk', { turn: 1, step: 1, chunk: { type: 'reasoning-delta', text: '想想' } }),
      frame('agent/chunk', { turn: 1, step: 1, chunk: { type: 'text-delta', text: '先看' } }),
      frame('agent/chunk', { turn: 1, step: 1, chunk: { type: 'text-delta', text: '目录' } }),
      frame('agent/tool-start', {
        turn: 1,
        step: 1,
        tool_call_id: 't1',
        name: 'list_dir',
        arguments: { path: '.' },
      }),
      frame('agent/tool-finish', {
        turn: 1,
        step: 1,
        tool_call_id: 't1',
        duration_ms: 30,
        outcome: { content: 'a.py\nb.py', is_error: false, code: null, value: null },
      }),
      frame('agent/turn-end', { turn: 1, reason: 'completed', steps: 1 }),
    ])

    expect(state.finished).toBe(true)
    expect(state.turns[1].status).toBe('done')
    expect(state.turns[1].steps).toBe(1)

    const assistant = state.items.find((item) => item.kind === 'assistant') as AssistantItem
    expect(assistant.text).toBe('先看目录')
    expect(assistant.reasoning).toBe('想想')
    expect(assistant.streaming).toBe(false)

    const tool = state.items.find((item) => item.kind === 'tool') as ToolItem
    expect(tool.status).toBe('ok')
    expect(tool.content).toBe('a.py\nb.py')
    expect(tool.durationMs).toBe(30)
    expect(tool.images).toEqual([])
  })

  it('agent/tool-finish 的 outcome.images 落到工具附图', () => {
    const state = play([
      frame('agent/turn-start', { turn: 1, permission: 'ask' }),
      frame('agent/tool-start', {
        turn: 1,
        step: 1,
        tool_call_id: 'v1',
        name: 'read_video',
        arguments: { path: 'clip.mp4' },
      }),
      frame('agent/tool-finish', {
        turn: 1,
        step: 1,
        tool_call_id: 'v1',
        duration_ms: 40,
        decision: { kind: 'allow' },
        outcome: {
          content: '已从视频 clip.mp4 均匀抽取 1 帧',
          is_error: false,
          code: null,
          value: { frames: [{ index: 1, timestamp_s: 0.5, path: 'E:/data/frame_01.png' }] },
          images: [
            {
              path: 'E:/data/frames/frame_01.png',
              media_type: 'image/png',
              caption: 'clip.mp4 第 1/1 帧 · 0.50s',
            },
          ],
        },
      }),
    ])
    const tool = state.items.find((item) => item.kind === 'tool') as ToolItem
    expect(tool.status).toBe('ok')
    expect(tool.images).toEqual([
      {
        path: 'E:/data/frames/frame_01.png',
        mediaType: 'image/png',
        caption: 'clip.mp4 第 1/1 帧 · 0.50s',
      },
    ])
  })

  it('运行中追加的 delta 在新 assistant 条目里继续，不会写回已经关掉流的那条', () => {
    let state = chatReducer(emptyChat, { type: 'local-user', text: 'hi' })
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/turn-start', { turn: 1 }),
    })
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/chunk', { turn: 1, step: 1, chunk: { type: 'text-delta', text: 'A' } }),
    })
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/tool-start', { turn: 1, step: 1, tool_call_id: 'x', name: 'shell' }),
    })
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/chunk', { turn: 1, step: 2, chunk: { type: 'text-delta', text: 'B' } }),
    })
    const assistants = state.items.filter((item) => item.kind === 'assistant') as AssistantItem[]
    expect(assistants.map((item) => item.text)).toEqual(['A', 'B'])
    expect(state.turns[1].steps).toBe(2)
  })

  it('agent/notice 成为不参与折叠的独立注记', () => {
    const state = play([
      frame('agent/turn-start', { turn: 1 }),
      frame('agent/notice', { text: '命令已完成' }),
    ])
    const note = state.items.find((item) => item.kind === 'note') as NoteItem
    expect(note.text).toBe('命令已完成')
    expect(note.turn).toBe(-1)
  })

  it('finish 兜底只收敛仍处于 running 的轮次，不改已结束轮', () => {
    let state = chatReducer(emptyChat, { type: 'local-user', text: 'hi' })
    state = chatReducer(state, { type: 'frame', frame: frame('agent/turn-start', { turn: 1 }) })
    state = chatReducer(state, { type: 'finish', status: 'error', error: '断线了' })
    expect(state.finished).toBe(true)
    expect(state.turns[1].status).toBe('error')
    expect(state.turns[1].error).toBe('断线了')
    expect(state.turns[1].endedAt).not.toBeNull()
  })

  it('hydrate 以落盘事件覆盖当前视图（刷新/重同步以服务端为准）', () => {
    let state = chatReducer(emptyChat, { type: 'local-user', text: '本地临时消息' })
    state = chatReducer(state, { type: 'hydrate', events: HISTORY })
    expect(state.finished).toBe(true)
    expect(state.items.some((item) => item.kind === 'user' && item.text === '帮我看看 README')).toBe(true)
    expect(state.items.some((item) => item.kind === 'user' && item.text === '本地临时消息')).toBe(false)
    expect(state.turns[1].status).toBe('done')
  })
})

describe('状态与文案工具', () => {
  it('statusOfReason 映射后端结束原因', () => {
    expect(statusOfReason('completed')).toBe('done')
    expect(statusOfReason('aborted')).toBe('stopped')
    expect(statusOfReason('blocked')).toBe('blocked')
    expect(statusOfReason('incomplete')).toBe('incomplete')
    expect(statusOfReason('error')).toBe('error')
    expect(statusOfReason('anything-else')).toBe('error')
  })

  it('describeTurnError 接受字符串 / 对象 / 数字，超长截断', () => {
    expect(describeTurnError('出错了')).toBe('出错了')
    expect(describeTurnError({ message: '对象消息' })).toBe('对象消息')
    expect(describeTurnError({ detail: '细节' })).toBe('细节')
    expect(describeTurnError({ code: 'E_BOOM' })).toBe('E_BOOM')
    expect(describeTurnError(null, '兜底')).toBe('兜底')
    expect(describeTurnError(undefined, '')).toBe('')
    expect(describeTurnError({ unknown: 1 })).toBe('{"unknown":1}')
    const long = describeTurnError('x'.repeat(100))
    expect(long.length).toBe(71)
    expect(long.endsWith('…')).toBe(true)
  })

  it('formatDuration 口语化耗时', () => {
    expect(formatDuration(-1)).toBe('')
    expect(formatDuration(Number.NaN)).toBe('')
    expect(formatDuration(12400)).toBe('12.4s')
    expect(formatDuration(65000)).toBe('1m 5s')
    expect(formatDuration(120000)).toBe('2m 0s')
    expect(formatDuration(119600)).toBe('2m')
  })
})

describe('每轮用量与缓存命中', () => {
  const frame = (type: string, data: Record<string, unknown>): StreamFrame =>
    ({ type, data } as unknown as StreamFrame)

  it('历史重放累加每步 usage，contextTokens 取最近一次 prompt', () => {
    const events: SessionEvent[] = [
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '第一步' }] },
        usage: { input_tokens: 100, output_tokens: 20, cache_read_tokens: 900, cache_write_tokens: 5 },
      }),
      ev(3, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '第二步' }] },
        usage: { input_tokens: 30, output_tokens: 10, cache_read_tokens: 1200, cache_write_tokens: 0 },
      }),
      ev(4, 'turn/end', { turn: 1, reason: 'completed' }),
    ]
    const { turns } = rebuild(events)
    expect(turns[1].usage).toEqual({
      input_tokens: 130,
      output_tokens: 30,
      cache_read_tokens: 2100,
      cache_write_tokens: 5,
    })
    expect(turns[1].contextTokens).toBe(1230)
  })

  it('流式 assistant 累加用量，turn-end 用累计值收口', () => {
    let state = chatReducer(emptyChat, { type: 'local-user', text: 'hi' })
    state = chatReducer(state, { type: 'frame', frame: frame('agent/turn-start', { turn: 1 }) })
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/assistant', {
        turn: 1,
        step: 1,
        usage: { input_tokens: 50, output_tokens: 10, cache_read_tokens: 450, cache_write_tokens: 0 },
      }),
    })
    expect(state.turns[1].usage.cache_read_tokens).toBe(450)
    expect(state.turns[1].contextTokens).toBe(500)
    state = chatReducer(state, {
      type: 'frame',
      frame: frame('agent/turn-end', {
        turn: 1,
        reason: 'completed',
        steps: 1,
        usage: { input_tokens: 60, output_tokens: 12, cache_read_tokens: 940, cache_write_tokens: 0 },
      }),
    })
    expect(state.turns[1].usage.cache_read_tokens).toBe(940)
    expect(state.turns[1].usage.input_tokens).toBe(60)
  })

  it('hydrate 带 running 时把未收尾的最后一轮标回进行中', () => {
    const openEvents: SessionEvent[] = [
      ev(1, 'turn/start', { turn: 1 }),
      ev(2, 'assistant/message', {
        message: { role: 'assistant', content: [{ type: 'text', text: '还在跑' }] },
        usage: { input_tokens: 10, output_tokens: 5, cache_read_tokens: 90, cache_write_tokens: 0 },
      }),
    ]
    const idle = chatReducer(emptyChat, { type: 'hydrate', events: openEvents })
    expect(idle.turns[1].status).toBe('incomplete')
    const running = chatReducer(emptyChat, { type: 'hydrate', events: openEvents, running: true })
    expect(running.turns[1].status).toBe('running')
    expect(running.turns[1].usage.cache_read_tokens).toBe(90)
  })
})
