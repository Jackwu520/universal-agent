import { enabled } from '../core/state/workspacePreferences'
import { useEffect, useState, type ReactNode } from 'react'
import { readAppearance } from '../core/state/theme'
import { Robot } from './Robot'

const visited = 'ua.silver.entered'

/**
 * 桌面启动 302 回首页时会带一个每次都会变的 `ua_rev`；会话/文件等深链还会带别的参数。
 * 只有落在首页、且除 `ua_rev`（和旧版 `companion`）外没有别的参数时才播开场。
 */
function launchToken(): string | null {
  const params = new URLSearchParams(location.search)
  params.delete('companion')
  const rev = params.get('ua_rev') ?? ''
  params.delete('ua_rev')
  if (location.pathname !== '/' || params.size || location.hash) return null
  return rev
}

function showIntro(): boolean {
  if (!enabled('intro')) return false
  const token = launchToken()
  if (token === null) return false
  try {
    // 每次桌面启动（ua_rev 变化）都重新播；同一次启动内刷新页面不重复播。
    return sessionStorage.getItem(visited) !== token
  } catch {
    return false
  }
}

export function RobotEntrance({ children }: { children: ReactNode }) {
  const [show, setShow] = useState(showIntro)
  const [leaving, setLeaving] = useState(false)
  const [paused, setPaused] = useState(() => !readAppearance().motionEnabled)
  const [wave, setWave] = useState(0)
  useEffect(() => {
    if (!leaving) return
    const id = setTimeout(
      () => {
        const token = launchToken()
        if (token !== null) {
          try {
            sessionStorage.setItem(visited, token)
          } catch {
            /* storage disabled */
          }
        }
        setShow(false)
      },
      paused || matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 0
        : 480,
    )
    return () => clearTimeout(id)
  }, [leaving, paused])
  if (!show) return children
  return (
    <main className={'silver-intro' + (leaving ? ' silver-exit' : '')}>
      <header>
        Universal-Agent{' '}
        <button onClick={() => setPaused(!paused)}>
          {paused ? '播放动画' : '暂停动画'}
        </button>
      </header>
      <button
        className="silver-bot"
        aria-label="和阿墨打招呼"
        onClick={() => setWave((n) => n + 1)}
      >
        <Robot
          key={wave}
          mood="idle"
          paused={paused}
          greeting={wave > 0 && !paused}
        />
      </button>
      <h1>Universal Agent</h1>
      <p>你的个人智能体</p>
      <button
        className="silver-enter"
        autoFocus
        onClick={() => setLeaving(true)}
      >
        进入工作台　→
      </button>
    </main>
  )
}
