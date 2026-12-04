import { useCallback, useEffect, useState } from 'react'

import { homeApi } from '../lib/homeApi'
import type { HomeStatus } from '../lib/homeTypes'

/**
 * 系统状态：只报告真实能检测到的信息。
 * 检测不到的一律"未知"，绝不拿"页面能打开"来推断 broker 或设备在线。
 */

interface Props {
  /** 外部触发重查（父容器刷新快照时顺带刷新）。 */
  refreshTick: number
  onRefresh: () => void
}

export function SystemStatus({ refreshTick, onRefresh }: Props) {
  const [status, setStatus] = useState<HomeStatus | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [checkedAt, setCheckedAt] = useState<number | null>(null)

  const probe = useCallback(async () => {
    setError(null)
    try {
      const data = await homeApi.status()
      setStatus(data)
      setCheckedAt(Date.now())
    } catch (err) {
      setStatus(null)
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  useEffect(() => {
    void probe()
  }, [probe, refreshTick])

  // 低频探测（5s）：状态页的重点是"真实"，不是"实时"。
  useEffect(() => {
    const timer = window.setInterval(() => void probe(), 5000)
    return () => window.clearInterval(timer)
  }, [probe])

  return (
    <div className="home__grid">
      <section className="card card--span3">
        <h3 className="card__title">
          系统状态
          <button type="button" className="btn btn--ghost small" onClick={onRefresh}>
            刷新
          </button>
        </h3>
        {error ? (
          <p className="feedback feedback--bad">后端连接失败：{error}</p>
        ) : status === null ? (
          <p className="muted">正在检测…</p>
        ) : (
          <table className="device-table">
            <tbody>
              <StatusRow label="API 后端" value="正常" ok />
              <StatusRow
                label="Home World"
                value={
                  status.home_world.enabled
                    ? `已启用（${status.home_world.kind}）`
                    : '未启用'
                }
                ok={status.home_world.enabled}
              />
              <StatusRow
                label="MQTT Broker"
                value={
                  status.mqtt_connected === null
                    ? '未知（当前实现无法检测）'
                    : status.mqtt_connected
                      ? '已连接'
                      : '未连接'
                }
                ok={status.mqtt_connected === true}
                warn={status.mqtt_connected === null}
              />
              <StatusRow
                label="实体总数 / 在线"
                value={`${status.total} / ${status.online}`}
                ok={status.online > 0}
              />
            </tbody>
          </table>
        )}
        {checkedAt && <p className="small muted">检测时间：{new Date(checkedAt).toLocaleTimeString('zh-CN', { hour12: false })}</p>}
      </section>

      {status && status.entities.length > 0 && (
        <section className="card card--span3">
          <h3 className="card__title">实体自报状态</h3>
          <p className="muted small">
            "在线"由设备自己上报（available 字段），不是主机探测——设备说了算。
          </p>
          <table className="device-table">
            <thead>
              <tr>
                <th>实体</th>
                <th>类型</th>
                <th>自报状态</th>
              </tr>
            </thead>
            <tbody>
              {status.entities.map((entity) => (
                <tr key={entity.entity_id}>
                  <td>
                    {entity.name}
                    <span className="mono small muted"> {entity.entity_id}</span>
                  </td>
                  <td>{entity.type}</td>
                  <td>
                    <span className={`badge ${entity.available ? 'badge--ok' : 'badge--off'}`}>
                      {entity.available ? '在线' : '不可用'}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </div>
  )
}

function StatusRow({
  label,
  value,
  ok,
  warn,
}: {
  label: string
  value: string
  ok?: boolean
  warn?: boolean
}) {
  return (
    <tr>
      <td className="small muted">{label}</td>
      <td>
        {warn ? (
          <span className="badge badge--unknown">未知</span>
        ) : (
          <span className={`badge ${ok ? 'badge--ok' : 'badge--off'}`}>
            {ok ? '✓' : '✕'} {value}
          </span>
        )}
        {!ok && !warn && <span className="device-table__desc">{value}</span>}
      </td>
    </tr>
  )
}
