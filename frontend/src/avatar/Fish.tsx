import { useCallback, useEffect, useRef, useState } from 'react'
import type {
  CSSProperties,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
} from 'react'

import {
  ACTION_MS,
  AUTO_SPEECH_GAP_MS,
  BOWLS_TO_FULL,
  DRAG_THRESHOLD_PX,
  EVENT_LINES,
  FISH_MODE_EVENT,
  HUNGRY_BOWL,
  HUNGRY_LINES,
  IDLE_GAP_MS,
  LINE_COOLDOWN_MS,
  PET_LINES,
  PET_PRESS_MS,
  actionLines,
  bellyPercent,
  fatOf,
  feedLines,
  hungryOf,
  nextIdleDelay,
  pickAction,
  readBelly,
  readFishAnchor,
  readFishMode,
  writeBelly,
  writeFishAnchor,
  type FishActionKind,
  type FishAnchor,
  type FishMode,
} from './fishBrain'

/**
 * 案头鲸「阿墨」：趴在输入框上沿的鲸鱼娘（直接使用设定图里的原图）。
 *
 * 三层驱动（全在前端，不新增任何后端字段）：
 *   1. 事件反应：App 传入的 mood（思考 / 工具 / 等批准 / 出错 / 完成）→ 姿势 + 一句气泡；
 *   2. 空闲自主：空闲 12–35 秒（安静档 40–90 秒）抽一个小动作，偶尔自言自语；
 *   3. 用户互动：单击喂白米饭、拖动换位（输入框左右 / 屏幕右下）、长按摸头、
 *      双击翻开「阿墨的账本」看当前模型额度（账本也可从输入台底部的按钮打开）。
 *
 * 吃饱后不会一直那么大：饱腹量记在 localStorage 里（带时间戳），按真实时间匀速消化，
 * 离线时间照扣，体型一路缩回原来的 1 倍；消化到空就是饿了，活泼档会不时出声提醒，
 * 安静档只做个讨饭动作不出声，关闭档完全不打扰。
 *
 * 克制是底线：打字、弹窗、等批准、账本翻开、页面切到后台时不自主动、不弹气泡；
 * 同一句 45 秒内不重复；体型越胖动作越慢越小。
 */
export type FishBaseMood = 'idle' | 'streaming' | 'tool' | 'approval' | 'error' | 'done'

type ShownMood = FishBaseMood | 'typing' | 'sleep'

interface FishProps {
  mood: FishBaseMood
  /** 输入框里已经有字：鱼会歪头看你和你的光标，也不自言自语。 */
  typing?: boolean
  /** 出错时点鱼 = 把它扶正（由外层顺手清掉错误条）。 */
  onPoke?: () => void
  /** 账本翻开时把鱼的声音与自主动作都收住，别和浮卡抢地方。 */
  paused?: boolean
  /** 双击鱼：开关「阿墨的账本」。 */
  onQuota?: () => void
}

const ART_URL = '/whale-girl.png'
/** 安静这么久就打盹；键盘、鼠标、滚动任一动作都会叫醒它。 */
const SLEEP_AFTER_MS = 90_000
/** 饱腹量多久重算一次（体型匀速往回缩的刷新节奏）。 */
const BELLY_TICK_MS = 20_000
/** 饿了之后多久查一次、加载后多久第一次查、两次出声提醒至少隔多久。 */
const HUNGER_POLL_MS = 20_000
const HUNGER_FIRST_MS = 12_000
const HUNGER_REMIND_MS = 8 * 60_000

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value))
}

/** 设置或阅读器打断时不自主动：有浮层盖着就安静。 */
function overlayOpen(): boolean {
  return Boolean(document.querySelector('.backdrop, .dialog, .modal__box'))
}

/** 用户正把光标放在输入框里准备打字。 */
function composerEngaged(): boolean {
  const active = document.activeElement
  return Boolean(active && typeof active.closest === 'function' && active.closest('.composer__box'))
}

/** 打字机气泡：短句逐字出现，父组件负责按句长定时收起。 */
function BubbleText({ text }: { text: string }) {
  const [count, setCount] = useState(0)
  useEffect(() => {
    let n = 0
    const timer = window.setInterval(() => {
      n += 1
      setCount(n)
      if (n >= text.length) window.clearInterval(timer)
    }, 32)
    return () => window.clearInterval(timer)
  }, [text])
  return <>{text.slice(0, count)}</>
}

interface DragState {
  id: number
  startX: number
  startY: number
  active: boolean
}

export function Fish({ mood, typing = false, onPoke, paused = false, onQuota }: FishProps) {
  const [belly, setBelly] = useState(() => readBelly())
  const [eating, setEating] = useState(false)
  const [asleep, setAsleep] = useState(false)
  const [mode, setMode] = useState<FishMode>(readFishMode)
  const [anchor, setAnchor] = useState<FishAnchor>(readFishAnchor)
  const [bubble, setBubble] = useState<{ id: number; text: string } | null>(null)
  const [action, setAction] = useState<{ kind: FishActionKind; id: number } | null>(null)
  const [petting, setPetting] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [landing, setLanding] = useState(false)
  const [visible, setVisible] = useState(() => !document.hidden)

  const tiltRef = useRef<HTMLSpanElement>(null)
  const btnRef = useRef<HTMLButtonElement>(null)
  const eatTimer = useRef<number | null>(null)
  const sleepTimer = useRef<number | null>(null)
  const bubbleTimer = useRef<number | null>(null)
  const actionTimer = useRef<number | null>(null)
  const petTimer = useRef<number | null>(null)
  const landingTimer = useRef<number | null>(null)
  const pendingFeed = useRef<number | null>(null)
  const longPressTimer = useRef<number | null>(null)

  const dragRef = useRef<DragState | null>(null)
  const suppressClickRef = useRef(false)
  const activityRef = useRef(0)
  const bubbleSeqRef = useRef(0)
  const actionSeqRef = useRef(0)
  const lineMemoryRef = useRef<Map<string, number>>(new Map())
  const lastSpokenAtRef = useRef(0)
  const lastHungerAtRef = useRef(0)

  const fat = fatOf(belly)
  const slow = 1 + (fat - 1) * 0.42
  const amp = Math.max(0.25, 1 - (fat - 1) * 0.34)
  const hungry = hungryOf(belly)
  const percent = bellyPercent(belly)

  // 给计时器 / 事件监听读的最新值，避免闭包拿到旧 state。
  const modeRef = useRef(mode)
  const typingRef = useRef(typing)
  const moodRef = useRef(mood)
  const bellyRef = useRef(belly)
  const anchorRef = useRef(anchor)
  const slowRef = useRef(slow)
  const pausedRef = useRef(paused)

  useEffect(() => {
    modeRef.current = mode
  }, [mode])
  useEffect(() => {
    typingRef.current = typing
  }, [typing])
  useEffect(() => {
    moodRef.current = mood
  }, [mood])
  useEffect(() => {
    bellyRef.current = belly
  }, [belly])
  useEffect(() => {
    anchorRef.current = anchor
  }, [anchor])
  useEffect(() => {
    slowRef.current = slow
  }, [slow])
  useEffect(() => {
    pausedRef.current = paused
  }, [paused])

  // 重排打盹计时器（不碰状态，挂载时也能安全调用）。
  const arm = useCallback(() => {
    if (sleepTimer.current !== null) window.clearTimeout(sleepTimer.current)
    sleepTimer.current = window.setTimeout(() => setAsleep(true), SLEEP_AFTER_MS)
  }, [])

  const wake = useCallback(() => {
    activityRef.current = Date.now()
    setAsleep(false)
    arm()
  }, [arm])

  // 任何键鼠、触摸、滚动、聚焦都算“有人在”；人在，鱼就不打盹，也不自说自话。
  useEffect(() => {
    activityRef.current = Date.now()
    arm()
    const events: (keyof WindowEventMap)[] = ['pointermove', 'pointerdown', 'keydown', 'wheel', 'focusin']
    for (const name of events) window.addEventListener(name, wake, { passive: true })
    // 状态切换（思考 / 等批准…）也算有人来了：由 mood 副作用派发，不当场 setState。
    window.addEventListener('ua:fish-wake', wake)
    return () => {
      for (const name of events) window.removeEventListener(name, wake)
      window.removeEventListener('ua:fish-wake', wake)
      if (sleepTimer.current !== null) window.clearTimeout(sleepTimer.current)
    }
  }, [arm, wake])

  // 清理所有一次性计时器。
  useEffect(() => {
    return () => {
      for (const timer of [eatTimer, bubbleTimer, actionTimer, petTimer, landingTimer, pendingFeed, longPressTimer]) {
        if (timer.current !== null) window.clearTimeout(timer.current)
      }
    }
  }, [])

  // 页面切到后台：暂停自主计时；回到前台重新计时并重算饱腹量（离线这段时间也照常消化）。
  useEffect(() => {
    const onVisibility = () => {
      setVisible(!document.hidden)
      setBelly(readBelly())
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [])

  // 匀速消化：每隔一会儿按真实时间重算一次饱腹碗数，体型跟着一点点缩回 1 倍。
  useEffect(() => {
    const timer = window.setInterval(() => setBelly(readBelly()), BELLY_TICK_MS)
    return () => window.clearInterval(timer)
  }, [])

  // 设置里切频率：同一页内靠自定义事件、其他标签页靠 storage。
  useEffect(() => {
    const sync = () => {
      const next = readFishMode()
      setMode(next)
      if (next === 'off') {
        if (bubbleTimer.current !== null) {
          window.clearTimeout(bubbleTimer.current)
          bubbleTimer.current = null
        }
        setBubble(null)
      }
    }
    window.addEventListener(FISH_MODE_EVENT, sync)
    window.addEventListener('storage', sync)
    return () => {
      window.removeEventListener(FISH_MODE_EVENT, sync)
      window.removeEventListener('storage', sync)
    }
  }, [])

  const chooseLine = useCallback((pool: readonly string[], now = Date.now()) => {
    const fresh = pool.filter((line) => now - (lineMemoryRef.current.get(line) ?? 0) >= LINE_COOLDOWN_MS)
    const list = fresh.length > 0 ? fresh : pool
    return list[Math.floor(Math.random() * list.length)]
  }, [])

  /**
   * 说一句话。interactive = 用户刚做了动作（喂饭 / 摸头），
   * 这时即使输入框里还有字也回应；其余台词在打字时一律闭嘴。
   * 返回是否真的说出口——饿了提醒靠它判断要不要等下一轮再试。
   */
  const speak = useCallback(
    (text: string, opts: { interactive?: boolean } = {}): boolean => {
      if (modeRef.current === 'off') return false
      if (pausedRef.current) return false
      if (document.hidden || overlayOpen()) return false
      if (!opts.interactive && typingRef.current) return false
      const now = Date.now()
      const lastSame = lineMemoryRef.current.get(text) ?? 0
      if (now - lastSame < LINE_COOLDOWN_MS) return false
      lineMemoryRef.current.set(text, now)
      lastSpokenAtRef.current = now
      bubbleSeqRef.current += 1
      setBubble({ id: bubbleSeqRef.current, text })
      if (bubbleTimer.current !== null) window.clearTimeout(bubbleTimer.current)
      // 打字机 32ms/字 + 停留 2.2s 起，长句最多约 4 秒。
      const lifetime = text.length * 32 + 2200 + text.length * 100
      bubbleTimer.current = window.setTimeout(() => {
        bubbleTimer.current = null
        setBubble(null)
      }, lifetime)
      return true
    },
    [],
  )

  const act = useCallback((kind: FishActionKind) => {
    actionSeqRef.current += 1
    setAction({ kind, id: actionSeqRef.current })
    if (actionTimer.current !== null) window.clearTimeout(actionTimer.current)
    actionTimer.current = window.setTimeout(() => {
      actionTimer.current = null
      setAction(null)
    }, ACTION_MS[kind] * slowRef.current * 1000 + 80)
  }, [])

  // —— 空闲自主：只在自己 mood === idle、不在打字/打盹/拖动/弹窗/账本/后台时跑 ——
  useEffect(() => {
    if (mode === 'off' || mood !== 'idle' || typing || asleep || dragging || paused || !visible) return
    let cancelled = false
    let timer = 0

    const tick = () => {
      if (cancelled) return
      if (document.hidden || modeRef.current === 'off') return
      if (overlayOpen()) {
        schedule(5000)
        return
      }
      if (composerEngaged()) {
        schedule(4000)
        return
      }
      const now = Date.now()
      const idleFor = now - activityRef.current
      if (idleFor < IDLE_GAP_MS) {
        schedule(IDLE_GAP_MS - idleFor + 500)
        return
      }
      const fatNow = fatOf(bellyRef.current)
      const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
      const kind = pickAction(modeRef.current, fatNow, bellyRef.current)
      const lines = actionLines(kind)
      if (!reduced) act(kind)
      if (modeRef.current === 'lively' && lines) {
        if (!reduced) {
          const sinceSpeak = now - lastSpokenAtRef.current
          const ready = kind === 'beg' ? sinceSpeak >= 20_000 : sinceSpeak >= AUTO_SPEECH_GAP_MS
          const chance = kind === 'beg' || kind === 'burp' ? 1 : 0.55
          if (ready && Math.random() < chance) speak(chooseLine(lines, now))
        } else if (now - lastSpokenAtRef.current >= AUTO_SPEECH_GAP_MS && Math.random() < 0.4) {
          // 减少动态效果时不做位移，只偶尔配一句台词。
          speak(chooseLine(lines, now))
        }
      }
      schedule(nextIdleDelay(modeRef.current, fatNow))
    }

    const schedule = (ms: number) => {
      window.clearTimeout(timer)
      timer = window.setTimeout(tick, ms)
    }

    schedule(nextIdleDelay(mode, fat))
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [mode, mood, typing, asleep, dragging, paused, visible, belly, fat, speak, chooseLine, act])

  // —— 饥饿提醒：消化到空就饿了，活泼档隔一阵轻声提醒；安静档交给 pickAction 的讨饭动作 ——
  useEffect(() => {
    if (mode !== 'lively' || mood !== 'idle' || typing || asleep || dragging || paused || !visible) return
    let cancelled = false
    let timer = 0

    const schedule = (ms: number) => {
      window.clearTimeout(timer)
      timer = window.setTimeout(check, ms)
    }

    const check = () => {
      if (cancelled) return
      if (document.hidden) return
      const now = Date.now()
      if (readBelly(now) > HUNGRY_BOWL) {
        schedule(HUNGER_POLL_MS)
        return
      }
      const idleFor = now - activityRef.current
      // 跟空闲动作同一套克制：人在忙、光标在输入框里、有浮层盖着，都等一等再说。
      if (idleFor < IDLE_GAP_MS || overlayOpen() || composerEngaged()) {
        schedule(Math.max(HUNGER_POLL_MS, IDLE_GAP_MS - idleFor + 500))
        return
      }
      if (now - lastHungerAtRef.current >= HUNGER_REMIND_MS) {
        if (speak(chooseLine(HUNGRY_LINES, now))) lastHungerAtRef.current = now
      }
      schedule(HUNGER_POLL_MS)
    }

    schedule(HUNGER_FIRST_MS)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [mode, mood, typing, asleep, dragging, paused, visible, speak, chooseLine])

  // 事件反应：状态切换时说一句（思考 / 工具只在活泼档说；批准、出错、完成两档都说）。
  const prevMoodRef = useRef(mood)
  useEffect(() => {
    const prev = prevMoodRef.current
    prevMoodRef.current = mood
    if (mood !== 'idle') window.dispatchEvent(new Event('ua:fish-wake'))
    if (prev === mood || mode === 'off') return
    if (mood === 'streaming') {
      if (mode === 'lively') speak(chooseLine(EVENT_LINES.streaming))
    } else if (mood === 'tool') {
      if (mode === 'lively') speak(chooseLine(EVENT_LINES.tool))
    } else if (mood === 'approval') {
      speak(chooseLine(EVENT_LINES.approval))
    } else if (mood === 'error') {
      speak(chooseLine(EVENT_LINES.error))
    } else if (mood === 'done') {
      speak(chooseLine(EVENT_LINES.done))
    }
  }, [mood, mode, speak, chooseLine])

  const feed = useCallback(() => {
    if (moodRef.current === 'error') {
      onPoke?.()
      return
    }
    const now = Date.now()
    // 以"此刻还剩多少饱腹"为基准加一碗：存下的是绝对碗数 + 时间戳，离线也照常消化。
    const current = readBelly(now)
    const next = Math.min(BOWLS_TO_FULL, current + 1)
    writeBelly(next, now)
    bellyRef.current = next
    setBelly(next)
    lastHungerAtRef.current = 0
    setEating(true)
    if (eatTimer.current !== null) window.clearTimeout(eatTimer.current)
    eatTimer.current = window.setTimeout(() => {
      eatTimer.current = null
      setEating(false)
    }, 680)
    speak(chooseLine(feedLines(next)), { interactive: true })
  }, [chooseLine, onPoke, speak])

  const pet = useCallback(() => {
    if (moodRef.current === 'error') return
    setPetting(true)
    if (petTimer.current !== null) window.clearTimeout(petTimer.current)
    petTimer.current = window.setTimeout(() => {
      petTimer.current = null
      setPetting(false)
    }, 720)
    speak(chooseLine(PET_LINES), { interactive: true })
  }, [chooseLine, speak])

  const bounce = useCallback(() => {
    setLanding(true)
    if (landingTimer.current !== null) window.clearTimeout(landingTimer.current)
    landingTimer.current = window.setTimeout(() => {
      landingTimer.current = null
      setLanding(false)
    }, 460)
  }, [])

  // —— 指针：单击喂饭（延迟 230ms 以区分双击）、双击翻账本、长按摸头、拖动换位 ——
  const clearLongPress = () => {
    if (longPressTimer.current !== null) {
      window.clearTimeout(longPressTimer.current)
      longPressTimer.current = null
    }
  }

  const clearDragStyle = () => {
    const btn = btnRef.current
    if (!btn) return
    btn.style.removeProperty('--fish-drag-x')
    btn.style.removeProperty('--fish-drag-y')
  }

  const onPointerDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return
    suppressClickRef.current = false
    dragRef.current = {
      id: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      active: false,
    }
    try {
      event.currentTarget.setPointerCapture(event.pointerId)
    } catch {
      /* 某些旧浏览器不支持捕获：拖出按钮外会中断，点击照常 */
    }
    clearLongPress()
    longPressTimer.current = window.setTimeout(() => {
      longPressTimer.current = null
      if (dragRef.current?.active) return
      dragRef.current = null
      suppressClickRef.current = true
      pet()
    }, PET_PRESS_MS)
  }

  const onPointerMove = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const drag = dragRef.current
    if (!drag || drag.id !== event.pointerId) return
    const dx = event.clientX - drag.startX
    const dy = event.clientY - drag.startY
    if (!drag.active) {
      if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return
      drag.active = true
      clearLongPress()
      setAsleep(false)
      if (actionTimer.current !== null) {
        window.clearTimeout(actionTimer.current)
        actionTimer.current = null
      }
      setAction(null)
      setDragging(true)
    }
    const btn = btnRef.current
    if (btn) {
      btn.style.setProperty('--fish-drag-x', `${dx}px`)
      btn.style.setProperty('--fish-drag-y', `${dy}px`)
    }
  }

  const finishPointer = (event: ReactPointerEvent<HTMLButtonElement>, cancelled: boolean) => {
    clearLongPress()
    const drag = dragRef.current
    dragRef.current = null
    if (!drag) return
    try {
      event.currentTarget.releasePointerCapture(event.pointerId)
    } catch {
      /* 捕获已释放 */
    }
    if (!drag.active) return
    suppressClickRef.current = true
    clearDragStyle()
    setDragging(false)
    if (cancelled) return

    const box = document.querySelector('.composer__box')?.getBoundingClientRect()
    const left = box?.left ?? 40
    const right = box?.right ?? window.innerWidth - 40
    const top = box?.top ?? window.innerHeight - 140
    const targets: Array<{ anchor: FishAnchor; x: number; y: number }> = [
      { anchor: 'left', x: left + 46, y: top - 18 },
      { anchor: 'right', x: right - 46, y: top - 18 },
      { anchor: 'corner', x: window.innerWidth - 62, y: window.innerHeight - 66 },
    ]
    let next = targets[0].anchor
    let best = Infinity
    for (const target of targets) {
      const dist = (target.x - event.clientX) ** 2 + (target.y - event.clientY) ** 2
      if (dist < best) {
        best = dist
        next = target.anchor
      }
    }
    if (next !== anchorRef.current) {
      anchorRef.current = next
      setAnchor(next)
      writeFishAnchor(next)
    }
    setLanding(false)
    window.setTimeout(bounce, 20)
  }

  const onClick = (event: ReactMouseEvent<HTMLButtonElement>) => {
    if (suppressClickRef.current) {
      suppressClickRef.current = false
      return
    }
    if (moodRef.current === 'error') {
      onPoke?.()
      return
    }
    if (event.detail >= 2) return
    if (event.detail === 0) {
      feed()
      return
    }
    if (pendingFeed.current !== null) window.clearTimeout(pendingFeed.current)
    pendingFeed.current = window.setTimeout(() => {
      pendingFeed.current = null
      feed()
    }, 230)
  }

  const onDoubleClick = () => {
    if (pendingFeed.current !== null) {
      window.clearTimeout(pendingFeed.current)
      pendingFeed.current = null
    }
    if (moodRef.current === 'error') return
    onQuota?.()
  }

  const shown: ShownMood = mood !== 'idle' ? mood : typing ? 'typing' : asleep ? 'sleep' : 'idle'

  // 身子跟着指针微微歪一点：像在探头看你和你的光标。
  const followPointer = (event: ReactMouseEvent<HTMLDivElement>) => {
    const tilt = tiltRef.current
    if (!tilt || dragging || shown === 'error' || shown === 'sleep') return
    const rect = tilt.getBoundingClientRect()
    const dx = clamp((event.clientX - (rect.left + rect.width * 0.5)) / 90, -1, 1)
    tilt.style.transform = `rotate(${(dx * 5).toFixed(2)}deg) translateX(${(dx * 2).toFixed(2)}px)`
  }

  const restTilt = () => {
    if (tiltRef.current) tiltRef.current.style.transform = 'none'
  }

  const isError = shown === 'error'
  const rootStyle = {
    '--fish-fat': fat.toFixed(3),
    '--fish-amp': amp.toFixed(3),
    '--fish-slow': slow.toFixed(2),
  } as CSSProperties

  const classes = [
    'fish',
    `fish--${shown}`,
    `fish--anchor-${anchor}`,
    eating ? 'is-eating' : '',
    petting ? 'is-petting' : '',
    dragging ? 'is-dragging' : '',
    landing ? 'is-landing' : '',
    action ? `fish--act-${action.kind}` : '',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div
      className={classes}
      style={rootStyle}
      data-anchor={anchor}
      data-action={action?.kind ?? ''}
      data-belly={belly.toFixed(2)}
      data-hungry={hungry ? '1' : '0'}
      onMouseMove={followPointer}
      onMouseLeave={restTilt}
    >
      <button
        ref={btnRef}
        type="button"
        className="fish__btn"
        onClick={onClick}
        onDoubleClick={onDoubleClick}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={(event) => finishPointer(event, false)}
        onPointerCancel={(event) => finishPointer(event, true)}
        aria-label={isError ? '把阿墨扶正' : `喂阿墨一口白米饭（饱腹 ${percent}%）`}
        title={
          isError
            ? '点一下把它扶正'
            : `点一下喂白米饭 · 双击看模型额度 · 长按摸摸头 · 可拖动 · 饱腹 ${percent}% · 体型 ×${fat.toFixed(1)}${hungry ? ' · 饿了' : ''}`
        }
      >
        <span className="fish__grow" style={{ transform: `scale(${fat.toFixed(3)})` }}>
          <span className="fish__bubbles" aria-hidden="true">
            <span className="fish__bub" />
            <span className="fish__bub" />
            <span className="fish__bub" />
            <span className="fish__bub" />
          </span>
          <span className="fish__seal" aria-hidden="true">
            批
          </span>
          <span className="fish__busy" aria-hidden="true" />
          <span className="fish__zzz" aria-hidden="true">
            z z
          </span>
          {eating && <span key={belly.toFixed(2)} className="fish__pellet" aria-hidden="true" />}
          {petting && (
            <span className="fish__hearts" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
          )}
          <span className="fish__bob">
            <span ref={tiltRef} className="fish__tilt">
              <img
                className="fish__img"
                src={ART_URL}
                alt=""
                aria-hidden="true"
                draggable={false}
              />
            </span>
          </span>
        </span>
      </button>

      {bubble && !paused && (
        <span key={bubble.id} className="fish__bubble" aria-hidden="true">
          <BubbleText text={bubble.text} />
        </span>
      )}

      {dragging && (
        <span className="fish__docks" aria-hidden="true">
          <i className="fish__dock fish__dock--left" />
          <i className="fish__dock fish__dock--right" />
          <i className="fish__dock fish__dock--corner" />
        </span>
      )}
    </div>
  )
}
