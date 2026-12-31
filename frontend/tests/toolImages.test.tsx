import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  mediaFile: vi.fn(),
}))

vi.mock('../src/core/api/client', () => ({
  api: apiMocks,
  ApiError: class extends Error {},
  OFFLINE_HINT: '连不上后端',
  errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
  toApiError: vi.fn(),
}))

import { ToolCard } from '../src/features/chat/ToolCard'
import type { ToolItem } from '../src/core/state/chat'

function item(overrides: Partial<ToolItem> = {}): ToolItem {
  return {
    key: 'k1',
    kind: 'tool',
    callId: 'c1',
    name: 'read_video',
    args: { path: 'clip.mp4' },
    status: 'ok',
    content: '已抽帧',
    images: [],
    widgets: [],
    value: null,
    durationMs: 42,
    decision: '',
    turn: 1,
    ...overrides,
  }
}

describe('ToolCard 工具附图', () => {
  beforeEach(() => {
    apiMocks.mediaFile.mockReset()
  })

  it('没有附图时不请求 /media/file', () => {
    render(<ToolCard item={item()} />)
    expect(apiMocks.mediaFile).not.toHaveBeenCalled()
  })

  it('同一附图换会话后重新检查归属，不复用前一个会话的结果', async () => {
    const image = { path: '/images/view-1234567890123456.jpg', mediaType: 'image/jpeg', caption: '截图' }
    apiMocks.mediaFile.mockResolvedValueOnce({ kind: 'image', dataUrl: 'data:image/jpeg;base64,AA==' })
      .mockRejectedValueOnce(new Error('not found'))
    const card = item({ images: [image] })
    const { rerender } = render(<ToolCard item={card} sessionId="s1" />)
    fireEvent.click(await screen.findByRole('button', { name: '查看附图：截图' }))
    rerender(<ToolCard item={card} sessionId="s2" />)
    expect(await screen.findByText('截图（无法预览）')).toBeInTheDocument()
    expect(apiMocks.mediaFile.mock.calls).toEqual([[image.path, 's1'], [image.path, 's2']])
    expect(screen.queryByRole('dialog', { name: '查看工具附图' })).toBeNull()
    apiMocks.mediaFile.mockRejectedValueOnce(new Error('revoked'))
    rerender(<ToolCard item={card} sessionId="s1" />)
    expect(screen.queryByRole('dialog', { name: '查看工具附图' })).toBeNull()
    expect(await screen.findByText('截图（无法预览）')).toBeInTheDocument()
    expect(apiMocks.mediaFile).toHaveBeenLastCalledWith(image.path, 's1')
    expect(screen.queryByRole('dialog', { name: '查看工具附图' })).toBeNull()
  })

  it('多帧缩略图按 caption 渲染；点击放大，Esc 关闭', async () => {
    apiMocks.mediaFile.mockImplementation((path: string) =>
      Promise.resolve({
        kind: 'image',
        mime: 'image/png',
        dataUrl: `data:image/png;base64,${path}`,
        size: 10,
      }),
    )
    render(
      <ToolCard
        item={item({
          images: [
            {
              path: '/frames/frame_01.png',
              mediaType: 'image/png',
              caption: 'clip.mp4 第 1/2 帧 · 1.50s',
            },
            {
              path: '/frames/frame_02.png',
              mediaType: 'image/png',
              caption: 'clip.mp4 第 2/2 帧 · 4.50s',
            },
          ],
        })}
      />,
    )
    await waitFor(() => expect(apiMocks.mediaFile).toHaveBeenCalledTimes(2))
    const thumbs = await screen.findAllByRole('button', { name: /查看附图/ })
    expect(thumbs).toHaveLength(2)
    expect(screen.getByText('clip.mp4 第 1/2 帧 · 1.50s')).toBeTruthy()
    expect(thumbs[0].querySelector('img')?.getAttribute('src')).toContain('data:image/png')

    fireEvent.click(thumbs[0])
    const dialog = await screen.findByRole('dialog', { name: '查看工具附图' })
    expect(dialog.querySelector('img')?.getAttribute('alt')).toBe('clip.mp4 第 1/2 帧 · 1.50s')

    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '查看工具附图' })).toBeNull())
  })

  it('预览失败时显示占位与说明，不抛错', async () => {
    apiMocks.mediaFile.mockRejectedValue(new Error('boom'))
    render(
      <ToolCard
        item={item({
          images: [{ path: '/frames/broken.png', mediaType: 'image/png', caption: '' }],
        })}
      />,
    )
    expect(await screen.findByText('broken.png（无法预览）')).toBeTruthy()
  })
})
