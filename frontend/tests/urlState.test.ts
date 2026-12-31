import { describe, expect, it, vi } from 'vitest'

import { readBrowseFromUrl, readBrowseRootFromUrl, readFileFromUrl, readSettingsTab, readView, setUrlParams } from '../src/app/urlState'

describe('urlState：主导航收拢后的视图与设置分区', () => {
  it('旧一级入口（记忆/能力/设备/语音）落到系统设置对应分区', () => {
    const cases: Array<[string, string]> = [
      ['/?view=memory', 'memory'],
      ['/?view=ops', 'memory'],
      ['/?view=capability', 'caps'],
      ['/?view=voice', 'device'],
      ['/?view=device', 'device'],
      ['/?view=home', 'device'],
    ]
    for (const [url, tab] of cases) {
      window.history.replaceState({}, '', url)
      expect(readView()).toBe('settings')
      expect(readSettingsTab()).toBe(tab)
    }
  })

  it('保留的一级视图与 ?settings= 显式分区', () => {
    window.history.replaceState({}, '', '/')
    expect(readView()).toBe('chat')
    expect(readSettingsTab()).toBeNull()

    for (const view of ['tasks', 'proactive', 'observability']) {
      window.history.replaceState({}, '', `/?view=${view}`)
      expect(readView()).toBe(view)
    }

    window.history.replaceState({}, '', '/?settings=memory')
    expect(readView()).toBe('settings')
    expect(readSettingsTab()).toBe('memory')

    window.history.replaceState({}, '', '/?settings=1')
    expect(readView()).toBe('settings')
    expect(readSettingsTab()).toBe('model')

    window.history.replaceState({}, '', '/?settings=diag')
    expect(readView()).toBe('settings')
    expect(readSettingsTab()).toBe('diag')
  })
})

// FE-ROOT-003: authored only; execution NOT_RUN until explicit additional budget.
describe('urlState: explicit browse root, not execution scope', () => {
  it('round-trips Chinese/Windows/special-character roots once, preserving unrelated params/hash', () => {
    const root = 'D:\\资料 项目\\A&B+#%2F'
    window.history.replaceState({}, '', '/?session=s1&unrelated=keep#anchor')
    setUrlParams({ browse: '1', root })
    expect(readBrowseFromUrl()).toBe(true)
    expect(readBrowseRootFromUrl()).toBe(root)
    expect(new URL(window.location.href).searchParams.get('unrelated')).toBe('keep')
    expect(window.location.hash).toBe('#anchor')
    setUrlParams({ browse: null, file: '同名 文档.md' })
    expect(readFileFromUrl()).toBe('同名 文档.md')
    expect(readBrowseRootFromUrl()).toBe(root)
    setUrlParams({ file: null, root: null })
    expect(new URL(window.location.href).searchParams.has('root')).toBe(false)
    expect(readBrowseRootFromUrl()).toBeNull()
  })

  it('preserves legacy links and ignores missing/blank/orphan roots', () => {
    for (const query of ['?file=README.md', '?browse=1', '?browse=1&root=', '?browse=1&root=%20%20', '?root=%2Fother']) {
      window.history.replaceState({}, '', `/${query}`)
      expect(readBrowseRootFromUrl()).toBeNull()
    }
    window.history.replaceState({}, '', '/?view=code&file=README.md&root=%2Fother')
    expect(readBrowseRootFromUrl()).toBe('/other')
  })

  it('does not enable a file pane in a non-chat view, regardless of file/browse/root', () => {
    for (const view of ['tasks', 'settings', 'device']) {
      window.history.replaceState({}, '', `/?view=${view}&browse=1&root=%2Fother`)
      expect(readBrowseRootFromUrl()).toBeNull()
      expect(readBrowseFromUrl()).toBe(false)
      expect(readFileFromUrl()).toBeNull()
    }
  })

  it.each([320, 390, 720, 721])('restores file/browse/root on a %spx viewport just like click navigation', width => {
    const media = vi.spyOn(window, 'matchMedia').mockImplementation(query => ({
      matches: width <= 720, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    try {
      const root = 'D:\\资料 项目\\A&B+#%2F'
      window.history.replaceState({}, '', '/?session=s1#anchor')
      setUrlParams({ file: '同名 文档.md', root })
      expect(readView()).toBe('chat')
      expect(readFileFromUrl()).toBe('同名 文档.md')
      expect(readBrowseRootFromUrl()).toBe(root)
      setUrlParams({ file: null, browse: '1' })
      expect(readFileFromUrl()).toBeNull()
      expect(readBrowseFromUrl()).toBe(true)
      expect(readBrowseRootFromUrl()).toBe(root)
      expect(new URL(window.location.href).searchParams.get('session')).toBe('s1')
      expect(window.location.hash).toBe('#anchor')
    } finally {
      media.mockRestore()
    }
  })
})
