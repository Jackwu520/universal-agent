import { RobotEntrance } from './avatar/RobotEntrance'
import { Component, StrictMode, type ErrorInfo, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'

import App from './app/App'
import { AuthBoundary } from './features/auth/AuthPanel'
import './styles/index.css'

// 白屏守卫：没有错误边界时，任何一次渲染异常都会让整个根节点卸载，
// 页面上什么都不剩，也从看不出错在哪。这里把错误显示出来，并给一个恢复入口。
class ErrorBoundary extends Component<
  { children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('Universal Agent UI crashed:', error, info.componentStack)
  }

  render() {
    const { error } = this.state
    if (!error) return this.props.children

    // 内联样式：即使样式表没加载好，这段也要能看清。
    return (
      <div
        style={{
          maxWidth: 760,
          margin: '80px auto',
          padding: 24,
          fontFamily: 'system-ui, sans-serif',
          color: '#e6e6e6',
          background: '#1b1b1b',
          borderRadius: 12,
          lineHeight: 1.6,
        }}
      >
        <h1 style={{ fontSize: 20 }}>界面渲染出错了</h1>
        <p style={{ color: '#aaa' }}>
          之前这里是白屏。现在错误被接住了，可以把下面的内容发给开发者。
        </p>
        <pre
          style={{
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            background: '#2a2a2a',
            padding: 16,
            borderRadius: 8,
          }}
        >
          {error.message}
        </pre>
        <button
          type="button"
          onClick={() => {
            try {
              localStorage.removeItem('ua.theme')
              localStorage.removeItem('ua.theme.chosen')
              localStorage.removeItem('ua.permission')
            } catch {
              // 隐私模式下 localStorage 不可用，忽略即可。
            }
            location.href = '/'
          }}
          style={{
            padding: '10px 18px',
            cursor: 'pointer',
            borderRadius: 8,
            border: '1px solid #4a9eff',
            background: 'transparent',
            color: '#4a9eff',
          }}
        >
          清除本地状态并重新打开
        </button>
        <details style={{ marginTop: 20 }}>
          <summary style={{ cursor: 'pointer' }}>调用堆栈</summary>
          <pre
            style={{
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              fontSize: 12,
              color: '#999',
            }}
          >
            {error.stack}
          </pre>
        </details>
      </div>
    )
  }
}

// ?reset=1 在 React 挂载前清掉本地状态，处理"旧状态让页面起不来"的情况。
// 清完就把参数从地址栏去掉，避免刷新时反复清除。
if (new URLSearchParams(location.search).get('reset') === '1') {
  try {
    localStorage.removeItem('ua.theme')
    localStorage.removeItem('ua.theme.chosen')
    localStorage.removeItem('ua.permission')
  } catch {
    // 同上，隐私模式下忽略。
  }
  const url = new URL(location.href)
  url.searchParams.delete('reset')
  history.replaceState(null, '', url)
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <AuthBoundary><RobotEntrance><App /></RobotEntrance></AuthBoundary>
    </ErrorBoundary>
  </StrictMode>,
)
