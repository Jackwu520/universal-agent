/**
 * 地址栏状态（URL 即「我现在在哪」）：
 * ?view=home|tasks|ops · ?session= · ?file= · ?browse=1 · ?settings=model|caps|look|advanced
 * ?theme=light|dark · ?skin=whale|professional · ?avatar=off · ?permission= · ?reset=1
 *
 * 只做读写与解析，不持有 React 状态；App 在状态变化时调用 replaceState（不塞历史记录）。
 */

import type { PermissionMode, SessionEvent } from '../core/contracts/types'
import type { SettingsTab } from '../features/settings/SettingsDialog'

export type View = 'chat' | 'tasks' | 'ops' | 'home'

export function readView(): View {
  const view = new URLSearchParams(window.location.search).get('view')
  if (view === 'home') return 'home'
  if (view === 'tasks') return 'tasks'
  if (view === 'ops') return 'ops'
  return 'chat'
}

/** 非 chat 视图（任务中心 / 操作台 / 家里）不显示文件抽屉与目录浏览。 */
function isNonChatView(view: string | null): boolean {
  return view === 'home' || view === 'tasks' || view === 'ops'
}

/** 旧链接 `?view=code&file=…` 与新的 `?file=…` 一样：在对话里滑出文件抽屉。 */
export function readFileFromUrl(): string | null {
  // 手机上不提供文件预览（方案 A）：直接忽略地址里的文件参数。
  if (window.matchMedia('(max-width: 720px)').matches) return null
  const params = new URLSearchParams(window.location.search)
  if (isNonChatView(params.get('view'))) return null
  const file = params.get('file')
  return file && file.trim() ? file : null
}

/** `?browse=1`：不点具体文件，直接把文件抽屉开在「浏览工作区目录」上。 */
export function readBrowseFromUrl(): boolean {
  if (window.matchMedia('(max-width: 720px)').matches) return false
  const params = new URLSearchParams(window.location.search)
  const view = params.get('view')
  if (isNonChatView(view)) return false
  return params.get('browse') === '1'
}

/** `?settings=model|caps|look|advanced` 直接打开设置到对应标签（`settings=1` 等同 model）。 */
export function readSettingsTab(): SettingsTab | null {
  const raw = new URLSearchParams(window.location.search).get('settings')
  if (!raw) return null
  if (raw === 'caps' || raw === 'look' || raw === 'advanced') return raw
  return 'model'
}

export function readPermission(): PermissionMode {
  const raw = new URLSearchParams(window.location.search).get('permission')
  if (isPermission(raw)) return raw
  try {
    const stored = localStorage.getItem('ua.permission')
    if (isPermission(stored)) return stored
  } catch {
    // 隐私模式：回默认档位
  }
  // 用户明确要求：新会话默认全自动。旧会话仍以该会话最后一轮记录的档位为准。
  return 'allow'
}

export function isPermission(value: unknown): value is PermissionMode {
  return value === 'readonly' || value === 'ask' || value === 'allow'
}

/**
 * 会话最后一轮用的档位。
 * 不另存一份"会话 → 档位"的映射：`turn/start` 已经把每轮实际生效的档位写进事件流了。
 */
export function lastPermission(events: SessionEvent[]): PermissionMode | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index]
    if (event.type !== 'turn/start') continue
    const raw = event.data.permission
    return isPermission(raw) ? raw : null
  }
  return null
}

/** 统一的 replaceState 帮手：传 null 表示删除该参数。 */
export function setUrlParams(patch: Record<string, string | null>): void {
  const url = new URL(window.location.href)
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) url.searchParams.delete(key)
    else url.searchParams.set(key, value)
  }
  window.history.replaceState({}, '', url)
}

/** 多标签页同步信号：写一下 localStorage 的修订号，其他标签页收到 storage 事件后刷新。 */
export const SESSIONS_REV_KEY = 'ua.sessions.rev'

export function broadcastSessionsChanged(): void {
  try {
    localStorage.setItem(SESSIONS_REV_KEY, String(Date.now()))
  } catch {
    // 隐私模式：没有跨标签同步也不影响本页
  }
}
