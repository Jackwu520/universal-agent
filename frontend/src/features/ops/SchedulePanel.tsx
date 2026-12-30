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
import { formatClock, formatDateTime as formatTime } from '../../shared/format'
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

/** 后端状态 → 白话；未知状态原样显示，不猜测。 */
function statusText(status?: string | null): string {
  switch (status) {
    case 'active':
      return '运行中'
    case 'paused':
      return '已暂停'
    case 'completed':
      return '已完成'
    case 'cancelled':
      return '已取消'
    case 'running':
      return '执行中'
    case 'pending':
      return '待生效'
    case 'failed':
      return '失败'
    default:
      return status || '—'
  }
}

function statusTone(status?: string | null): string {
  switch (status) {
    case 'active':
    case 'completed':
      return 'ok'
    case 'paused':
      return 'warn'
    case 'failed':
      return 'danger'
    default:
      return 'mute'
  }
}

function decisionTone(status?: string | null): string {
  switch (status) {
    case 'approved':
    case 'applied':
    case 'executed':
    case 'accepted':
      return 'ok'
    case 'pending':
    case 'proposed':
    case 'waiting_approval':
      return 'warn'
    case 'failed':
      return 'danger'
    default:
      return 'mute'
  }
}

function clip(value: string, max = 72): string {
  const text = value.trim()
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

function strField(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/** 调度自带的人类可读名（后端有 name / title / label 时才用）。 */
function scheduleName(item: ScheduleView): string {
  const raw = item as Record<string, unknown>
  return strField(raw.name) || strField(raw.title) || strField(raw.label)
}

/** 调度意图：后端真实字段，取不到返回空串（不编造）。 */
function scheduleIntentText(item: ScheduleView): string {
  const raw = item as Record<string, unknown>
  const payload = (raw.payload ?? {}) as Record<string, unknown>
  return (
    strField(raw.intent) ||
    strField(raw.description) ||
    strField(payload.intent) ||
    strField(payload.prompt) ||
    strField(payload.text)
  )
}

/** 侧栏和计划详情共用操作及状态约束。 */
export function ScheduleActions({ item, busy, act }: {
  item: ScheduleView
  busy: boolean
  act: (fn: () => Promise<unknown>, okText: string) => Promise<void>
}) {
  return (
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
  )
}

/** 有名称用名称，否则显示调度意图。 */
export function ScheduleTitle({ item }: { item: ScheduleView }) {
  const name = scheduleName(item)
  if (name) return name
  const intent = scheduleIntentText(item)
  return intent ? clip(intent, 40) : '未命名调度'
}

/** 卡片的「做什么」：标题已用掉意图时退回中性动作描述，避免同一句话重复两遍。 */
function scheduleIntent(item: ScheduleView): string {
  const name = scheduleName(item)
  const intent = scheduleIntentText(item)
  if (name && intent) return clip(intent, 64)
  return '触发一次会话 / 任务'
}

export function ScheduleWhen({ item }: { item: ScheduleView }) {
  const raw = item as Record<string, unknown>
  const timing = (raw.timing ?? {}) as Record<string, unknown>
  const expr = ['rrule', 'cron', 'expression', 'every']
    .map((key) => timing[key])
    .find((value) => typeof value === 'string') as string | undefined
  const next = item.next_fire_at ? `下次 ${formatTime(item.next_fire_at)}` : '下次时间未给出'
  return expr ? `${next} · ${clip(expr, 42)}` : next
}

/** 主动决策状态 → 白话（调度状态表里的 pending 是「待生效」，决策里是「待你决定」）。 */
function decisionStatusText(status?: string | null): string {
  switch ((status ?? '').toLowerCase()) {
    case 'pending':
    case 'proposed':
      return '待你决定'
    case 'waiting_approval':
      return '待你批准'
    case 'approved':
      return '已批准'
    case 'applied':
      return '已生效'
    case 'executed':
      return '已执行'
    case 'accepted':
      return '已接受'
    case 'ignored':
    case 'dismissed':
      return '已忽略'
    case 'rejected':
      return '已驳回'
    case 'failed':
      return '失败'
    case 'expired':
      return '已过期'
    default:
      return status || '—'
  }
}

function formatInterval(seconds?: number | null): string {
  if (!seconds || seconds <= 0) return ''
  if (seconds % 86400 === 0) return `每 ${seconds / 86400} 天`
  if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`
  if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`
  return `每 ${seconds} 秒`
}

interface RecentEvent {
  key: string
  at: string
  kind: string
  text: string
}

/** 调度触发 / 事件触发 / 主动决策合成一条「最近发生」时间线（按时间倒序取最近 8 条）。 */
function recentEvents(
  triggers: TriggerView[],
  ruleTriggers: TriggerView[],
  decisions: ProactiveDecisionView[],
): RecentEvent[] {
  const items: RecentEvent[] = []
  for (const item of triggers) {
    const at = item.fired_at ?? item.scheduled_for ?? ''
    items.push({
      key: `t-${item.id}`,
      at,
      kind: '调度',
      text: `${item.trigger_reason || '触发'}${item.status ? ` · ${statusText(item.status)}` : ''}`,
    })
  }
  for (const item of ruleTriggers) {
    const at = item.fired_at ?? item.scheduled_for ?? ''
    items.push({
      key: `r-${item.id}`,
      at,
      kind: '事件',
      text: `${item.event_type || '事件'}${item.status ? ` · ${statusText(item.status)}` : ''}`,
    })
  }
  for (const item of decisions) {
    items.push({
      key: `d-${item.decision_id}`,
      at: item.created_at ?? '',
      kind: '决策',
      text: `${item.decision || '决策'}${item.reason ? ` · ${clip(item.reason, 48)}` : ''}`,
    })
  }
  return items
    .filter((item) => Boolean(item.at))
    .sort((a, b) => (b.at ?? '').localeCompare(a.at ?? ''))
    .slice(0, 8)
}

/** 已处理完的决策状态；其余状态或 requires_approval 视为「待你决定」。 */
const DECIDED_DECISION_STATUSES = [
  'approved',
  'applied',
  'executed',
  'accepted',
  'ignored',
  'rejected',
  'dismissed',
  'failed',
  'expired',
  'suppressed',
]

function isPendingDecision(item: ProactiveDecisionView): boolean {
  const status = (item.status ?? '').toLowerCase()
  if (DECIDED_DECISION_STATUSES.includes(status)) return false
  return (
    item.requires_approval === true ||
    status === '' ||
    status === 'pending' ||
    status === 'proposed' ||
    status === 'waiting_approval'
  )
}

/** 最近一次「会发生的事」：未完成提醒 / 运行中调度 / 活跃心跳的下一次时间，只取未来时间。 */
function nextTriggerAt(
  reminders: ReminderView[],
  schedules: ScheduleView[],
  hbTasks: HeartbeatTaskDetail[],
): string | null {
  const now = Date.now()
  const candidates: string[] = []
  for (const item of reminders) if (!item.done && item.due_at) candidates.push(item.due_at)
  for (const item of schedules) if (item.status === 'active' && item.next_fire_at) candidates.push(item.next_fire_at)
  for (const item of hbTasks) {
    const status = item.status || item.task.status
    if (status === 'active' && item.task.next_check_at) candidates.push(item.task.next_check_at)
  }
  let best: { iso: string; at: number } | null = null
  for (const iso of candidates) {
    const at = new Date(iso).getTime()
    if (Number.isNaN(at) || at < now) continue
    if (!best || at < best.at) best = { iso, at }
  }
  return best?.iso ?? null
}

export function SchedulePanel() {
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [dismissed, setDismissed] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)
  const [showCreate, setShowCreate] = useState(false)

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
  const activeCount =
    schedules.filter((item) => item.status === 'active').length +
    rules.filter((item) => item.status === 'active').length +
    hbTasks.filter((item) => (item.status || item.task.status) === 'active').length
  const pausedCount =
    schedules.filter((item) => item.status === 'paused').length +
    rules.filter((item) => item.status === 'paused').length +
    hbTasks.filter((item) => (item.status || item.task.status) === 'paused').length
  const nextAt = nextTriggerAt(reminders, schedules, hbTasks)
  const pendingDecisions = decisions.filter(isPendingDecision)
  const settledDecisions = decisions.filter((item) => !isPendingDecision(item))
  const timeline = recentEvents(triggers, ruleTriggers, decisions)
  const shownError = localError ?? (!dismissed && error ? errorText(error) : null)

  return (
    <div className="ops__pane">
      <OpsError error={shownError} onDismiss={() => setDismissed(true)} />
      <OpsNotice notice={notice} onDismiss={() => setNotice(null)} />

      <div className="auto__stats" aria-label="自动化概览">
        <div className="astat">
          <b className={activeCount ? 'is-run' : ''}>{activeCount}</b>
          <span>运行中</span>
        </div>
        <div className="astat">
          <b>{pausedCount}</b>
          <span>已暂停</span>
        </div>
        <div className="astat">
          <b>{nextAt ? formatClock(nextAt, { withSeconds: false, monthDay: true, empty: '—' }) : '—'}</b>
          <span>下一次触发</span>
        </div>
        <div className="astat">
          <b className={pendingDecisions.length ? 'is-warn' : ''}>{pendingDecisions.length}</b>
          <span>待你决定</span>
        </div>
      </div>

      <div className="auto__cols">
        <div className="auto__main">
          <div className="auto__bar">
            <h3 className="ops__h3">
              <Icon name="sliders" size={14} /> 我的自动化
            </h3>
            <span className="ops__hint">一条规则一张卡：什么时候 / 发生什么 → 就做什么。</span>
            <span className="ops__spacer" />
            {!remFeatureError && (
              <button
                type="button"
                className="btn btn--primary btn--tiny"
                onClick={() => setShowCreate((value) => !value)}
                aria-expanded={showCreate}
              >
                <Icon name="plus" size={13} />
                {showCreate ? '收起' : '新建提醒'}
              </button>
            )}
          </div>

          {!remFeatureError && showCreate && (
            <div className="ops__create auto__create">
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
              </div>
            </div>
          )}

          <section className="auto__group" aria-label="提醒">
            <div className="auto__grouphead">
              <span className="auto__gname">提醒</span>
              <span className="auto__gnum">{reminders.length}</span>
              <span className="ops__spacer" />
              {!remFeatureError && (
                <label className="ops__check auto__donecheck">
                  <input
                    type="checkbox"
                    checked={includeDone}
                    onChange={(event) => setIncludeDone(event.target.checked)}
                  />
                  显示已完成
                </label>
              )}
            </div>
            {remFeatureError ? (
              <Unavailable feature={remFeatureError} what="提醒服务" />
            ) : reminders.length === 0 ? (
              <OpsEmpty>没有提醒。点「新建提醒」创建一条。</OpsEmpty>
            ) : (
              reminders.map((item) => {
                const repeat = item.kind === 'recurring' ? formatInterval(item.interval_seconds) : ''
                return (
                  <article key={item.id} className={`acard${item.done ? ' is-off' : ''}`}>
                    <div className="acard__top">
                      <span className="tag">{item.kind === 'recurring' ? '提醒 · 重复' : '提醒 · 一次性'}</span>
                      <span className="acard__name" title={item.text}>
                        {item.text}
                      </span>
                      <span className={`taskpill taskpill--${item.done ? 'mute' : 'ok'}`}>
                        {item.done ? '已完成' : '待触发'}
                      </span>
                    </div>
                    <div className="acard__flow">
                      <div className="aflow">
                        <em>何时</em>
                        <b>{`${formatTime(item.due_at)}${repeat ? ` · ${repeat}` : ''}`}</b>
                      </div>
                      <span className="aflow__arrow">→</span>
                      <div className="aflow">
                        <em>做什么</em>
                        <b>发一条提醒</b>
                      </div>
                    </div>
                    <div className="acard__meta">
                      <span>已触发 {item.fire_count} 次</span>
                      {item.last_fired_at && <span>上次 {formatTime(item.last_fired_at)}</span>}
                      <span className="ops__spacer" />
                      <OpsActionButton
                        onClick={() => void act(() => api.deleteReminder(item.id), '已取消提醒')}
                        disabled={busy}
                      >
                        取消
                      </OpsActionButton>
                    </div>
                    <details className="auto__more">
                      <summary>技术字段</summary>
                      <span>
                        id <code>{item.id}</code> · kind={item.kind} · due_at={item.due_at}
                        {item.interval_seconds ? ` · interval_seconds=${item.interval_seconds}` : ''} · done=
                        {item.done ? 'true' : 'false'}
                      </span>
                    </details>
                  </article>
                )
              })
            )}
          </section>

          <section className="auto__group" aria-label="调度">
            <div className="auto__grouphead">
              <span className="auto__gname">调度</span>
              <span className="auto__gnum">{schedules.length}</span>
              {features && (
                <span className="ops__hint">
                  {features.scheduler ? '统一调度引擎可用' : '当前后端未装配统一调度引擎'}
                </span>
              )}
            </div>
            {!features || !features.scheduler ? (
              <Unavailable feature="scheduler" what="统一调度引擎" />
            ) : unavailable.scheduler ? (
              <Unavailable feature={unavailable.scheduler} what="调度查询" />
            ) : schedules.length === 0 ? (
              <OpsEmpty>没有调度定义。</OpsEmpty>
            ) : (
              schedules.map((item) => {
                const off = item.status === 'paused' || item.status === 'cancelled' || item.status === 'completed'
                return (
                  <article key={item.id} className={`acard${off ? ' is-off' : ''}`}>
                    <div className="acard__top">
                      <span className="tag">调度 · {item.kind ?? 'schedule'}</span>
                      <span className="acard__name"><ScheduleTitle item={item} /></span>
                      <span className={`taskpill taskpill--${statusTone(item.status)}`}>
                        {statusText(item.status)}
                      </span>
                    </div>
                    <div className="acard__flow">
                      <div className="aflow">
                        <em>何时</em>
                        <b><ScheduleWhen item={item} /></b>
                      </div>
                      <span className="aflow__arrow">→</span>
                      <div className="aflow">
                        <em>做什么</em>
                        <b>{scheduleIntent(item)}</b>
                      </div>
                    </div>
                    <div className="acard__meta">
                      <span>已触发 {item.fire_count ?? 0} 次</span>
                      {item.last_fired_at && <span>上次 {formatTime(item.last_fired_at)}</span>}
                      <span className="ops__spacer" />
                      <ScheduleActions item={item} busy={busy} act={act} />
                    </div>
                    <details className="auto__more">
                      <summary>技术字段</summary>
                      <span>
                        id <code>{item.id}</code> · kind={item.kind ?? '—'} · status={item.status ?? '—'}
                        {item.scope ? ` · scope=${item.scope}` : ''}
                        {item.timezone ? ` · timezone=${item.timezone}` : ''}
                        {item.version !== undefined ? ` · version=${item.version}` : ''}
                      </span>
                    </details>
                  </article>
                )
              })
            )}
          </section>

          <section className="auto__group" aria-label="事件触发规则">
            <div className="auto__grouphead">
              <span className="auto__gname">事件触发规则</span>
              <span className="auto__gnum">{rules.length}</span>
            </div>
            {!features || !features.event_rules ? (
              <Unavailable feature="event_rules" what="事件触发服务" />
            ) : unavailable.event_rules ? (
              <Unavailable feature={unavailable.event_rules} what="事件规则查询" />
            ) : rules.length === 0 ? (
              <OpsEmpty>没有事件触发规则。</OpsEmpty>
            ) : (
              rules.map((item) => {
                const types = (item.event_types ?? []).join('、') || '未限定事件类型'
                const sources = (item.sources ?? []).filter(Boolean)
                const fired = ruleTriggers.filter((trig) => trig.rule_id === item.id).length
                const off = item.status === 'paused' || item.status === 'cancelled'
                return (
                  <article key={item.id} className={`acard${off ? ' is-off' : ''}`}>
                    <div className="acard__top">
                      <span className="tag">事件规则</span>
                      <span className="acard__name">{clip(strField(item.intent) || `事件 ${types}`, 46)}</span>
                      <span className={`taskpill taskpill--${statusTone(item.status)}`}>
                        {statusText(item.status)}
                      </span>
                    </div>
                    <div className="acard__flow">
                      <div className="aflow">
                        <em>何时</em>
                        <b>
                          {`事件 ${types}${sources.length ? ` · 来源 ${sources.join(' / ')}` : ''}`}
                        </b>
                      </div>
                      <span className="aflow__arrow">→</span>
                      <div className="aflow">
                        <em>做什么</em>
                        <b>
                          {strField(item.intent) ? '触发一次会话 / 任务' : '按规则处理'}
                          {item.cooldown_seconds ? `（冷却 ${item.cooldown_seconds} 秒）` : ''}
                        </b>
                      </div>
                    </div>
                    <div className="acard__meta">
                      <span>触发记录 {fired} 条</span>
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
                    </div>
                    <details className="auto__more">
                      <summary>技术字段</summary>
                      <span>
                        id <code>{item.id}</code> · status={item.status ?? '—'} · event_types=
                        {(item.event_types ?? []).join(',') || '—'}
                        {item.version !== undefined ? ` · version=${item.version}` : ''}
                        {item.cooldown_seconds !== undefined ? ` · cooldown_seconds=${item.cooldown_seconds}` : ''}
                      </span>
                    </details>
                  </article>
                )
              })
            )}
          </section>

          <section className="auto__group" aria-label="心跳长期任务">
            <div className="auto__grouphead">
              <span className="auto__gname">心跳长期任务</span>
              <span className="auto__gnum">{hbTasks.length}</span>
            </div>
            {!features || !features.heartbeat ? (
              <Unavailable feature="heartbeat" what="Heartbeat 服务" />
            ) : unavailable.heartbeat ? (
              <Unavailable feature={unavailable.heartbeat} what="Heartbeat 查询" />
            ) : (
              <>
                {hbStatus && (
                  <p className="ops__hint">
                    服务 {hbStatus.enabled ? '已启用' : '未启用'} · 活跃 {hbStatus.tasks?.active ?? 0} ·
                    暂停 {hbStatus.tasks?.paused ?? 0} · 已取消 {hbStatus.tasks?.cancelled ?? 0} ·
                    在途检查 {hbStatus.inflight_checks ?? 0}
                  </p>
                )}
                {hbTasks.length === 0 ? (
                  <OpsEmpty>没有心跳任务。</OpsEmpty>
                ) : (
                  hbTasks.map((item) => {
                    const task = item.task
                    const status = item.status || task.status
                    const off = status === 'paused' || status === 'cancelled'
                    return (
                      <article key={task.task_id} className={`acard${off ? ' is-off' : ''}`}>
                        <div className="acard__top">
                          <span className="tag">长期任务 · 心跳</span>
                          <span className="acard__name" title={task.objective || task.title}>
                            {clip(task.title || task.objective, 46)}
                          </span>
                          <span className={`taskpill taskpill--${statusTone(status)}`}>
                            {statusText(status)}
                          </span>
                        </div>
                        <div className="acard__flow">
                          <div className="aflow">
                            <em>何时</em>
                            <b>下次检查 {formatTime(task.next_check_at)}</b>
                          </div>
                          <span className="aflow__arrow">→</span>
                          <div className="aflow">
                            <em>做什么</em>
                            <b>{clip(task.objective || task.title, 64)}</b>
                          </div>
                        </div>
                        <div className="acard__meta">
                          <span>上次检查 {formatTime(task.last_check_at)}</span>
                          {task.last_outcome && <span>结果 {task.last_outcome}</span>}
                          <span className="ops__spacer" />
                          <OpsActionButton
                            variant="primary"
                            onClick={() =>
                              void act(
                                () => api.heartbeatAction(task.task_id, 'run-now'),
                                '已请求立即检查一次',
                              )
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
                        {task.last_result_summary && (
                          <p className="ops__meta">最近摘要：{task.last_result_summary}</p>
                        )}
                        <details className="auto__more">
                          <summary>技术字段</summary>
                          <span>
                            task_id <code>{task.task_id}</code> · status={status} · 下次{' '}
                            {task.next_check_at ?? '—'}
                            {task.schedule_mode ? ` · schedule_mode=${task.schedule_mode}` : ''}
                            {item.config_version !== undefined ? ` · config_version=${item.config_version}` : ''}
                          </span>
                        </details>
                      </article>
                    )
                  })
                )}
              </>
            )}
          </section>
        </div>

        <aside className="auto__side">
          <section className="auto__sidecard" aria-label="待你决定">
            <span className="auto__sidetitle">
              <Icon name="sparkles" size={14} /> 待你决定 · 主动服务
            </span>
            {!features || !features.proactive ? (
              <Unavailable feature="proactive" what="主动服务引擎" />
            ) : unavailable.proactive ? (
              <Unavailable feature={unavailable.proactive} what="主动决策查询" />
            ) : pendingDecisions.length === 0 ? (
              <OpsEmpty>没有等待你决定的主动决策。</OpsEmpty>
            ) : (
              pendingDecisions.map((item) => (
                <article key={item.decision_id} className="dcard">
                  <div className="dcard__top">
                    <span className="tag">{item.decision ?? '决策'}</span>
                    <span className={`taskpill taskpill--${decisionTone(item.status)}`}>
                      {decisionStatusText(item.status)}
                    </span>
                    {item.priority && <span className="ops__meta">优先级 {item.priority}</span>}
                    <span className="ops__meta">{formatTime(item.created_at)}</span>
                  </div>
                  <p className="dcard__text">{item.reason ?? '（后端未给出原因说明）'}</p>
                  {item.suggestion && <p className="ops__meta">建议：{item.suggestion}</p>}
                  <div className="dcard__actions">
                    <button
                      type="button"
                      className="btn btn--primary btn--tiny"
                      disabled
                      title="后端暂无决策批准接口"
                    >
                      批准
                    </button>
                    <button
                      type="button"
                      className="btn btn--ghost btn--tiny"
                      disabled
                      title="后端暂无决策忽略接口"
                    >
                      忽略
                    </button>
                    <span className="ops__meta">决策目前只读：后端尚未提供批准 / 忽略接口。</span>
                  </div>
                  <details className="auto__more">
                    <summary>技术字段</summary>
                    <span>
                      decision_id <code>{item.decision_id}</code> · 触发 {item.trigger_id ?? '—'} · 来源{' '}
                      {item.decision_source ?? '—'} · 状态 {item.status ?? '—'}
                      {item.requires_approval ? ' · 需人工批准' : ''}
                    </span>
                  </details>
                </article>
              ))
            )}
            {proStatus && (
              <p className="ops__meta">
                决策总数 {proStatus.decisions_total} · 按状态{' '}
                {Object.entries(proStatus.by_status)
                  .map(([key, value]) => `${key}=${value}`)
                  .join(' / ') || '—'}
              </p>
            )}
            {features?.proactive && !unavailable.proactive && settledDecisions.length > 0 && (
              <details className="auto__more">
                <summary>已处理的决策（{settledDecisions.length}）</summary>
                {settledDecisions.map((item) => (
                  <div key={item.decision_id} className="arow">
                    <span className="arow__k">
                      <span className="tag">{item.decision ?? '决策'}</span>
                    </span>
                    <span className="arow__txt" title={item.reason ?? ''}>
                      {item.reason ?? '（无原因说明）'}
                    </span>
                    <span className="arow__t">{decisionStatusText(item.status)}</span>
                  </div>
                ))}
              </details>
            )}
          </section>

          <section className="auto__recent" aria-label="最近发生">
            <span className="auto__sidetitle">
              <Icon name="activity" size={14} /> 最近发生
            </span>
            {timeline.length === 0 ? (
              <OpsEmpty>还没有触发记录。</OpsEmpty>
            ) : (
              timeline.map((event) => (
                <div key={event.key} className="arow">
                  <span className="arow__k">
                    <span className="tag">{event.kind}</span>
                  </span>
                  <span className="arow__txt" title={event.text}>
                    {event.text}
                  </span>
                  <span className="arow__t">
                    {formatClock(event.at, { withSeconds: false, monthDay: true, empty: '—' })}
                  </span>
                </div>
              ))
            )}
          </section>
        </aside>
      </div>
    </div>
  )
}
