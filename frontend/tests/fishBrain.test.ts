import { describe, expect, it, vi } from 'vitest'

import {
  ACTION_MS,
  AUTO_SPEECH_GAP_MS,
  BOWLS_TO_FULL,
  DIGEST_MS_PER_BOWL,
  FISH_ANCHOR_KEY,
  FISH_MODE_EVENT,
  FISH_MODE_KEY,
  HUNGRY_BOWL,
  IDLE_GAP_MS,
  LINE_COOLDOWN_MS,
  PET_PRESS_MS,
  actionLines,
  bellyPercent,
  fatOf,
  feedLines,
  hungryOf,
  isHeavy,
  nextIdleDelay,
  pickAction,
  readBelly,
  readFishAnchor,
  readFishMode,
  writeBelly,
  writeFishAnchor,
  writeFishMode,
} from '../src/avatar/fishBrain'

describe('饱腹与消化（吃一碗胖一成，随时间匀速缩回原体型）', () => {
  it('没吃过时饱腹为 0，体型 1 倍，且判定为饿', () => {
    expect(readBelly(1000)).toBe(0)
    expect(fatOf(0)).toBe(1)
    expect(hungryOf(0)).toBe(true)
    expect(bellyPercent(0)).toBe(0)
  })

  it('吃一碗胖 0.1 倍，吃满 20 碗是 3 倍大（有上限）', () => {
    expect(fatOf(1)).toBeCloseTo(1.1)
    expect(fatOf(10)).toBeCloseTo(2)
    expect(fatOf(BOWLS_TO_FULL)).toBeCloseTo(3)
    expect(fatOf(100)).toBeCloseTo(3)
    expect(fatOf(-5)).toBe(1)
    expect(isHeavy(fatOf(18))).toBe(true)
    expect(isHeavy(fatOf(1))).toBe(false)
  })

  it('按真实时间匀速消化：离线时间照扣', () => {
    const t0 = 1_000_000
    writeBelly(10, t0)
    expect(readBelly(t0)).toBeCloseTo(10)
    expect(readBelly(t0 + DIGEST_MS_PER_BOWL)).toBeCloseTo(9)
    expect(readBelly(t0 + 2 * DIGEST_MS_PER_BOWL)).toBeCloseTo(8)
    // 消化完不会变负
    expect(readBelly(t0 + 100 * DIGEST_MS_PER_BOWL)).toBe(0)
  })

  it('消化到空后判定为饿，饱腹百分比随体型线性变化', () => {
    expect(hungryOf(HUNGRY_BOWL)).toBe(true)
    expect(hungryOf(HUNGRY_BOWL + 0.01)).toBe(false)
    expect(bellyPercent(10)).toBe(50)
    expect(bellyPercent(BOWLS_TO_FULL)).toBe(100)
    expect(bellyPercent(999)).toBe(100)
  })

  it('旧版累计碗数（ua.fish.fed）平滑迁移到新键', () => {
    localStorage.setItem('ua.fish.fed', '5')
    expect(readBelly(5000)).toBe(5)
    const migrated = JSON.parse(localStorage.getItem('ua.fish.belly') ?? '{}') as { bowls: number }
    expect(migrated.bowls).toBe(5)
  })

  it('存储损坏时当作没吃过，不抛错', () => {
    localStorage.setItem('ua.fish.belly', 'not-json')
    expect(readBelly(1000)).toBe(0)
  })
})

describe('频率档位与吸附位置', () => {
  it('频率默认活泼，三档可读写，写入时广播事件', () => {
    expect(readFishMode()).toBe('lively')
    const listener = vi.fn()
    window.addEventListener(FISH_MODE_EVENT, listener)
    writeFishMode('quiet')
    expect(localStorage.getItem(FISH_MODE_KEY)).toBe('quiet')
    expect(readFishMode()).toBe('quiet')
    expect(listener).toHaveBeenCalledTimes(1)
    window.removeEventListener(FISH_MODE_EVENT, listener)
  })

  it('非法频率值回落到活泼', () => {
    localStorage.setItem(FISH_MODE_KEY, 'turbo')
    expect(readFishMode()).toBe('lively')
  })

  it('吸附位置默认左侧，三点可读写，非法值回落', () => {
    expect(readFishAnchor()).toBe('left')
    writeFishAnchor('corner')
    expect(localStorage.getItem(FISH_ANCHOR_KEY)).toBe('corner')
    expect(readFishAnchor()).toBe('corner')
    localStorage.setItem(FISH_ANCHOR_KEY, 'ceiling')
    expect(readFishAnchor()).toBe('left')
  })

  it('时间常量保持设计值（克制：冷却 45s / 自言自语 40s / 空闲 6s）', () => {
    expect(LINE_COOLDOWN_MS).toBe(45_000)
    expect(AUTO_SPEECH_GAP_MS).toBe(40_000)
    expect(IDLE_GAP_MS).toBe(6_000)
    expect(PET_PRESS_MS).toBe(620)
  })
})

describe('台词与自主动作', () => {
  it('喂饭台词按饱腹分四档', () => {
    expect(feedLines(0)[0]).toBe('啊呜！')
    expect(feedLines(5)[0]).toBe('再来一碗！')
    expect(feedLines(12)[0]).toBe('有点撑了…')
    expect(feedLines(BOWLS_TO_FULL)[0]).toBe('真的吃不下啦…')
  })

  it('只有部分动作带台词，其余只动不说', () => {
    expect(actionLines('beg')).toBeDefined()
    expect(actionLines('hum')).toBeDefined()
    expect(actionLines('hop')).toBeUndefined()
    expect(actionLines('spin')).toBeUndefined()
  })

  it('吃饱成 3 倍体型后只肯慢摇、叹气、看，满碗会打嗝', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.99)
    expect(pickAction('lively', fatOf(BOWLS_TO_FULL), BOWLS_TO_FULL)).toBe('burp')
    expect(pickAction('lively', fatOf(18), 18)).toBe('sigh')
    vi.restoreAllMocks()
  })

  it('安静档饿着只会轻轻讨饭，不自言自语', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.99)
    expect(pickAction('quiet', fatOf(0), 0)).toBe('beg')
    expect(pickAction('quiet', fatOf(5), 5)).toBe('sway')
    vi.restoreAllMocks()
  })

  it('活泼档饿了动作池偏向讨饭，饱了才会打嗝', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0)
    expect(pickAction('lively', fatOf(0), 0)).toBe('beg')
    expect(pickAction('lively', fatOf(5), 5)).toBe('look')
    vi.restoreAllMocks()
  })

  it('自主动作间隔在设定区间内，体型越大越慢', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0)
    const lively = nextIdleDelay('lively', 1)
    const quiet = nextIdleDelay('quiet', 1)
    const heavy = nextIdleDelay('lively', 3)
    vi.restoreAllMocks()
    expect(lively).toBeGreaterThanOrEqual(12_000)
    expect(lively).toBeLessThanOrEqual(35_000)
    expect(quiet).toBeGreaterThanOrEqual(40_000)
    expect(quiet).toBeLessThanOrEqual(90_000)
    expect(heavy).toBeGreaterThan(lively)
  })

  it('九种自主动作都有基准时长', () => {
    const kinds = ['look', 'stretch', 'hop', 'spin', 'hum', 'beg', 'burp', 'sway', 'sigh'] as const
    for (const kind of kinds) expect(ACTION_MS[kind]).toBeGreaterThan(0)
  })
})
