import { act, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { StreamFrame } from '../src/core/contracts/types'

const streamMocks = vi.hoisted(() => ({
  streamNotices: vi.fn(),
}))

vi.mock('../src/core/api/stream', () => ({
  streamNotices: streamMocks.streamNotices,
  streamTurn: vi.fn(),
  sendMessage: vi.fn(),
  readSSE: vi.fn(),
}))

import { useNotices } from '../src/app/useNotices'

function Host({
  onFrame,
  onReconnect,
}: {
  onFrame: (frame: StreamFrame) => void
  onReconnect?: () => void
}) {
  const { state, lastError } = useNotices({ onFrame, onReconnect })
  return (
    <div>
      <span data-testid="state">{state}</span>
      <span data-testid="error">{lastError ?? ''}</span>
    </div>
  )
}

const NOTICE: StreamFrame = {
  type: 'agent/notice',
  data: { text: '后台任务完成' },
} as unknown as StreamFrame

beforeEach(() => {
  streamMocks.streamNotices.mockReset()
})

describe('useNotices（常驻通知连接与断线重连）', () => {
  it('连接建立后状态为 live 并转发通知帧；首次连接不算重连', async () => {
    streamMocks.streamNotices.mockImplementation(
      async ({ onFrame, onOpen }: { onFrame: (frame: StreamFrame) => void; onOpen?: () => void }) => {
        onOpen?.()
        onFrame(NOTICE)
        // 不结束：模拟长连接一直挂着
        await new Promise(() => undefined)
      },
    )
    const onFrame = vi.fn()
    const onReconnect = vi.fn()
    const { unmount } = render(<Host onFrame={onFrame} onReconnect={onReconnect} />)

    await waitFor(() => expect(screen.getByTestId('state')).toHaveTextContent('live'))
    expect(onFrame).toHaveBeenCalledWith(NOTICE)
    expect(onReconnect).not.toHaveBeenCalled()
    unmount()
  })

  it('连接自然断开后按断开处理；恢复联网（online）立即重连并触发一次全量重同步', async () => {
    let calls = 0
    streamMocks.streamNotices.mockImplementation(
      async ({ onOpen }: { onOpen?: () => void }) => {
        calls += 1
        onOpen?.()
        if (calls === 1) return
        await new Promise(() => undefined)
      },
    )
    const onReconnect = vi.fn()
    const { unmount } = render(<Host onFrame={() => undefined} onReconnect={onReconnect} />)

    await waitFor(() => expect(streamMocks.streamNotices).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.getByTestId('state')).toHaveTextContent('offline'))
    expect(onReconnect).not.toHaveBeenCalled()

    await act(async () => {
      window.dispatchEvent(new Event('online'))
    })
    await waitFor(() => expect(streamMocks.streamNotices).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByTestId('state')).toHaveTextContent('live'))
    expect(onReconnect).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('连接报错时如实记录最后错误并进入 offline，不抛给调用方', async () => {
    streamMocks.streamNotices.mockRejectedValue(new Error('连不上后端'))
    const { unmount } = render(<Host onFrame={() => undefined} />)
    await waitFor(() => expect(screen.getByTestId('state')).toHaveTextContent('offline'))
    expect(screen.getByTestId('error')).toHaveTextContent('连不上后端')
    unmount()
  })

  it('卸载时中止连接并清理重连计时器', async () => {
    let aborted = false
    streamMocks.streamNotices.mockImplementation(
      async ({ signal }: { signal?: AbortSignal }) => {
        signal?.addEventListener('abort', () => {
          aborted = true
        })
        await new Promise(() => undefined)
      },
    )
    const { unmount } = render(<Host onFrame={() => undefined} />)
    await waitFor(() => expect(streamMocks.streamNotices).toHaveBeenCalledTimes(1))
    unmount()
    expect(aborted).toBe(true)
  })
})
