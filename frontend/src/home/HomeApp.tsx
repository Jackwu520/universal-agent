import { useCallback, useEffect, useState } from 'react'

import { homeApi, subscribeHome } from '../lib/homeApi'
import type { ConnectionState } from '../lib/homeApi'
import type { HomeSnapshot, HomeStatus } from '../lib/homeTypes'
import { Dashboard } from './Dashboard'
import { DeviceDetail } from './DeviceDetail'
import { DeviceList } from './DeviceList'
import { EnvironmentPanel } from './EnvironmentPanel'
import { SystemStatus } from './SystemStatus'
import { useSamples } from './useSamples'

export type HomeTab = 'dashboard' | 'devices' | 'environment' | 'system'

const TABS: Array<{ key: HomeTab; label: string }> = [
  { key: 'dashboard', label: '概览' },
  { key: 'devices', label: '设备' },
  { key: 'environment', label: '环境' },
  { key: 'system', label: '系统' },
]

/**
 * Home 视图的容器：负责一条数据通道 + 页签切换。
 *
 * 数据规则（按审计报告确定）：
 * - 实时走 SSE（revision 变化才推）；SSE 断开自动退化为 2s 轮询；
 * - 两种通道都失败才显示"连接失败"横幅；
 * - 快照是唯一数据源，组件不各自拉数据，避免页面上出现两份不一致的"事实"。
 */
export function HomeApp() {
  const [tab, setTab] = useState<HomeTab>('dashboard')
  const [snapshot, setSnapshot] = useState<HomeSnapshot | null>(null)
  const [status, setStatus] = useState<HomeStatus | null>(null)
  const [statusError, setStatusError] = useState<string | null>(null)
  const [connection, setConnection] = useState<ConnectionState>('polling')
  const [fatal, setFatal] = useState<string | null>(null)
  const [selected, setSelected] = useState<string | null>(null)

  const applySnapshot = useCallback((next: HomeSnapshot) => {
    setSnapshot(next)
    setFatal(null)
  }, [])

  // 初始拉一次：SSE 只在 revision 变化时推，首屏必须先有快照。
  useEffect(() => {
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
  }, [applySnapshot])

  // SSE 主通道；断开时启动轮询兜底，恢复时停掉。
  useEffect(() => {
    let pollId: number | null = null
    const stop = subscribeHome(applySnapshot, (state) => {
      setConnection(state)
      if (state === 'live' && pollId !== null) {
        window.clearInterval(pollId)
        pollId = null
      }
      if (state === 'polling' && pollId === null) {
        pollId = window.setInterval(() => {
          homeApi
            .entities()
            .then(applySnapshot)
            .catch(() => setFatal('后端连接失败：无法获取设备状态'))
        }, 2000)
      }
    })
    return () => {
      stop()
      if (pollId !== null) window.clearInterval(pollId)
    }
  }, [applySnapshot])

  // 系统状态由这里统一探测：Dashboard 与系统页共用一份，不各拉各的。
  const probeStatus = useCallback(() => {
    homeApi
      .status()
      .then((data) => {
        setStatus(data)
        setStatusError(null)
      })
      .catch((err: unknown) => {
        setStatus(null)
        setStatusError(err instanceof Error ? err.message : String(err))
      })
  }, [])

  useEffect(() => {
    probeStatus()
    const timer = window.setInterval(probeStatus, 5000)
    return () => window.clearInterval(timer)
  }, [probeStatus])

  // 采样累积放在容器里：概览页与环境页画的是同一条曲线，不能各记一份。
  // 必须在 early return 之前调用——hook 的调用顺序不能随渲染分支变化。
  const samples = useSamples(snapshot)

  if (snapshot === null) {
    return (
      <div className="home">
        <div className="home__loading">
          {fatal ? (
            <>
              <h2>连接失败</h2>
              <p className="small">{fatal}</p>
              <p className="small">请确认后端已启动：scripts/serve_api.py（UA_HOME_WORLD=mqtt）</p>
            </>
          ) : (
            <h2>正在连接 Virtual Home…</h2>
          )}
        </div>
      </div>
    )
  }

  const selectedEntity = selected ? snapshot.entities.find((e) => e.entity_id === selected) : null

  return (
    <div className="home">
      <header className="home__header">
        <div>
          <h1 className="home__title">Virtual Home</h1>
          <span className="small home__subtitle">
            revision {snapshot.revision} · {connection === 'live' ? '实时连接' : '轮询模式'}
          </span>
        </div>
        <nav className="home__tabs">
          {TABS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={`home__tab${tab === item.key ? ' home__tab--active' : ''}`}
              onClick={() => setTab(item.key)}
            >
              {item.label}
            </button>
          ))}
        </nav>
        <div
          className={`home__conn home__conn--${connection}`}
          title={connection === 'live' ? 'SSE 实时推送' : 'SSE 不可用，2 秒轮询'}
        >
          {connection === 'live' ? '● 实时' : '○ 轮询'}
        </div>
      </header>

      {fatal && (
        <div className="err" role="alert">
          {fatal}
        </div>
      )}

      <div className="home__body">
        {tab === 'dashboard' && (
          <Dashboard
            snapshot={snapshot}
            status={status}
            statusError={statusError}
            samples={samples}
            onOpenDevice={setSelected}
            onOpenSystem={() => setTab('system')}
          />
        )}
        {tab === 'devices' && <DeviceList snapshot={snapshot} onOpenDevice={setSelected} />}
        {tab === 'environment' && <EnvironmentPanel snapshot={snapshot} samples={samples} />}
        {tab === 'system' && (
          <SystemStatus status={status} error={statusError} onRefresh={probeStatus} />
        )}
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
