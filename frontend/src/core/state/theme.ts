/**
 * 外观配置：主题皮肤 × 颜色模式 × 角色开关（FE-01 §3.1 / §3.2）。
 *
 * 角色与主题彻底解耦：`themeId` 只管视觉皮肤，`avatarId` / `avatarEnabled` 只管桌宠。
 * 任何组合都合法（鲸鱼皮肤 + 阿墨、专业皮肤 + 阿墨、专业皮肤关阿墨、换角色保留主题）。
 * 切换外观只写 localStorage 与 `<html data-*>`，不碰会话、任务、权限和记忆。
 *
 * DOM 契约：
 *   <html data-skin="whale|professional" data-theme="light|dark" data-motion="on|off">
 * `data-theme` 仍只表示解析后的明暗，既有 6600 行样式里的 `[data-theme='dark']`
 * 规则无需改动；皮肤差异由 `data-skin` + styles/themes/*.css 叠加。
 */

export type SkinId = 'whale' | 'professional'
export type ColorMode = 'light' | 'dark' | 'system'
export type ResolvedTheme = 'light' | 'dark'
export type AvatarId = 'amo'

export interface AppearanceConfig {
  themeId: SkinId
  colorMode: ColorMode
  avatarId: AvatarId
  avatarEnabled: boolean
  motionEnabled: boolean
}

export const APPEARANCE_KEY = 'ua.appearance.v2'
/** 同一标签页内的外观变化事件（storage 事件只在其他标签页触发）。 */
export const APPEARANCE_EVENT = 'ua:appearance'

/** 旧版键：保留读取与写入迁移，历史上选过的明暗不丢。 */
const LEGACY_THEME_KEY = 'ua.theme'
const LEGACY_THEME_CHOSEN_KEY = 'ua.theme.chosen'

export const SKINS: ReadonlyArray<{ id: SkinId; label: string; desc: string }> = [
  {
    id: 'professional',
    label: '专业工作台',
    desc: '暖纸底色与松绿主色，克制清晰，适合长时间开发与阅读',
  },
  {
    id: 'whale',
    label: '鲸鱼工坊',
    desc: '深海女仆皮肤，保留案头鲸阿墨与完整角色动效（可选）',
  },
]

export const COLOR_MODES: ReadonlyArray<{ id: ColorMode; label: string; desc: string }> = [
  { id: 'light', label: '浅色', desc: '' },
  { id: 'dark', label: '深色', desc: '' },
  { id: 'system', label: '跟随系统', desc: '' },
]

export const DEFAULT_APPEARANCE: AppearanceConfig = {
  themeId: 'professional',
  colorMode: 'light',
  avatarId: 'amo',
  avatarEnabled: false,
  motionEnabled: true,
}

function isSkin(value: unknown): value is SkinId {
  return value === 'whale' || value === 'professional'
}

function isColorMode(value: unknown): value is ColorMode {
  return value === 'light' || value === 'dark' || value === 'system'
}

/** 解析并夹紧一份外观配置；未知字段/脏值一律回落到默认值。 */
export function normalizeAppearance(raw: unknown): AppearanceConfig {
  const base = { ...DEFAULT_APPEARANCE }
  if (!raw || typeof raw !== 'object') return base
  const value = raw as Partial<Record<keyof AppearanceConfig, unknown>>
  if (isSkin(value.themeId)) base.themeId = value.themeId
  if (isColorMode(value.colorMode)) base.colorMode = value.colorMode
  if (value.avatarId === 'amo') base.avatarId = value.avatarId
  if (typeof value.avatarEnabled === 'boolean') base.avatarEnabled = value.avatarEnabled
  if (typeof value.motionEnabled === 'boolean') base.motionEnabled = value.motionEnabled
  return base
}

function legacyAppearance(): Partial<AppearanceConfig> {
  try {
    if (localStorage.getItem(LEGACY_THEME_CHOSEN_KEY) !== '1') return {}
    const stored = localStorage.getItem(LEGACY_THEME_KEY)
    return stored === 'light' || stored === 'dark' ? { colorMode: stored } : {}
  } catch {
    return {}
  }
}

/**
 * 读取当前生效的外观配置。
 * 优先级：地址栏参数（`?skin=professional&theme=light&avatar=off`，截图/分享用）
 * > localStorage 里保存的用户选择 > 旧版 `ua.theme` 迁移 > 默认（专业工作台 + 浅色）。
 */
export function readAppearance(): AppearanceConfig {
  let stored: Partial<AppearanceConfig> = {}
  try {
    const raw = localStorage.getItem(APPEARANCE_KEY)
    if (raw) stored = normalizeAppearance(JSON.parse(raw))
  } catch {
    stored = {}
  }
  const merged: AppearanceConfig = {
    ...DEFAULT_APPEARANCE,
    ...legacyAppearance(),
    ...stored,
  }
  try {
    const params = new URLSearchParams(window.location.search)
    const theme = params.get('theme')
    if (theme === 'light' || theme === 'dark') merged.colorMode = theme
    const skin = params.get('skin')
    if (isSkin(skin)) merged.themeId = skin
    const avatar = params.get('avatar')
    if (avatar === 'off') merged.avatarEnabled = false
    if (avatar === 'on') merged.avatarEnabled = true
    const motion = params.get('motion')
    if (motion === 'off') merged.motionEnabled = false
    if (motion === 'on') merged.motionEnabled = true
  } catch {
    // 没有 window（单测/SSR）时忽略地址栏覆盖。
  }
  return merged
}

/** 持久化用户选择，并广播给同标签页的订阅者（其他标签页靠 storage 事件）。 */
export function writeAppearance(next: AppearanceConfig): void {
  try {
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify(next))
    // 同步旧键：外部脚本/老页面读 ua.theme 时也看得到当前明暗。
    if (next.colorMode !== 'system') {
      localStorage.setItem(LEGACY_THEME_KEY, next.colorMode)
      localStorage.setItem(LEGACY_THEME_CHOSEN_KEY, '1')
    }
  } catch {
    // 隐私模式下写不进去：本次会话内仍然生效。
  }
  window.dispatchEvent(new CustomEvent(APPEARANCE_EVENT, { detail: next }))
}

/** 把颜色模式解析成实际明暗；`system` 跟随操作系统。 */
export function resolveTheme(mode: ColorMode): ResolvedTheme {
  if (mode === 'light' || mode === 'dark') return mode
  try {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  } catch {
    return 'dark'
  }
}

/** 写到 `<html>`：样式只认这三个属性，组件不需要知道当前是什么皮肤。 */
export function applyAppearance(config: AppearanceConfig): ResolvedTheme {
  const resolved = resolveTheme(config.colorMode)
  const root = document.documentElement
  root.dataset.skin = config.themeId
  root.dataset.theme = resolved
  root.dataset.motion = config.motionEnabled ? 'on' : 'off'
  return resolved
}

/** 监听系统明暗变化（仅当当前使用「跟随系统」时调用方需要重解析）。 */
export function watchSystemTheme(onChange: () => void): () => void {
  try {
    const query = window.matchMedia('(prefers-color-scheme: dark)')
    query.addEventListener('change', onChange)
    return () => query.removeEventListener('change', onChange)
  } catch {
    return () => undefined
  }
}

export function isSkinId(value: unknown): value is SkinId {
  return isSkin(value)
}
