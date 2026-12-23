import { describe, expect, it, vi } from 'vitest'

import {
  APPEARANCE_EVENT,
  APPEARANCE_KEY,
  DEFAULT_APPEARANCE,
  applyAppearance,
  isSkinId,
  normalizeAppearance,
  readAppearance,
  resolveTheme,
  watchSystemTheme,
  writeAppearance,
  type AppearanceConfig,
} from '../src/core/state/theme'

function setUrl(query: string): void {
  window.history.replaceState({}, '', `/${query}`)
}

describe('normalizeAppearance', () => {
  it('空值与垃圾值一律回落到默认外观（专业工作台 + 浅色）', () => {
    expect(normalizeAppearance(undefined)).toEqual(DEFAULT_APPEARANCE)
    expect(normalizeAppearance(null)).toEqual(DEFAULT_APPEARANCE)
    expect(normalizeAppearance('dark')).toEqual(DEFAULT_APPEARANCE)
    expect(normalizeAppearance(42)).toEqual(DEFAULT_APPEARANCE)
  })

  it('只接受合法字段，非法值逐项被忽略', () => {
    const result = normalizeAppearance({
      themeId: 'professional',
      colorMode: 'system',
      avatarId: 'unknown',
      avatarEnabled: false,
      motionEnabled: 'yes',
    })
    expect(result).toEqual({
      themeId: 'professional',
      colorMode: 'system',
      avatarId: 'amo',
      avatarEnabled: false,
      motionEnabled: true,
    })
  })

  it('角色与主题互不影响：专业主题可以保留阿墨，鲸鱼主题可以关掉角色', () => {
    const proWithAmo = normalizeAppearance({ themeId: 'professional', avatarEnabled: true })
    expect(proWithAmo.themeId).toBe('professional')
    expect(proWithAmo.avatarEnabled).toBe(true)
    const whaleNoAvatar = normalizeAppearance({ themeId: 'whale', avatarEnabled: false })
    expect(whaleNoAvatar.themeId).toBe('whale')
    expect(whaleNoAvatar.avatarEnabled).toBe(false)
  })
})

describe('readAppearance', () => {
  it('没有任何存储时返回默认外观', () => {
    expect(readAppearance()).toEqual(DEFAULT_APPEARANCE)
  })

  it('读取 localStorage 里的 ua.appearance', () => {
    const saved: AppearanceConfig = {
      themeId: 'professional',
      colorMode: 'light',
      avatarId: 'amo',
      avatarEnabled: false,
      motionEnabled: false,
    }
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify(saved))
    expect(readAppearance()).toEqual(saved)
  })

  it('损坏的 JSON 不抛错，回落默认', () => {
    localStorage.setItem(APPEARANCE_KEY, '{not-json')
    expect(readAppearance()).toEqual(DEFAULT_APPEARANCE)
  })

  it('旧版 ua.theme 键（chosen=1）迁移到 colorMode，不丢历史明暗选择', () => {
    localStorage.setItem('ua.theme', 'light')
    localStorage.setItem('ua.theme.chosen', '1')
    expect(readAppearance().colorMode).toBe('light')
  })

  it('旧版 ua.theme 没被用户选过（无 chosen 标记）时不迁移，沿用默认浅色', () => {
    localStorage.setItem('ua.theme', 'light')
    expect(readAppearance().colorMode).toBe('light')
    localStorage.setItem('ua.theme', 'dark')
    expect(readAppearance().colorMode).toBe('light')
  })

  it('新键优先于旧键', () => {
    localStorage.setItem('ua.theme', 'light')
    localStorage.setItem('ua.theme.chosen', '1')
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify({ ...DEFAULT_APPEARANCE, colorMode: 'dark' }))
    expect(readAppearance().colorMode).toBe('dark')
  })

  it('地址栏参数覆盖存储（截图 / 分享用）', () => {
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify(DEFAULT_APPEARANCE))
    setUrl('?skin=professional&theme=light&avatar=off&motion=off')
    const read = readAppearance()
    expect(read.themeId).toBe('professional')
    expect(read.colorMode).toBe('light')
    expect(read.avatarEnabled).toBe(false)
    expect(read.motionEnabled).toBe(false)
  })

  it('非法地址栏值被忽略', () => {
    setUrl('?skin=neon&theme=purple&avatar=maybe&motion=slow')
    expect(readAppearance()).toEqual(DEFAULT_APPEARANCE)
  })
})

describe('writeAppearance', () => {
  it('写入 ua.appearance 并广播事件', () => {
    const listener = vi.fn()
    window.addEventListener(APPEARANCE_EVENT, listener)
    const next: AppearanceConfig = { ...DEFAULT_APPEARANCE, themeId: 'professional', colorMode: 'light' }
    writeAppearance(next)
    expect(JSON.parse(localStorage.getItem(APPEARANCE_KEY) ?? '{}')).toEqual(next)
    expect(listener).toHaveBeenCalledTimes(1)
    expect((listener.mock.calls[0][0] as CustomEvent).detail).toEqual(next)
    window.removeEventListener(APPEARANCE_EVENT, listener)
  })

  it('同时同步旧键 ua.theme / ua.theme.chosen', () => {
    writeAppearance({ ...DEFAULT_APPEARANCE, colorMode: 'light' })
    expect(localStorage.getItem('ua.theme')).toBe('light')
    expect(localStorage.getItem('ua.theme.chosen')).toBe('1')
  })

  it('跟随系统时不覆盖旧键里的明暗', () => {
    localStorage.setItem('ua.theme', 'dark')
    localStorage.setItem('ua.theme.chosen', '1')
    writeAppearance({ ...DEFAULT_APPEARANCE, colorMode: 'system' })
    expect(localStorage.getItem('ua.theme')).toBe('dark')
  })
})

describe('resolveTheme / applyAppearance', () => {
  it('显式明暗直接返回', () => {
    expect(resolveTheme('light')).toBe('light')
    expect(resolveTheme('dark')).toBe('dark')
  })

  it('system 跟随操作系统（matchMedia 命中深色 → dark）', () => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: query === '(prefers-color-scheme: dark)',
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
    expect(resolveTheme('system')).toBe('dark')
  })

  it('system 在系统为浅色时返回 light', () => {
    expect(resolveTheme('system')).toBe('light')
  })

  it('applyAppearance 写 <html data-skin/data-theme/data-motion> 并返回解析后的明暗', () => {
    const resolved = applyAppearance({
      themeId: 'professional',
      colorMode: 'light',
      avatarId: 'amo',
      avatarEnabled: true,
      motionEnabled: false,
    })
    expect(resolved).toBe('light')
    expect(document.documentElement.dataset.skin).toBe('professional')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(document.documentElement.dataset.motion).toBe('off')
  })
})

describe('watchSystemTheme / isSkinId', () => {
  it('返回的清理函数会移除监听', () => {
    const remove = vi.fn()
    const add = vi.fn()
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: false,
        addEventListener: add,
        removeEventListener: remove,
      })),
    )
    const stop = watchSystemTheme(() => undefined)
    expect(add).toHaveBeenCalledWith('change', expect.any(Function))
    stop()
    expect(remove).toHaveBeenCalledWith('change', expect.any(Function))
  })

  it('isSkinId 只认 whale / professional', () => {
    expect(isSkinId('whale')).toBe(true)
    expect(isSkinId('professional')).toBe(true)
    expect(isSkinId('neon')).toBe(false)
    expect(isSkinId(null)).toBe(false)
  })
})
