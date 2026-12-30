import { useEffect, useRef } from 'react'
import { paintRobot, type RobotMood } from './paintRobot'
import './robot.css'

interface Props {
  mood: RobotMood
  className?: string
  paused?: boolean
  greeting?: boolean
  compact?: boolean
}

export function Robot({ mood, className, paused, greeting, compact }: Props) {
  const canvas = useRef<HTMLCanvasElement>(null)
  useEffect(() => {
    const el = canvas.current
    if (!el || typeof CanvasRenderingContext2D === 'undefined') return
    const ctx = el.getContext('2d')
    if (!ctx) return
    const media = matchMedia('(prefers-reduced-motion: reduce)')
    let frame = 0,
      last = 0,
      t = 0,
      x = 0,
      y = 0,
      targetX = 0,
      targetY = 0
    const point = (event: PointerEvent) => {
      const r = el.getBoundingClientRect()
      targetX = Math.tanh(
        (event.clientX - r.left - r.width / 2) / Math.max(100, r.width / 3),
      )
      targetY = Math.tanh(
        (event.clientY - r.top - r.height / 2) / Math.max(100, r.height / 3),
      )
    }
    const draw = (now: number) => {
      const still =
        paused ||
        media.matches ||
        document.documentElement.dataset.motion === 'off'
      if (!still && !document.hidden) frame = requestAnimationFrame(draw)
      if (last && now - last < (compact ? 85 : 30)) return
      if (!still && last) t += Math.min(0.12, (now - last) / 1000)
      last = now
      x += (targetX - x) * 0.17
      y += (targetY - y) * 0.17
      paintRobot(ctx, mood, t, x, y, greeting ? (still ? 0.6 : t) : 10)
    }
    const restart = () => {
      cancelAnimationFrame(frame)
      last = 0
      draw(performance.now())
    }
    const observer = new MutationObserver(restart)
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-motion'],
    })
    document.addEventListener('visibilitychange', restart)
    media.addEventListener('change', restart)
    if (!compact) window.addEventListener('pointermove', point)
    restart()
    return () => {
      cancelAnimationFrame(frame)
      observer.disconnect()
      media.removeEventListener('change', restart)
      document.removeEventListener('visibilitychange', restart)
      window.removeEventListener('pointermove', point)
    }
  }, [mood, paused, greeting, compact])
  const size = compact ? 120 : className ? 320 : 960
  return (
    <canvas
      aria-hidden="true"
      data-robot={mood}
      className={className}
      ref={canvas}
      width={size}
      height={size}
    />
  )
}
