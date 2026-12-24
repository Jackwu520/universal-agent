import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SettingsView } from '../src/core/contracts/types'

const apiMocks = vi.hoisted(() => ({
  settings: vi.fn(),
  patchSettings: vi.fn(),
}))

vi.mock('../src/core/api/client', () => {
  class ApiError extends Error {
    readonly status = 0
    readonly detail = null
    readonly code = null
  }
  return {
    api: apiMocks,
    ApiError,
    OFFLINE_HINT: '连不上后端',
    errorText: (err: unknown) => (err instanceof Error ? err.message : String(err)),
    readToolState: () => 'unknown',
    TOOL_STATE_KEYS: [],
    TOOL_STATE_LABELS: {},
  }
})

import { MediaLimitsSection } from '../src/features/settings/SettingsDialog'

const VIEW = {
  media_max_image_bytes: 5 * 1024 * 1024,
  media_max_video_bytes: 100 * 1024 * 1024,
  media_max_video_frames: 6,
} as unknown as SettingsView

describe('MediaLimitsSection：媒体读取上限配置', () => {
  beforeEach(() => {
    apiMocks.settings.mockReset()
    apiMocks.patchSettings.mockReset()
  })

  it('读取当前上限并按字节 / 帧数提交保存', async () => {
    apiMocks.settings.mockResolvedValue(VIEW)
    apiMocks.patchSettings.mockResolvedValue({
      ...VIEW,
      media_max_image_bytes: 2 * 1024 * 1024,
      media_max_video_bytes: 50 * 1024 * 1024,
      media_max_video_frames: 4,
    })
    render(<MediaLimitsSection />)

    const imageInput = (await screen.findByLabelText('图片单张上限（MiB）')) as HTMLInputElement
    const videoInput = screen.getByLabelText('视频单文件上限（MiB）') as HTMLInputElement
    const framesInput = screen.getByLabelText('默认抽帧数（1–12）') as HTMLInputElement
    expect(imageInput.value).toBe('5')
    expect(videoInput.value).toBe('100')
    expect(framesInput.value).toBe('6')

    fireEvent.change(imageInput, { target: { value: '2' } })
    fireEvent.change(videoInput, { target: { value: '50' } })
    fireEvent.change(framesInput, { target: { value: '4' } })
    fireEvent.click(screen.getByRole('button', { name: '保存媒体上限' }))

    await waitFor(() =>
      expect(apiMocks.patchSettings).toHaveBeenCalledWith({
        media_max_image_bytes: 2 * 1024 * 1024,
        media_max_video_bytes: 50 * 1024 * 1024,
        media_max_video_frames: 4,
      }),
    )
    expect(await screen.findByText('已保存，下一轮对话生效')).toBeTruthy()
    expect(imageInput.value).toBe('2')
  })

  it('抽帧数越界时不发请求并提示', async () => {
    apiMocks.settings.mockResolvedValue(VIEW)
    render(<MediaLimitsSection />)

    const framesInput = await screen.findByLabelText('默认抽帧数（1–12）')
    fireEvent.change(framesInput, { target: { value: '13' } })
    fireEvent.click(screen.getByRole('button', { name: '保存媒体上限' }))

    expect(await screen.findByText('默认抽帧数必须是 1–12 的整数')).toBeTruthy()
    expect(apiMocks.patchSettings).not.toHaveBeenCalled()
  })

  it('后端拒绝时展示错误信息', async () => {
    apiMocks.settings.mockResolvedValue(VIEW)
    apiMocks.patchSettings.mockRejectedValue(new Error('这个实例没有可写的 .env'))
    render(<MediaLimitsSection />)

    fireEvent.click(await screen.findByRole('button', { name: '保存媒体上限' }))
    expect(await screen.findByText('这个实例没有可写的 .env')).toBeTruthy()
  })
})
