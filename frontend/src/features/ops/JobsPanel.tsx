import { useCallback, useEffect, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type { JobsView } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'

export function JobsPanel() {
  const [data, setData] = useState<JobsView | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      setData(await api.jobs())
      setError(null)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [load])

  const cancel = async (id: string) => {
    setBusy(true)
    setNotice(null)
    try {
      await api.cancelJob(id)
      setNotice(`已请求终止作业 ${id}`)
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="ops__pane">
      {error && (
        <div className="err" role="alert" onClick={() => setError(null)}>
          {error}
        </div>
      )}
      {notice && (
        <div className="tasks__banner tasks__banner--ok" role="status" onClick={() => setNotice(null)}>
          {notice}
        </div>
      )}
      <p className="ops__hint">
        后台作业只读展示本进程的 shell 执行句柄（ExecRegistry）。
        {data && !data.managed_jobs_available
          ? ' JobManager 托管任务队列尚未装配进后端，托管任务列表暂不可用（后端依赖 JOB-API-01）。'
          : ''}
        {data && !data.persistent ? ' 作业句柄不持久化，后端重启后清空。' : ''}
      </p>

      <div className="ops__toolbar">
        <span className="ops__meta">
          共 {data?.count ?? 0} 个作业{data && !data.available ? '（执行注册表不可用）' : ''}
        </span>
        <span className="ops__spacer" />
        <button type="button" className="btn btn--ghost" onClick={() => void load()} disabled={loading}>
          <Icon name="refresh" size={14} />
          刷新
        </button>
      </div>

      {loading && !data && <p className="ops__empty">正在读取后台作业…</p>}
      {data && data.items.length === 0 && <p className="ops__empty">当前没有后台作业。</p>}
      {data && data.items.length > 0 && (
        <ul className="ops__list">
          {data.items.map((job) => (
            <li key={job.id} className="ops__card">
              <div className="ops__cardHead">
                <span className={`taskpill taskpill--${job.running ? 'run' : job.exit_code === 0 ? 'ok' : 'mute'}`}>
                  {job.running ? '运行中' : job.status}
                </span>
                <code className="ops__id">{job.id}</code>
                <span className="ops__meta">PID {job.pid ?? '—'}</span>
                <span className="ops__spacer" />
                {job.running && (
                  <button
                    type="button"
                    className="btn btn--danger btn--tiny"
                    onClick={() => void cancel(job.id)}
                    disabled={busy}
                  >
                    <Icon name="stop" size={12} />
                    终止
                  </button>
                )}
              </div>
              <pre className="ops__code">{job.command}</pre>
              <p className="ops__meta">
                工作目录 {job.cwd ?? '—'} · 用时 {job.elapsed_s}s · 退出码 {job.exit_code ?? '—'} ·
                输出 {job.stdout_size} B / 错误 {job.stderr_size} B
              </p>
            </li>
          ))}
        </ul>
      )}
      {data?.note && <p className="ops__hint">{data.note}</p>}
    </div>
  )
}
