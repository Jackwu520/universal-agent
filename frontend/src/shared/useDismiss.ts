import { useEffect, type RefObject } from 'react'

export interface EscapeOptions {
  /** 监听宿主，默认 window。 */
  target?: 'window' | 'document'
  /** 捕获阶段监听，默认冒泡阶段。 */
  capture?: boolean
}

/** Escape 关闭；active 为 false 时不监听，条件（如 !busy、!inline）由调用方传入。 */
export function useEscape(
  active: boolean,
  handler: () => void,
  { target = 'window', capture = false }: EscapeOptions = {},
): void {
  useEffect(() => {
    if (!active) return
    const onKey: EventListener = (event) => {
      if ((event as KeyboardEvent).key === 'Escape') handler()
    }
    const host: EventTarget = target === 'document' ? document : window
    host.addEventListener('keydown', onKey, capture)
    return () => host.removeEventListener('keydown', onKey, capture)
  }, [active, handler, target, capture])
}

export interface ClickOutsideOptions {
  /** 监听宿主，默认 document。 */
  target?: 'window' | 'document'
  /** 事件名，默认 pointerdown（老调用点可指定 mousedown）。 */
  event?: 'mousedown' | 'pointerdown'
  /** 捕获阶段监听，默认冒泡阶段（Sidebar 需 true）。 */
  capture?: boolean
}

/** 点击 ref 之外的区域时触发 onOutside。 */
export function useClickOutside(
  ref: RefObject<Node | null>,
  active: boolean,
  onOutside: () => void,
  { target = 'document', event = 'pointerdown', capture = false }: ClickOutsideOptions = {},
): void {
  useEffect(() => {
    if (!active) return
    const onDown = (ev: Event) => {
      const node = ref.current
      if (node && node.contains(ev.target as Node | null)) return
      onOutside()
    }
    const host = target === 'window' ? window : document
    host.addEventListener(event, onDown, capture)
    return () => host.removeEventListener(event, onDown, capture)
  }, [ref, active, onOutside, target, event, capture])
}
