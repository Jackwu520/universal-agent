import { useEffect, useState } from 'react'
import { api, errorText } from '../../core/api/client'
import type { ScheduleView, SessionMeta } from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { ScheduleActions, ScheduleTitle, ScheduleWhen } from '../ops/SchedulePanel'
import { taskBucket, taskTitle, type TaskView } from './taskModel'
import { loadTaskOverview } from './taskService'

interface Props {
  sessions: SessionMeta[]
  refreshToken: number
  visible: boolean
  onTask: (id?: string) => void
  onSchedules: () => void
  onSession: (id: string) => void
}

/** 侧栏只展示需关注的任务，控制和核验仍由原任务面板处理。 */
export function TaskShelf({ sessions, refreshToken, visible, onTask, onSchedules, onSession }: Props) {
  const [tasks, setTasks] = useState<TaskView[]>([])
  const [plans, setPlans] = useState<ScheduleView[]>([])
  const [failure, setFailure] = useState(false)
  const [planFailure, setPlanFailure] = useState(false)
  const [revision, setRevision] = useState(0)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')

  // 通知断开或从其他设备操作后，回到窗口也能取得新进度。
  useEffect(() => {
    if (!visible) return
    const refresh = () => { if (!document.hidden) setRevision(n => n + 1) }
    window.addEventListener('focus', refresh)
    const timer = tasks.length ? window.setInterval(refresh, 30000) : undefined
    return () => {
      window.removeEventListener('focus', refresh)
      window.clearInterval(timer)
    }
  }, [visible, tasks.length])

  useEffect(() => {
    if (!visible) return
    const controller = new AbortController()
    const { signal } = controller
    const timer = window.setTimeout(() => {
      void loadTaskOverview(sessions, { signal })
        .then(({ tasks, partial }) => {
          if (signal.aborted) return
          setFailure(partial)
          setTasks(tasks.filter(t => taskBucket(t) !== 'done'))
        })
        .catch(() => { if (!signal.aborted) setFailure(true) })
      void api.schedules?.({ limit: 50, includeCancelled: false }, signal)
        .then(({ items }) => {
          if (signal.aborted) return
          setPlanFailure(false)
          setPlans(items.filter(plan => ['active', 'paused'].includes(plan.status ?? '')))
        })
        .catch(() => { if (!signal.aborted) setPlanFailure(true) })
    }, 160)
    return () => { clearTimeout(timer); controller.abort() }
  }, [sessions, refreshToken, visible, revision])

  const act = async (action: () => Promise<unknown>, ok: string) => {
    setSaving(true)
    try {
      await action()
      setMessage(ok)
      setRevision(n => n + 1)
    } catch (err) {
      setMessage(errorText(err))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      {tasks.length > 0 && (
        <div className="shelf">
          <div className="session-list__label">待处理与进行中</div>
          {tasks.slice(0, 5).map(task => {
            const pending = task.pendingApprovals > 0 || task.status === 'waiting_approval'
            return (
              <button key={task.taskId} type="button" className="shelf-row" title={taskTitle(task)}
                onClick={() => pending && task.sessionId ? onSession(task.sessionId) : onTask(task.taskId)}>
                <Icon name={pending ? 'alert' : 'activity'} size={15} />
                <span>{taskTitle(task)}</span><small className={pending ? 'waiting' : ''}>{pending ? '待确认' : task.label}</small>
              </button>
            )
          })}
          {tasks.length > 5 && <button className="shelf-row" onClick={() => onTask()}>查看全部任务</button>}
        </div>
      )}
      {plans.length > 0 && (
        <div className="shelf">
          <button className="session-list__label" type="button" onClick={onSchedules}>定时任务 ›</button>
          {plans.slice(0, 4).map(plan => (
            <details key={plan.id}>
              <summary className="shelf-row">
                <Icon name="bell" size={15}/><span><ScheduleTitle item={plan} /></span>
                <small>{plan.status === 'paused' ? '已暂停' : '定时'}</small>
              </summary>
              <div className="shelf-controls">
                <p><ScheduleWhen item={plan} /></p>
                <ScheduleActions item={plan} busy={saving || planFailure} act={act} />
              </div>
            </details>
          ))}
          {plans.length > 4 && <button className="shelf-row" onClick={onSchedules}>查看全部定时任务</button>}
        </div>
      )}
      {planFailure && <button type="button" className="shelf-message" onClick={() => setRevision(n => n + 1)}>
        定时任务暂时无法更新，点击重试
      </button>}
      {message && <button type="button" className="shelf-message" onClick={() => setMessage('')}>{message} ×</button>}
      <div className="session-list__label shelf-title">
        最近任务
        <button type="button" className="icon-btn" aria-label="任务"
          title={failure ? '部分任务状态不可用，查看任务详情' : '查看全部任务、暂停与核验'} onClick={() => onTask()}>
          <Icon name={failure ? 'alert' : 'list'} size={15}/>
        </button>
      </div>
    </>
  )
}
