import { useEffect, useRef, useState } from 'react'

import { ApiError, homeApi } from '../lib/homeApi'
import type { Entity, HomeActionName } from '../lib/homeTypes'
import { formatTime } from './Dashboard'

/** 设备详情：完整状态 + 按类型展示的控制区。
 *
 * 控制语义：POST 后显示的是**设备回报**（action 响应里的 entity / 快照更新），
 * 不是乐观回显。失败按 HTTP 状态分类提示：504=设备没回应、502=到不了、409=命令被拒。
 */

interface Props {
  entity: Entity
  updatedAt: number | null
  onClose: () => void
}

export function DeviceDetail({ entity, updatedAt, onClose }: Props) {
  return (
    <div className="modal" role="dialog" aria-modal="true" onClick={onClose}>
      <div className="modal__box" onClick={(e) => e.stopPropagation()}>
        <header className="modal__head">
          <h3>
            {entity.name}
            <span className="mono small muted"> {entity.entity_id}</span>
          </h3>
          <button type="button" className="icon-btn" onClick={onClose} title="关闭">
            ✕
          </button>
        </header>

        <dl className="props">
          <Prop label="设备类型" value={entity.type} mono />
          <Prop label="房间" value={entity.metadata.room ?? '—'} />
          <Prop label="来源" value={entity.metadata.source ?? '—'} />
          <Prop label="连接状态" value={entity.state.available ? '在线' : '离线'} />
          <Prop label="最近状态更新" value={formatTime(updatedAt)} />
        </dl>

        <pre className="mono detail-raw">{JSON.stringify(entity.state, null, 2)}</pre>

        {entity.type === 'light' && <LightControls entity={entity} />}
        {entity.type === 'sensor' && <SensorReadonly entity={entity} />}
        {entity.type !== 'light' && entity.type !== 'sensor' && (
          <p className="muted small">该类型暂无控制界面（只读展示）。</p>
        )}
      </div>
    </div>
  )
}

function LightControls({ entity }: { entity: Entity }) {
  const [brightness, setBrightness] = useState<number>(entity.state.brightness ?? 0)
  const [pending, setPending] = useState<HomeActionName | null>(null)
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null)
  const timerRef = useRef<number | null>(null)

  // 设备回报后同步滑块：除非用户正在拖动（pending 非空）。
  useEffect(() => {
    if (pending === null && entity.state.brightness != null) {
      setBrightness(entity.state.brightness)
    }
  }, [entity.state.brightness, pending])

  useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current)
    },
    [],
  )

  const send = async (action: HomeActionName, parameters: Record<string, unknown> = {}) => {
    setPending(action)
    setFeedback(null)
    try {
      const result = await homeApi.action(entity.entity_id, action, parameters)
      const state = result.entity.state
      const detail =
        action === 'set_brightness'
          ? `设备回报亮度 ${state.brightness}%`
          : `设备回报电源 ${state.power === 'on' ? '开启' : '关闭'}`
      setFeedback({ ok: true, text: `已执行 · ${detail}` })
    } catch (err) {
      setFeedback({ ok: false, text: explain(err) })
    } finally {
      setPending(null)
    }
  }

  const onSlider = (value: number) => {
    setBrightness(value)
    if (timerRef.current !== null) window.clearTimeout(timerRef.current)
    timerRef.current = window.setTimeout(() => {
      void send('set_brightness', { brightness: value })
    }, 350)
  }

  const isOn = entity.state.power === 'on'

  return (
    <div className="controls">
      <h4 className="card__title">控制</h4>
      <div className="controls__row">
        <button
          type="button"
          className={`btn ${isOn ? '' : 'btn--primary'}`}
          disabled={pending !== null || !entity.state.available}
          onClick={() => void send('turn_on')}
        >
          开灯
        </button>
        <button
          type="button"
          className={`btn ${isOn ? 'btn--primary' : ''}`}
          disabled={pending !== null || !entity.state.available}
          onClick={() => void send('turn_off')}
        >
          关灯
        </button>
      </div>
      <div className="controls__row controls__row--slider">
        <span className="small muted">亮度</span>
        <input
          type="range"
          min={0}
          max={100}
          value={brightness}
          disabled={!entity.state.available}
          onChange={(e) => onSlider(Number(e.target.value))}
        />
        <b className="mono">{brightness}%</b>
      </div>
      {feedback && (
        <p className={`feedback ${feedback.ok ? 'feedback--ok' : 'feedback--bad'}`}>
          {feedback.text}
        </p>
      )}
      {!entity.state.available && (
        <p className="muted small">设备离线：按钮已禁用，控制命令不会发往离线设备。</p>
      )}
    </div>
  )
}

function SensorReadonly({ entity }: { entity: Entity }) {
  const { temperature, humidity, available } = entity.state
  return (
    <div className="controls">
      <h4 className="card__title">读数（只读）</h4>
      <div className="stat-grid">
        <div className="stat">
          <b>{available && temperature != null ? `${temperature.toFixed(1)}°C` : '--'}</b>
          <span className="small muted">温度</span>
        </div>
        <div className="stat">
          <b>{available && humidity != null ? `${humidity.toFixed(1)}%RH` : '--'}</b>
          <span className="small muted">湿度</span>
        </div>
      </div>
      {!available && <p className="muted small">传感器不可用：显示为空值，不保留旧读数冒充正常。</p>}
    </div>
  )
}

/** HTTP 状态 → 人话。分类来自世界层，前端只翻译不猜测。 */
function explain(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 504) return '设备没有回应（命令可能已送达但未执行），请稍后重试'
    if (err.status === 502) return '无法连接设备链路（broker 或设备不可达）'
    if (err.status === 404) return '实体不存在（可能刚离线未上报）'
    if (err.status === 409) return '命令未被接受'
    if (err.status === 405) return '该设备不接受此操作'
    return err.message
  }
  return err instanceof Error ? err.message : String(err)
}

function Prop({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <>
      <dt className="small muted">{label}</dt>
      <dd className={mono ? 'mono' : undefined}>{value}</dd>
    </>
  )
}
