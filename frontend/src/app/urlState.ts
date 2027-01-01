/**
 * 地址栏状态（URL 即「我现在在哪」）：
 * 一级视图只剩 5 个：?view=chat(默认)|tasks|proactive|observability|settings
 * ?session= · ?file= · ?browse=1 · ?root=（显式浏览根，不是执行根） · ?settings=model|caps|memory|device|look|advanced|diag
 * ?theme=light|dark · ?skin=whale|professional · ?avatar=off · ?permission= · ?reset=1
 *
 * 旧链接兼容（原一级入口已并入系统设置）：
 * `?view=memory` / `?view=ops`（原操作台）→ 设置 › 记忆与数据；
 * `?view=capability` → 设置 › 能力与工具组；
 * `?view=device` / `?view=home`（原家里）、`?view=voice` → 设置 › 设备与语音。
 * 只做读写与解析，不持有 React 状态；App 在状态变化时调用 replaceState（不塞历史记录）。
 */

import type { PermissionMode, SessionEvent } from '../core/contracts/types'
import type { SettingsTab } from '../features/settings/SettingsDialog'

export type View = 'chat' | 'tasks' | 'proactive' | 'observability' | 'settings'

const VIEWS: readonly View[] = ['chat', 'tasks', 'proactive', 'observability', 'settings']

/** 旧一级入口 → 收拢后的系统设置分区。 */
const LEGACY_VIEW_SETTINGS_TAB: Record<string, SettingsTab> = {
  memory: 'memory',
  ops: 'memory',
  capability: 'caps',
  device: 'device',
  home: 'device',
  voice: 'device',
}

const SETTINGS_TABS: readonly SettingsTab[] = [
  'model',
  'caps',
  'memory',
  'device',
  'look',
  'advanced',
  'diag',
]

function isView(value: string | null): value is View {
  return value !== null && (VIEWS as readonly string[]).includes(value)
}

function isSettingsTab(value: string | null): value is SettingsTab {
  return value !== null && (SETTINGS_TABS as readonly string[]).includes(value)
}

export function readView(): View {
  const params = new URLSearchParams(window.location.search)
  const view = params.get('view')
  // 旧链接：原一级入口（记忆/能力/设备/语音）统一落到系统设置对应分区（分区由 readSettingsTab 解析）。
  if (view !== null && view in LEGACY_VIEW_SETTINGS_TAB) return 'settings'
  if (isView(view)) return view
  // 没有 view 参数时：带设置参数进系统设置；其余一律默认进对话视图（会话目录 + 对话区）。
  if (params.get('settings')) return 'settings'
  return 'chat'
}

/** 旧链接 `?view=code&file=…` 与新的 `?file=…` 一样：在对话里滑出文件抽屉。 */
export function readFileFromUrl(): string | null {
  // 窄屏复用同一文件区的单列布局，深链/刷新与点击入口保持一致。
  if (readView() !== 'chat') return null
  const file = new URLSearchParams(window.location.search).get('file')
  return file && file.trim() ? file : null
}

/** `?browse=1`：不点具体文件，直接把文件抽屉开在「浏览工作区目录」上。 */
export function readBrowseFromUrl(): boolean {
  if (readView() !== 'chat') return false
  return new URLSearchParams(window.location.search).get('browse') === '1'
}

/** Explicit browse root; an orphan root must not open the file pane.
 * This is navigation context only, never authorization or a session execution cwd.
 */
export function readBrowseRootFromUrl(): string | null {
  if (!readBrowseFromUrl() && readFileFromUrl() === null) return null
  const root = new URLSearchParams(window.location.search).get('root')
  return root && root.trim() ? root : null
}

/** `?settings=model|caps|memory|device|look|advanced|diag` 直接打开设置到对应分区（`settings=1` 等同 model）。 */
export function readSettingsTab(): SettingsTab | null {
  const params = new URLSearchParams(window.location.search)
  const raw = params.get('settings')
  if (isSettingsTab(raw)) return raw
  if (raw) return 'model'
  const view = params.get('view')
  if (view !== null && view in LEGACY_VIEW_SETTINGS_TAB) return LEGACY_VIEW_SETTINGS_TAB[view]
  return null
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
