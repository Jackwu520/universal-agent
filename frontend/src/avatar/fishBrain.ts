/**
 * 案头鲸「阿墨」的行为大脑：台词池、自主小动作、频率三档、吸附位置。
 *
 * 纯前端的东西，全部记在本机 localStorage；不新增任何后端字段。
 * 事件来源只有两处：
 *   1. App.tsx 传下来的 mood（思考 / 工具 / 等批准 / 出错 / 完成）；
 *   2. Fish.tsx 自己的计时器与指针事件（空闲、拖动、长按、双击、喂饭）。
 */

export type FishMode = 'lively' | 'quiet' | 'off'
export type FishAnchor = 'left' | 'right' | 'corner'
export type FishActionKind =
  | 'look'
  | 'stretch'
  | 'hop'
  | 'spin'
  | 'hum'
  | 'beg'
  | 'burp'
  | 'sway'
  | 'sigh'

export const FISH_MODE_KEY = 'ua.fish.mode'
export const FISH_ANCHOR_KEY = 'ua.fish.anchor'
/** 设置 › 外观里改频率时广播，鱼不用刷新页面就能换档。 */
export const FISH_MODE_EVENT = 'ua:fish-mode'

// —— 饱腹：吃一碗胖一成（上限三倍大），之后随真实时间匀速消化回原体型 ——
// 旧版本只存了「累计吃了几碗」且不会消化；新键记 { bowls, at }，离线时间也照扣。
const BELLY_KEY = 'ua.fish.belly'
const LEGACY_FED_KEY = 'ua.fish.fed'
export const BOWLS_TO_FULL = 20
export const FAT_PER_BOWL = 0.1
/** 消化一碗白米饭要多久：3 分钟一碗，吃满 20 碗（三倍大）约 1 小时回到原体型。 */
export const DIGEST_MS_PER_BOWL = 3 * 60_000
/** 饱腹量低于这个值就算饿了（消化的尾巴上留一点余量）。 */
export const HUNGRY_BOWL = 0.04

const clampBelly = (bowls: number): number =>
  Math.max(0, Math.min(BOWLS_TO_FULL, Number.isFinite(bowls) ? bowls : 0))

/** 读当前饱腹碗数（含离线时间的匀速消化）；旧版累计碗数在这里平滑迁移。 */
export function readBelly(now: number = Date.now()): number {
  try {
    const raw = window.localStorage.getItem(BELLY_KEY)
    if (raw) {
      const saved = JSON.parse(raw) as { bowls?: unknown; at?: unknown }
      const bowls = Number(saved.bowls)
      const at = Number(saved.at)
      if (Number.isFinite(bowls) && Number.isFinite(at)) {
        return clampBelly(bowls - Math.max(0, now - at) / DIGEST_MS_PER_BOWL)
      }
      return 0
    }
    const legacy = Number(window.localStorage.getItem(LEGACY_FED_KEY))
    if (Number.isFinite(legacy) && legacy > 0) {
      const bowls = clampBelly(Math.floor(legacy))
      writeBelly(bowls, now)
      return bowls
    }
  } catch {
    /* 隐私模式读不了 localStorage：当作还没吃过，这次会话里照样能喂 */
  }
  return 0
}

export function writeBelly(bowls: number, at: number = Date.now()) {
  try {
    window.localStorage.setItem(BELLY_KEY, JSON.stringify({ bowls: clampBelly(bowls), at }))
  } catch {
    /* 写不进去只是刷新后忘掉这一碗 */
  }
}

export function fatOf(bowls: number): number {
  return 1 + clampBelly(bowls) * FAT_PER_BOWL
}

export function hungryOf(bowls: number): boolean {
  return bowls <= HUNGRY_BOWL
}

export function bellyPercent(bowls: number): number {
  return Math.round((clampBelly(bowls) / BOWLS_TO_FULL) * 100)
}

export const FISH_MODE_OPTIONS: ReadonlyArray<{
  value: FishMode
  label: string
  desc: string
}> = [
  { value: 'lively', label: '活泼', desc: '会说句话，时不时自己做小动作' },
  { value: 'quiet', label: '安静', desc: '动作轻且少，不主动自言自语' },
  { value: 'off', label: '关闭', desc: '不自主动作，也不弹气泡' },
]

export function readFishMode(): FishMode {
  try {
    const raw = window.localStorage.getItem(FISH_MODE_KEY)
    if (raw === 'lively' || raw === 'quiet' || raw === 'off') return raw
  } catch {
    /* 隐私模式写不了 localStorage：按默认活泼 */
  }
  return 'lively'
}

export function writeFishMode(mode: FishMode) {
  try {
    window.localStorage.setItem(FISH_MODE_KEY, mode)
  } catch {
    /* 内存里的 state 已经切了，这次会话照常生效 */
  }
  window.dispatchEvent(new CustomEvent(FISH_MODE_EVENT, { detail: mode }))
}

export function readFishAnchor(): FishAnchor {
  try {
    const raw = window.localStorage.getItem(FISH_ANCHOR_KEY)
    if (raw === 'left' || raw === 'right' || raw === 'corner') return raw
  } catch {
    /* 同上 */
  }
  return 'left'
}

export function writeFishAnchor(anchor: FishAnchor) {
  try {
    window.localStorage.setItem(FISH_ANCHOR_KEY, anchor)
  } catch {
    /* 同上 */
  }
}

/** 同一句至少隔这么久才允许再说（毫秒）。 */
export const LINE_COOLDOWN_MS = 45_000
/** 两次主动自言自语之间至少隔这么久。 */
export const AUTO_SPEECH_GAP_MS = 40_000
/** 最近一次键鼠操作之后，安静这么久才算「空闲」，才允许自主动作。 */
export const IDLE_GAP_MS = 6_000
/** 长按多久算「摸摸头」。 */
export const PET_PRESS_MS = 620
/** 拖动超过多少像素才算拖，而不是点。 */
export const DRAG_THRESHOLD_PX = 8

export const EVENT_LINES: Record<
  'streaming' | 'tool' | 'approval' | 'error' | 'done',
  readonly string[]
> = {
  streaming: ['让我想想…', '翻翻资料…', '嗯…我在看', '快了快了'],
  tool: ['正在动手…', '查一下…', '让我试试'],
  approval: ['这一步等你点头', '等你批准一下'],
  error: ['哎呀，翻肚皮了', '出错了…点我扶正'],
  done: ['好了，你看看？', '搞定！', '干完啦'],
}

export const PET_LINES: readonly string[] = ['嘿嘿…', '再摸摸…', '舒服～']

/** 消化到空、饿着肚子时的提醒（活泼档会主动说；安静档只做讨饭动作不出声）。 */
export const HUNGRY_LINES: readonly string[] = ['肚子饿扁了…喂我一口嘛', '咕噜咕噜…我饿了', '饿得没力气了…']

/** 按当前饱腹碗数分四档：越吃越撑。 */
export function feedLines(bowls: number): readonly string[] {
  if (bowls >= BOWLS_TO_FULL) return ['真的吃不下啦…', '已经三倍大啦', '走不动了…']
  if (bowls >= 12) return ['有点撑了…', '慢点喂嘛', '嗝…']
  if (bowls >= 5) return ['再来一碗！', '还饿…', '好吃！']
  return ['啊呜！', '好香！', '嚼嚼…']
}

/** 自主小动作时可能顺带说的话；没有池子的动作就只动不说。 */
export function actionLines(kind: FishActionKind): readonly string[] | undefined {
  switch (kind) {
    case 'beg':
      return ['有点饿了…', '喂我一口白米饭嘛', '肚子咕咕叫…']
    case 'hum':
      return ['哼～哼～', '今天也要加油呀']
    case 'look':
      return ['嗯…', '（发呆中）', '今天天气不错嘛']
    case 'sigh':
      return ['吃太饱了…', '好沉…', '唉…动不了了']
    case 'burp':
      return ['嗝…', '嗝～']
    default:
      return undefined
  }
}

/** 每个小动作的基准时长（毫秒），实际还会乘上体型带来的慢速系数。 */
export const ACTION_MS: Record<FishActionKind, number> = {
  look: 1800,
  stretch: 1500,
  hop: 900,
  spin: 1100,
  hum: 1900,
  beg: 1400,
  burp: 900,
  sway: 2600,
  sigh: 2000,
}

/** 3 倍体型（吃满 20 碗）以上：只肯慢摇、叹气、打嗝，跳不动也转不动。 */
export function isHeavy(fat: number): boolean {
  return fat >= 2.8
}

export function pickAction(mode: FishMode, fat: number, bowls: number): FishActionKind {
  const heavy = isHeavy(fat)
  if (heavy) {
    const pool: FishActionKind[] = ['sway', 'sway', 'sigh', 'look']
    if (bowls >= BOWLS_TO_FULL) pool.push('burp')
    else pool.push('sigh')
    return pool[Math.floor(Math.random() * pool.length)]
  }
  if (mode === 'quiet') {
    const pool: FishActionKind[] = ['look', 'stretch', 'hum', 'sway']
    // 安静档不主动说话，但饿了会轻轻做个讨饭动作。
    if (hungryOf(bowls)) pool.push('beg')
    return pool[Math.floor(Math.random() * pool.length)]
  }
  const pool: FishActionKind[] = hungryOf(bowls)
    ? ['beg', 'beg', 'beg', 'look', 'stretch']
    : ['look', 'look', 'stretch', 'hop', 'hop', 'spin', 'hum', 'beg']
  if (bowls >= BOWLS_TO_FULL) pool.push('burp')
  return pool[Math.floor(Math.random() * pool.length)]
}

export function nextIdleDelay(mode: FishMode, fat: number): number {
  const base = mode === 'quiet' ? 40_000 + Math.random() * 50_000 : 12_000 + Math.random() * 23_000
  return Math.round(base * (isHeavy(fat) ? 1.2 : 1))
}
