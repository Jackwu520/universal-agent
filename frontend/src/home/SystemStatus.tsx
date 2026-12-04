import type { HomeStatus } from '../lib/homeTypes'

/**
 * 系统状态：只报告真实能检测到的信息。
 * 检测不到的一律"未知"，绝不拿"页面能打开"来推断 broker 或设备在线。
 *
 * 探测由 HomeApp 统一做（5s 一次），这里只负责呈现——两处各拉一份会出现
 * 两个不一致的"事实"。
 */

interface Props {
  status: HomeStatus | null
  error: string | null
  onRefresh: () => void
}

export function SystemStatus({ status, error, onRefresh }: Props) {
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
