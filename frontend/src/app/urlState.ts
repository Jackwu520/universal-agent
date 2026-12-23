/**
 * 地址栏状态（URL 即「我现在在哪」）：
 * ?view=home(默认)|chat|tasks|proactive|memory|capability|device|voice|observability|settings
 * ?session= · ?file= · ?browse=1 · ?settings=model|caps|look|advanced
 * ?theme=light|dark · ?skin=whale|professional · ?avatar=off · ?permission= · ?reset=1
 *
 * 旧链接兼容：`?view=home`（原「家里」）→ 设备中心；`?view=ops`（原「操作台」）→ 记忆中心。
 * 只做读写与解析，不持有 React 状态；App 在状态变化时调用 replaceState（不塞历史记录）。
 */

import type { PermissionMode, SessionEvent } from '../core/contracts/types'
import type { SettingsTab } from '../features/settings/SettingsDialog'

export type View =
  | 'home'
  | 'chat'
  | 'tasks'
  | 'proactive'
  | 'memory'
  | 'capability'
  | 'device'
  | 'voice'
  | 'observability'
  | 'settings'

const VIEWS: readonly View[] = [
  'home',
  'chat',
  'tasks',
  'proactive',
  'memory',
  'capability',
  'device',
  'voice',
  'observability',
  'settings',
]

function isView(value: string | null): value is View {
  return value !== null && (VIEWS as readonly string[]).includes(value)
}

export function readView(): View {
  const params = new URLSearchParams(window.location.search)
  const view = params.get('view')
  // 旧链接：原「家里」与「操作台」分别落到设备中心与记忆中心。
  if (view === 'home') return 'device'
  if (view === 'ops') return 'memory'
  if (isView(view)) return view
  // 没有 view 参数时：带会话/文件/浏览参数直接进对话；带设置参数进系统设置；否则是首页。
  if (params.get('session') || params.get('file') || params.get('browse') === '1') return 'chat'
  if (params.get('settings')) return 'settings'
  return 'home'
}

/** 旧链接 `?view=code&file=…` 与新的 `?file=…` 一样：在对话里滑出文件抽屉。 */
export function readFileFromUrl(): string | null {
  // 手机上不提供文件预览（方案 A）：直接忽略地址里的文件参数。
  if (window.matchMedia('(max-width: 720px)').matches) return null
  if (readView() !== 'chat') return null
  const file = new URLSearchParams(window.location.search).get('file')
  return file && file.trim() ? file : null
}

/** `?browse=1`：不点具体文件，直接把文件抽屉开在「浏览工作区目录」上。 */
export function readBrowseFromUrl(): boolean {
  if (window.matchMedia('(max-width: 720px)').matches) return false
  if (readView() !== 'chat') return false
  return new URLSearchParams(window.location.search).get('browse') === '1'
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
