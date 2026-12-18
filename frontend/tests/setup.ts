import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'

/** jsdom 没有 matchMedia：给一个可被测试覆盖的最小实现。 */
export function installMatchMedia(matches = false): void {
  vi.stubGlobal(
    'matchMedia',
    vi.fn((query: string) => ({
      matches,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(() => false),
    })),
  )
}

beforeEach(() => {
  installMatchMedia(false)
})

afterEach(() => {
  cleanup()
  localStorage.clear()
  vi.unstubAllGlobals()
  const root = document.documentElement
  delete root.dataset.skin
  delete root.dataset.theme
  delete root.dataset.motion
  window.history.replaceState({}, '', '/')
})
