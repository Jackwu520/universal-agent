import { useEffect, useRef, useState } from 'react'

import { api, errorText, isEndpointUnavailable, isFeatureUnavailable } from '../../core/api/client'
import type {
  EventRuleView,
  HeartbeatStatusView,
  HeartbeatTaskDetail,
  ProactiveDecisionView,
  ProactiveStatusView,
  ReminderView,
  RuntimeInfo,
  ScheduleView,
  TriggerView,
} from '../../core/contracts/types'
import { formatDateTime as formatTime } from '../../shared/format'
import { Icon } from '../../shared/Icon'
import { useLoader } from '../../shared/useLoader'
import { OpsActionButton, OpsEmpty, OpsError, OpsNotice } from './OpsState'

interface ScheduleData {
  info: RuntimeInfo | null
  reminders: ReminderView[]
  remFeatureError: string | null
  schedules: ScheduleView[]
  triggers: TriggerView[]
  rules: EventRuleView[]
  ruleTriggers: TriggerView[]
  hbStatus: HeartbeatStatusView | null
  hbTasks: HeartbeatTaskDetail[]
  proStatus: ProactiveStatusView | null
  decisions: ProactiveDecisionView[]
  unavailable: Record<string, string>
}

function Unavailable({ feature, what }: { feature: string; what: string }) {
  return (
    <div className="ops__unavailable" role="status">
      <Icon name="alert" size={14} />
      <span>
        {what}在当前后端不可用（<code>{feature}</code> 未装配）。需要 UA-2 候选后端提供；界面如实降级，
        不模拟、不伪造数据。
      </span>
    </div>
  )
}

/** 调度定义与事件规则共用的「暂停 / 恢复 / 取消」操作组，禁用条件一致。 */
function LifecycleActions({
  status,
  busy,
  cancelDone = false,
  onAction,
}: {
  status?: string
  busy: boolean
  cancelDone?: boolean
  onAction: (action: 'pause' | 'resume' | 'cancel') => void
}) {
  return (
    <>
      <OpsActionButton onClick={() => onAction('pause')} disabled={busy || status !== 'active'}>
        暂停
      </OpsActionButton>
      <OpsActionButton onClick={() => onAction('resume')} disabled={busy || status !== 'paused'}>
        恢复
      </OpsActionButton>
      <OpsActionButton
        onClick={() => onAction('cancel')}
        disabled={busy || status === 'cancelled' || cancelDone}
      >
        取消
      </OpsActionButton>
    </>
  )
}

export function SchedulePanel() {
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [dismissed, setDismissed] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)

  const [includeDone, setIncludeDone] = useState(false)
  const [remText, setRemText] = useState('')
  const [remDue, setRemDue] = useState('')
  const [remKind, setRemKind] = useState<'once' | 'recurring'>('once')
  const [remInterval, setRemInterval] = useState('')
  const loadedDone = useRef(false)

  const { data, error, reload, run } = useLoader<ScheduleData>(async () => {
    const result: ScheduleData = {
      info: null,
      reminders: [],
      remFeatureError: null,
      schedules: [],
      triggers: [],
      rules: [],
      ruleTriggers: [],
      hbStatus: null,
      hbTasks: [],
      proStatus: null,
      decisions: [],
      unavailable: {},
    }
    let loadError: unknown = null
    // 提醒属于产品接口层（旧后端也有）；先加载它，单个失败不影响其它区块。
    try {
      const res = await api.reminders(includeDone)
      result.reminders = res.items
    } catch (err) {
      // 旧后端没有提醒接口（404 或 SPA 回退页）：如实显示不可用，不渲染成「没有提醒」。
      if (isFeatureUnavailable(err) || isEndpointUnavailable(err)) result.remFeatureError = 'reminders'
      else loadError = err
    }

    const loadUa2 = async (runtime: RuntimeInfo) => {
      const features = runtime.features
      const missing: Record<string, string> = {}
      if (features.scheduler) {
        try {
          const [schedRes, trigRes] = await Promise.all([
            api.schedules({ limit: 50, includeCancelled: true }),
            api.triggers({ limit: 30 }),
          ])
          result.schedules = schedRes.items
          result.triggers = trigRes.items
        } catch (err) {
          missing.scheduler = errorText(err)
        }
      } else {
        missing.scheduler = 'scheduler'
      }
      if (features.event_rules) {
        try {
          const [rulesRes, trigRes] = await Promise.all([
            api.eventRules({ limit: 50 }),
            api.eventTriggers({ limit: 30 }),
          ])
          result.rules = rulesRes.items
          result.ruleTriggers = trigRes.items
        } catch (err) {
          missing.event_rules = errorText(err)
        }
      } else {
        missing.event_rules = 'event_rules'
      }
      if (features.heartbeat) {
        try {
          const [status, tasks] = await Promise.all([api.heartbeatStatus(), api.heartbeatTasks()])
          result.hbStatus = status
          result.hbTasks = tasks
        } catch (err) {
          missing.heartbeat = errorText(err)
        }
      } else {
        missing.heartbeat = 'heartbeat'
      }
      if (features.proactive) {
        try {
          const [status, page] = await Promise.all([
            api.proactiveStatus(),
            api.proactiveDecisions({ limit: 30 }),
          ])
          result.proStatus = status
          result.decisions = page.items
        } catch (err) {
          missing.proactive = errorText(err)
        }
      } else {
        missing.proactive = 'proactive'
      }
      result.unavailable = missing
    }

    try {
      const runtime = await api.runtimeInfo()
      result.info = runtime
      await loadUa2(runtime)
    } catch (err) {
      // 旧后端没有 /runtime/info：按「能力未装配」如实降级，各区块显示不可用说明。
      result.info = null
      loadError = err
    }
    if (loadError !== null) throw loadError
    return result
  })

  const info = data?.info ?? null
  const reminders = data?.reminders ?? []
  const remFeatureError = data?.remFeatureError ?? null
  const schedules = data?.schedules ?? []
  const triggers = data?.triggers ?? []
  const rules = data?.rules ?? []
  const ruleTriggers = data?.ruleTriggers ?? []
  const hbStatus = data?.hbStatus ?? null
  const hbTasks = data?.hbTasks ?? []
  const proStatus = data?.proStatus ?? null
  const decisions = data?.decisions ?? []
  const unavailable = data?.unavailable ?? {}

  // useLoader 挂载时已取过一次，这里只在 includeDone 变化时重载。
  useEffect(() => {
    if (!loadedDone.current) {
      loadedDone.current = true
      return
    }
    void reload()
  }, [includeDone, reload])

  useEffect(() => setDismissed(false), [error])

  const act = async (fn: () => Promise<unknown>, okText: string) => {
    setBusy(true)
    setNotice(null)
    setLocalError(null)
    let ok = false
    await run(async () => {
      await fn()
      setNotice(okText)
      ok = true
    })
    if (ok) await reload()
    setBusy(false)
  }

  const createReminder = async () => {
    if (!remText.trim() || !remDue) return
    const due = new Date(remDue)
    if (Number.isNaN(due.getTime())) {
      setLocalError('到期时间格式无效')
      return
    }
    const interval = Number(remInterval)
    await act(
      () =>
        api.createReminder({
          text: remText.trim(),
          due_at: due.toISOString(),
          kind: remKind,
          ...(remKind === 'recurring' && interval > 0 ? { interval_seconds: interval } : {}),
        }),
      '已创建提醒',
    )
    setRemText('')
    setRemDue('')
    setRemInterval('')
  }

  const features = info?.features
  const shownError = localError ?? (!dismissed && error ? errorText(error) : null)
  return (
    <div className="ops__pane">
      <OpsError error={shownError} onDismiss={() => setDismissed(true)} />
      <OpsNotice notice={notice} onDismiss={() => setNotice(null)} />

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="alert" size={14} /> 提醒
        </h3>
        {remFeatureError ? (
          <Unavailable feature={remFeatureError} what="提醒服务" />
        ) : (
          <>
            <div className="ops__create">
              <div className="ops__createRow">
                <input
                  className="field__input"
                  value={remText}
                  onChange={(event) => setRemText(event.target.value)}
                  placeholder="提醒内容（1–500 字）"
                  aria-label="提醒内容"
                />
                <input
                  className="field__input ops__datetime"
                  type="datetime-local"
                  value={remDue}
                  onChange={(event) => setRemDue(event.target.value)}
                  aria-label="提醒到期时间"
                />
                <select
                  className="field__input ops__select"
                  value={remKind}
                  onChange={(event) => setRemKind(event.target.value as 'once' | 'recurring')}
                  aria-label="提醒类型"
                >
                  <option value="once">一次性</option>
                  <option value="recurring">重复</option>
                </select>
                {remKind === 'recurring' && (
                  <input
                    className="field__input ops__interval"
                    type="number"
                    min={1}
                    value={remInterval}
                    onChange={(event) => setRemInterval(event.target.value)}
                    placeholder="间隔秒"
                    aria-label="重复间隔（秒）"
                  />
                )}
                <button
                  type="button"
                  className="btn btn--primary"
                  onClick={() => void createReminder()}
                  disabled={busy || !remText.trim() || !remDue}
                >
                  <Icon name="plus" size={14} />
                  创建提醒
                </button>
                <label className="ops__check">
                  <input
                    type="checkbox"
                    checked={includeDone}
                    onChange={(event) => setIncludeDone(event.target.checked)}
                  />
                  显示已完成
                </label>
              </div>
            </div>
            {reminders.length === 0 ? (
              <OpsEmpty>没有提醒。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {reminders.map((item) => (
                  <li key={item.id} className="ops__card ops__card--row">
                    <span className="tag">{item.kind === 'recurring' ? '重复' : '一次性'}</span>
                    <span className="ops__text ops__text--inline">{item.text}</span>
                    <span className="ops__meta">
                      到期 {formatTime(item.due_at)} · 已触发 {item.fire_count} 次
                      {item.done ? ' · 已完成' : ''}
                    </span>
                    <span className="ops__spacer" />
                    <OpsActionButton
                      onClick={() => void act(() => api.deleteReminder(item.id), '已取消提醒')}
                      disabled={busy}
                    >
                      取消
                    </OpsActionButton>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="sliders" size={14} /> 调度与触发
          {features && (
            <span className="ops__meta">
              {features.scheduler ? '统一调度引擎可用' : '当前后端未装配统一调度引擎'}
            </span>
          )}
        </h3>
        {!features || !features.scheduler ? (
          <Unavailable feature="scheduler" what="统一调度引擎" />
        ) : unavailable.scheduler ? (
          <Unavailable feature={unavailable.scheduler} what="调度查询" />
        ) : (
          <>
            {schedules.length === 0 ? (
              <OpsEmpty>没有调度定义。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {schedules.map((item) => (
                  <li key={item.id} className="ops__card ops__card--row">
                    <span className="tag">{item.kind ?? 'schedule'}</span>
                    <span className="taskpill taskpill--mute">{item.status ?? '—'}</span>
                    <code className="ops__id">{item.id}</code>
                    <span className="ops__meta">
                      下次 {formatTime(item.next_fire_at)} · 已触发 {item.fire_count ?? 0} 次
                    </span>
                    <span className="ops__spacer" />
                    <LifecycleActions
                      status={item.status}
                      busy={busy}
                      cancelDone={item.status === 'completed'}
                      onAction={(action) =>
                        void act(
                          () => api.scheduleAction(item.id, action),
                          action === 'pause'
                            ? '调度已暂停'
                            : action === 'resume'
                              ? '调度已恢复'
                              : '调度已取消',
                        )
                      }
                    />
                  </li>
                ))}
              </ul>
            )}
            <h4 className="ops__h4">最近触发（{triggers.length}）</h4>
            {triggers.length === 0 ? (
              <OpsEmpty>还没有触发记录。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {triggers.map((item) => (
                  <li key={item.id} className="ops__card ops__card--row">
                    <span className="tag">{item.origin ?? 'schedule'}</span>
                    <span className="ops__meta">
                      计划 {formatTime(item.scheduled_for)} · 实际 {formatTime(item.fired_at)} ·{' '}
                      {item.trigger_reason ?? ''}
                    </span>
                    <code className="ops__id">{item.id}</code>
                    <span className="taskpill taskpill--mute">{item.status ?? '—'}</span>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="zap" size={14} /> 事件触发规则
        </h3>
        {!features || !features.event_rules ? (
          <Unavailable feature="event_rules" what="事件触发服务" />
        ) : unavailable.event_rules ? (
          <Unavailable feature={unavailable.event_rules} what="事件规则查询" />
        ) : rules.length === 0 ? (
          <OpsEmpty>没有事件触发规则。</OpsEmpty>
        ) : (
          <>
            <ul className="ops__list">
              {rules.map((item) => (
                <li key={item.id} className="ops__card ops__card--row">
                  <span className="taskpill taskpill--mute">{item.status ?? '—'}</span>
                  <code className="ops__id">{item.id}</code>
                  <span className="ops__text ops__text--inline">
                    {item.intent ?? '—'} · 事件类型 {(item.event_types ?? []).join(', ')}
                  </span>
                  <span className="ops__spacer" />
                  <LifecycleActions
                    status={item.status}
                    busy={busy}
                    onAction={(action) =>
                      void act(
                        () => api.eventRuleAction(item.id, action),
                        action === 'pause'
                          ? '规则已暂停'
                          : action === 'resume'
                            ? '规则已恢复'
                            : '规则已取消',
                      )
                    }
                  />
                </li>
              ))}
            </ul>
            <h4 className="ops__h4">事件触发记录（{ruleTriggers.length}）</h4>
            {ruleTriggers.length === 0 ? (
              <OpsEmpty>还没有事件触发记录。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {ruleTriggers.map((item) => (
                  <li key={item.id} className="ops__card ops__card--row">
                    <span className="tag">{item.event_type ?? 'event'}</span>
                    <span className="ops__meta">
                      规则 {item.rule_id} · 触发 {formatTime(item.fired_at)} · {item.status}
                    </span>
                    <code className="ops__id">{item.id}</code>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="refresh" size={14} /> 心跳长期任务
        </h3>
        {!features || !features.heartbeat ? (
          <Unavailable feature="heartbeat" what="Heartbeat 服务" />
        ) : unavailable.heartbeat ? (
          <Unavailable feature={unavailable.heartbeat} what="Heartbeat 查询" />
        ) : (
          <>
            {hbStatus && (
              <p className="ops__hint">
                服务 {hbStatus.enabled ? '已启用' : '未启用'} · 活跃 {hbStatus.tasks?.active ?? 0} ·
                暂停 {hbStatus.tasks?.paused ?? 0} · 已取消 {hbStatus.tasks?.cancelled ?? 0} · 在途检查{' '}
                {hbStatus.inflight_checks ?? 0}
              </p>
            )}
            {hbTasks.length === 0 ? (
              <OpsEmpty>没有心跳任务。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {hbTasks.map((item) => {
                  const task = item.task
                  const status = item.status || task.status
                  return (
                    <li key={task.task_id} className="ops__card">
                      <div className="ops__cardHead">
                        <span className="taskpill taskpill--mute">{status}</span>
                        <span className="ops__text ops__text--inline">{task.title}</span>
                        <code className="ops__id">{task.task_id}</code>
                        <span className="ops__spacer" />
                        <OpsActionButton
                          onClick={() =>
                            void act(() => api.heartbeatAction(task.task_id, 'run-now'), '已请求立即检查一次')
                          }
                          disabled={busy || status !== 'active'}
                        >
                          立即检查
                        </OpsActionButton>
                        <OpsActionButton
                          onClick={() =>
                            void act(() => api.heartbeatAction(task.task_id, 'pause'), '心跳任务已暂停')
                          }
                          disabled={busy || status !== 'active'}
                        >
                          暂停
                        </OpsActionButton>
                        <OpsActionButton
                          onClick={() =>
                            void act(() => api.heartbeatAction(task.task_id, 'resume'), '心跳任务已恢复')
                          }
                          disabled={busy || status !== 'paused'}
                        >
                          恢复
                        </OpsActionButton>
                        <OpsActionButton
                          onClick={() =>
                            void act(() => api.heartbeatAction(task.task_id, 'cancel'), '心跳任务已取消')
                          }
                          disabled={busy || status === 'cancelled'}
                        >
                          取消
                        </OpsActionButton>
                      </div>
                      <p className="ops__meta">
                        目标：{task.objective} · 下次检查 {formatTime(task.next_check_at)} · 上次{' '}
                        {formatTime(task.last_check_at)}
                        {task.last_outcome ? ` · 结果 ${task.last_outcome}` : ''}
                      </p>
                      {task.last_result_summary && (
                        <p className="ops__meta">最近摘要：{task.last_result_summary}</p>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </>
        )}
      </section>

      <section className="ops__section">
        <h3 className="ops__h3">
          <Icon name="sparkles" size={14} /> 主动服务
        </h3>
        {!features || !features.proactive ? (
          <Unavailable feature="proactive" what="主动服务引擎" />
        ) : unavailable.proactive ? (
          <Unavailable feature={unavailable.proactive} what="主动决策查询" />
        ) : (
          <>
            {proStatus && (
              <p className="ops__hint">
                决策总数 {proStatus.decisions_total} · 按类型{' '}
                {Object.entries(proStatus.by_kind)
                  .map(([key, value]) => `${key}=${value}`)
                  .join(' / ') || '—'}{' '}
                · 按状态{' '}
                {Object.entries(proStatus.by_status)
                  .map(([key, value]) => `${key}=${value}`)
                  .join(' / ') || '—'}
              </p>
            )}
            {decisions.length === 0 ? (
              <OpsEmpty>还没有主动决策记录。</OpsEmpty>
            ) : (
              <ul className="ops__list">
                {decisions.map((item) => (
                  <li key={item.decision_id} className="ops__card">
                    <div className="ops__cardHead">
                      <span className="tag">{item.decision ?? 'decision'}</span>
                      <span className="taskpill taskpill--mute">{item.status ?? '—'}</span>
                      {item.priority && <span className="ops__meta">优先级 {item.priority}</span>}
                      <code className="ops__id">{item.decision_id}</code>
                      <span className="ops__meta">{formatTime(item.created_at)}</span>
                    </div>
                    <p className="ops__text">{item.reason ?? '（无原因说明）'}</p>
                    {item.suggestion && <p className="ops__meta">建议：{item.suggestion}</p>}
                    <p className="ops__meta">
                      触发 {item.trigger_id ?? '—'} · 来源 {item.decision_source ?? '—'}
                      {item.requires_approval ? ' · 需人工批准' : ''}
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>
    </div>
  )
}
