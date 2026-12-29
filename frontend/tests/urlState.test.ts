import { describe, expect, it } from 'vitest'

import { readSettingsTab, readView } from '../src/app/urlState'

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
