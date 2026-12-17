import { useEffect, useRef, useState } from 'react'

import type { Entity, HomeSnapshot } from '../lib/homeTypes'

/**
 * 会话内采样累积。
 *
 * 后端**没有历史数据存储**，所以这里记的只是"页面打开以来收到的快照值"，
 * 用它画曲线时必须在页面上写明来源——不能冒充历史数据。
 *
 * 采样累积放在容器里，曲线组件只负责画：同一份事实不重复记。
 * 温度、湿度各自可为空（有的传感器只上报其中一个），有哪个记哪个。
 */

export interface Sample {
  at: number
  temperature: number | null
  humidity: number | null
}

export const MAX_POINTS = 240 // 5s 一帧也够画 20 分钟；超过后丢最旧的。

export function useSamples(snapshot: HomeSnapshot | null): Sample[] {
  const [samples, setSamples] = useState<Sample[]>([])
  const lastRevision = useRef(-1)

  const sensor: Entity | undefined = snapshot?.entities.find((e) => e.type === 'sensor')

  useEffect(() => {
    if (!snapshot || snapshot.revision === lastRevision.current) return
    lastRevision.current = snapshot.revision
    if (
      sensor &&
      sensor.state.available &&
      (sensor.state.temperature != null || sensor.state.humidity != null)
    ) {
      const point: Sample = {
        at: Date.now(),
        temperature: sensor.state.temperature ?? null,
        humidity: sensor.state.humidity ?? null,
      }
      setSamples((prev) => [...prev, point].slice(-MAX_POINTS))
    }
  }, [snapshot, sensor])

  return samples
}
