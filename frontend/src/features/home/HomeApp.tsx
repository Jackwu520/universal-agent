import { useCallback, useEffect, useRef, useState } from 'react'

import { useInterval } from '../../shared/interval'
import { homeApi, subscribeHome } from './homeApi'
import type { ConnectionState } from './homeApi'
import type { HomeSnapshot, HomeStatus } from './homeTypes'
import { Dashboard } from './Dashboard'
import { DeviceDetail } from './DeviceDetail'
import { roomLabel } from './shared'
import { SystemStatus } from './SystemStatus'
import { useSamples } from './useSamples'

/**
 * Home 视图的容器：一条数据通道 + 一页按生活顺序排下来的内容。
 *
 * 数据规则：
 * - 实时走 SSE（revision 变化才推）；SSE 断开自动退化为 2s 轮询；
 * - 两种通道都失败才显示"连接失败"横幅；
 * - 快照是唯一数据源，组件不各自拉数据，避免页面上出现两份不一致的"事实"。
 */
export function HomeApp({ embedded = false }: { embedded?: boolean }) {
  const [snapshot, setSnapshot] = useState<HomeSnapshot | null>(null)
  const [status, setStatus] = useState<HomeStatus | null>(null)
  const [statusError, setStatusError] = useState<string | null>(null)
  const [connection, setConnection] = useState<ConnectionState>('polling')
  const [pollEnabled, setPollEnabled] = useState(false)
  const pollCancelled = useRef(false)
  const [fatal, setFatal] = useState<string | null>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const enabled = status?.home_world?.enabled

  const applySnapshot = useCallback((next: HomeSnapshot) => {
    setSnapshot({ ...next, updated_at: next.updated_at ?? {} })
    setFatal(null)
  }, [])

  // 初始拉一次：SSE 只在 revision 变化时推，首屏必须先有快照。
  useEffect(() => {
    if (!enabled) return
    let cancelled = false
    homeApi
      .entities()
      .then((data) => {
        if (!cancelled) applySnapshot(data)
      })
      .catch((err: unknown) => {
        if (!cancelled) setFatal(err instanceof Error ? err.message : String(err))
      })
    return () => {
      cancelled = true
    }
  }, [applySnapshot, enabled])

  // SSE 主通道；断开时启动轮询兜底，恢复时停掉（pollEnabled 控制 useInterval 的启停）。
  useEffect(() => {
    if (!enabled) {
      setPollEnabled(false)
      return
    }
    pollCancelled.current = false
    const stop = subscribeHome(applySnapshot, (state) => {
      setConnection(state)
      setPollEnabled(state === 'polling')
    })
    return () => {
      pollCancelled.current = true
      stop()
    }
  }, [applySnapshot, enabled])

  const pollEntities = useCallback(() => {
    homeApi
      .entities()
      .then((data) => {
        if (!pollCancelled.current) applySnapshot(data)
      })
      .catch(() => {
        if (!pollCancelled.current) setFatal('后端连接失败：无法获取设备状态')
      })
  }, [applySnapshot])

  useInterval(pollEntities, enabled && pollEnabled ? 2000 : null)

  // 系统状态由这里统一探测：首页底部的折叠区用它，不各拉各的。
  const probeStatus = useCallback(() => {
    homeApi
      .status()
      .then((data) => {
        setStatus(data)
        setStatusError(null)
      })
      .catch((err: unknown) => {
        setStatusError(err instanceof Error ? err.message : String(err))
      })
  }, [])

  useEffect(() => {
    probeStatus()
  }, [probeStatus])
  useInterval(probeStatus, 5000)

  // 开关灯成功后立刻重拉一次快照，不必等 SSE / 轮询的下一帧。
  const refresh = useCallback(() => {
    homeApi
      .entities()
      .then(applySnapshot)
      .catch(() => undefined)
  }, [applySnapshot])

  // 采样累积放在容器里：环境卡片与详情弹窗看的是同一条曲线，不能各记一份。
  // 必须在 early return 之前调用——hook 的调用顺序不能随渲染分支变化。
  const samples = useSamples(snapshot)

  if (enabled === false || snapshot === null) {
    const error = fatal ?? statusError
    return (
      <div className={`home${embedded ? ' home--embedded' : ''}`}>
        <div className="home__loading">
          {enabled === false ? (
            <>
              {embedded ? (
                <h3 className="pane__title">设备中心</h3>
              ) : (
                <h2>设备中心</h2>
              )}
              <p>设备接入尚未启用。</p>
            </>
          ) : error ? (
            <>
              <h2>连接失败</h2>
              <p className="small">{error}</p>
            </>
          ) : (
            <h2>正在连接家里…</h2>
          )}
        </div>
      </div>
    )
  }

  const selectedEntity = selected ? snapshot.entities.find((e) => e.entity_id === selected) : null
  const entities = snapshot.entities
  const online = entities.filter((e) => e.state.available).length
  const rooms = [
    ...new Set(
      entities
        .map((e) => roomLabel(e.metadata.room))
        .filter((label): label is string => label.length > 0),
    ),
  ]
  const subtitle = [...rooms, `${online} 台在线 / ${entities.length} 台设备`].join(' · ')

  return (
    <div className={`home${embedded ? ' home--embedded' : ''}`}>
      <div className="home__inner">
        <header className="home__head">
          {embedded ? (
            <h3 className="pane__title">设备中心</h3>
          ) : (
            <h2 className="home__title">设备中心</h2>
          )}
          <span className="home__sub">{subtitle}</span>
          <span
            className={`home__conn home__conn--${connection}`}
            title={connection === 'live' ? 'SSE 实时推送' : 'SSE 不可用，2 秒轮询'}
          >
            {connection === 'live' ? '● 实时连接' : '○ 轮询模式'}
          </span>
        </header>

        {fatal && (
          <div className="err" role="alert">
            {fatal}
          </div>
        )}

        {status?.mqtt_connected === false && <p role="status">设备网关离线，正在等待重新连接。</p>}
        {entities.length === 0 ? (
          <div className="card" role="status">暂无设备上报状态。</div>
        ) : (
          <Dashboard
            snapshot={snapshot}
            samples={samples}
            onOpenDevice={setSelected}
            onRefresh={refresh}
          />
        )}

        <details className="home__sys">
          <summary>
            系统状态
            <span className="faint small">MQTT · 后端 · revision {snapshot.revision}</span>
          </summary>
          <SystemStatus status={status} error={statusError} onRefresh={probeStatus} />
        </details>
      </div>

      {selectedEntity && (
        <DeviceDetail
          entity={selectedEntity}
          updatedAt={snapshot.updated_at[selectedEntity.entity_id] ?? null}
          onClose={() => setSelected(null)}
        />
      )}
    </div>
  )
}
