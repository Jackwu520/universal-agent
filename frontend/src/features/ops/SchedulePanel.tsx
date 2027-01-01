import { useEffect, useRef, useState } from 'react'

import { api, ApiError, errorText, isEndpointUnavailable, isFeatureUnavailable } from '../../core/api/client'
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
  scheduleTotal: number
  moreSchedules: boolean
  triggers: TriggerView[]
  rules: EventRuleView[]
  ruleTriggers: TriggerView[]
  hbStatus: HeartbeatStatusView | null
  hbTasks: HeartbeatTaskDetail[]
  proStatus: ProactiveStatusView | null
  decisions: ProactiveDecisionView[]
  unavailable: Record<string, string>
}

function isDenied(err: unknown) {
  return err instanceof ApiError && (err.status === 401 || err.status === 403)
}

function checkAccess(err: unknown) {
  if (isDenied(err)) throw err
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
  canResume = true,
  onAction,
}: {
  status?: string
  busy: boolean
  cancelDone?: boolean
  canResume?: boolean
  onAction: (action: 'pause' | 'resume' | 'cancel') => void
}) {
  return (
    <>
      <OpsActionButton onClick={() => onAction('pause')} disabled={busy || status !== 'active'}>
        暂停
      </OpsActionButton>
      <OpsActionButton onClick={() => onAction('resume')} disabled={busy || !canResume || status !== 'paused'}>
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
  return strField(raw.name) || strField(item.payload?.name) || strField(raw.title) || strField(raw.label)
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

async function changeSchedule(id: string, action: 'pause' | 'resume' | 'cancel') {
  const receipt = await api.scheduleAction(id, action)
  const plan = receipt?.schedule as ScheduleView | undefined
  const confirmed = action === 'cancel'
    ? receipt?.cancelled === true && receipt.schedule_id === id
    : plan?.id === id && plan.status === (action === 'pause' ? 'paused' : 'active')
  if (!confirmed) throw new Error('调度编号或状态与回执不符')
}

/** 侧栏和计划详情共用操作及状态约束。 */
function needsBinding(item: ScheduleView) {
  return (!item.kind || item.kind === 'schedule') && item.execution_bound !== true
}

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
      canResume={!needsBinding(item)}
      onAction={(action) =>
        void act(
          () => changeSchedule(item.id, action),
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
  if (item.kind === 'schedule') return item.payload?.new_session ? '新建会话执行一轮' : '在指定会话执行一轮'
  return '按计划触发'
}

function scheduleTime(iso: string, zone?: string) {
  const value = new Date(iso)
  if (!Number.isFinite(value.getTime())) return '时间无效'
  try {
    if (zone) return new Intl.DateTimeFormat('zh-CN', {
      timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).format(value)
  } catch { /* 本设备无法解析计划时区，显式回退到 UTC。 */ }
  return `${value.toISOString().slice(0, 19).replace('T', ' ')} UTC`
}

export function ScheduleWhen({ item }: { item: ScheduleView }) {
  const raw = item as Record<string, unknown>
  const timing = (raw.timing ?? {}) as Record<string, unknown>
  const expr = ['rrule', 'cron', 'expression', 'every']
    .map((key) => timing[key])
    .find((value) => typeof value === 'string') as string | undefined
  const zone = item.timezone || '时区未提供'
  const next = needsBinding(item) && (item.status === 'active' || item.status === 'paused')
    ? (item.execution_bound === false ? '执行目录未绑定，无法运行，请在原会话重建计划'
      : item.status === 'paused' ? '旧服务未提供目录绑定，已暂停，请检查服务版本后再恢复'
      : '旧服务未提供目录绑定，无法核实执行权限，请暂停并检查服务版本')
    : item.status === 'active'
    ? (item.next_fire_at ? `下次 ${scheduleTime(item.next_fire_at, item.timezone)}` : '下次时间未给出')
    : item.status === 'paused' ? '已暂停，恢复后按错过策略处理'
    : item.status === 'completed' || item.status === 'cancelled' ? '无下次执行' : '下次执行待确认'
  return `${zone} · ${next}${expr ? ` · ${clip(expr, 42)}` : ''}`
}

function missedPolicy(item: ScheduleView) {
  switch (item.missed_policy) {
    case 'coalesce': return '合并为最近一次'
    case 'skip': return item.missed_grace_seconds == null ? '超出宽限期跳过' : `延迟超过 ${item.missed_grace_seconds} 秒则跳过`
    case 'catch_up': return item.catch_up_limit == null ? '限量补跑' : `按顺序补跑最近 ${item.catch_up_limit} 次`
    default: return '策略未提供'
  }
}

const resultLabels: Record<string, string> = {
  prompt_queued: '仅已排队，执行结果未知', turn_completed: '会话轮次已完成',
  turn_interrupted: '会话轮次中断', turn_blocked: '轮次受阻', turn_error: '轮次出错',
  turn_max_tokens: '达到输出上限', turn_no_turn: '未启动轮次', turn_forked: '轮次已分支，结果待核实',
  busy: '目标会话忙，未投递', readonly: '目标只读', not_found: '目标不存在',
  unavailable: '执行端不可用', workspace_mismatch: '无法确认会话授权或项目目录，未投递',
  turn_tools_failed: '有工具未成功，请核实是否已产生部分变更',
  no_scheduled_host: '没有可用的受控执行端，未投递', unbound_workspace: '计划未绑定执行目录，未投递',
  unbound_session: '会话未授权', invalid_source: '来源会话不可用', missing_prompt: '缺少执行内容',
  max_runs_reached: '已达触发上限', delivery_unconfirmed: '投递结果待核实',
  superseded_by_retention: '积压超限，已跳过', stale_trigger: '计划已变更，本次取消',
}

function triggerResult(trigger: TriggerView) {
  if (trigger.delivery === 'legacy_unknown') return '旧记录待核实，不自动重投'
  if (trigger.delivery === 'unconfirmed') return '已认领，结果待核实，不自动重投'
  if (trigger.delivery === 'waiting_approval') return trigger.status === 'pending'
    ? `等待本次审批，请在审批中心核对触发编号 ${trigger.id}` : '回执不一致，待核实'
  if (trigger.delivery === 'in_flight') return '处理中，尚无回执'
  if (trigger.delivery === 'waiting') return '等待投递'
  if (trigger.detail === 'turn_completed' && trigger.status !== 'processed') return '回执不一致，待核实'
  if (trigger.detail && Object.hasOwn(resultLabels, trigger.detail)) return resultLabels[trigger.detail]
  switch (trigger.status) {
    case 'processed': return '已处理，未提供执行结果'
    case 'pending': return '尚无执行回执'
    case 'skipped': return '已跳过'
    case 'failed': return '处理失败'
    case 'cancelled': return '本次已取消'
    default: return '结果未知'
  }
}

export function ScheduleResult({ item }: { item: ScheduleView }) {
  const trigger = item.last_trigger
  const skipped = item.last_skipped_at && `最近一次到期已按策略跳过（${scheduleTime(item.last_skipped_at, item.timezone)}）`
  if (!trigger) {
    if (item.history_unavailable) return [skipped, '上次回执不可用（旧版、已裁剪或无权查看）'].filter(Boolean).join(' · ')
    return skipped || (item.last_trigger === null ? '尚未触发' : '后端未提供单项结果')
  }
  const count = trigger.missed_count ?? 0
  const when = trigger.processed_at || trigger.scheduled_for
  return [skipped, triggerResult(trigger),
    when && `${trigger.processed_at ? '结算' : '计划'} ${scheduleTime(when, item.timezone)}`,
    count > 1 && `合并${trigger.missed_count_lower_bound ? '至少 ' : ' '}${count} 次`,
    trigger.schedule_version && trigger.schedule_version !== item.version && `来自 v${trigger.schedule_version}`,
  ].filter(Boolean).join(' · ')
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
      text: `${item.trigger_reason || '触发'} · ${triggerResult(item)}`,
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
  const [dismissed, setDismissed] = useState<unknown>(null)
  const [localError, setLocalError] = useState<string | null>(null)
  const [showCreate, setShowCreate] = useState(false)

  const [includeDone, setIncludeDone] = useState(false)
  const [remText, setRemText] = useState('')
  const [remDue, setRemDue] = useState('')
  const [remKind, setRemKind] = useState<'once' | 'recurring'>('once')
  const [remInterval, setRemInterval] = useState('')
  const loadedDone = useRef(false)
  const writing = useRef(false)
  const [schedulePages, setSchedulePages] = useState(1)

  const { data, error, loading, reload, refreshIfIdle, invalidate } = useLoader<ScheduleData>(async () => {
    const result: ScheduleData = {
      info: null,
      reminders: [],
      remFeatureError: null,
      schedules: [],
      scheduleTotal: 0,
      moreSchedules: false,
      triggers: [],
      rules: [],
      ruleTriggers: [],
      hbStatus: null,
      hbTasks: [],
      proStatus: null,
      decisions: [],
      unavailable: {},
    }
    // 各区块单独降级；任一读取失权时立即让整个快照失效，不等待其它慢请求。
    const loadReminders = async () => {
      try {
        const res = await api.reminders(includeDone)
        result.reminders = res.items
      } catch (err) {
        checkAccess(err)
        if (isFeatureUnavailable(err) || isEndpointUnavailable(err)) result.remFeatureError = 'reminders'
        else result.remFeatureError = errorText(err)
      }
    }

    const loadUa2 = async (runtime: RuntimeInfo) => {
      const features = runtime.features
      const missing: Record<string, string> = {}
      if (features.scheduler) {
        const plans = async () => {
          const entries = new Map<string, ScheduleView>()
          let cursor: string | undefined
          for (let page = 0; page < schedulePages; page++) {
            const res = await api.schedules({ limit: 50, includeCancelled: true, cursor })
            if (!Array.isArray(res.items)) throw new Error('调度列表格式不完整')
            for (const row of res.items) entries.set(row.id, row)
            result.scheduleTotal = res.total ?? entries.size
            cursor = res.next_cursor || undefined
            if (!cursor) break
          }
          result.moreSchedules = Boolean(cursor)
          return Array.from(entries.values())
        }
        await Promise.all([
          plans().then(items => { result.schedules = items }).catch(err => {
            checkAccess(err)
            missing.scheduler = errorText(err)
          }),
          api.triggers({ limit: 30 }).then(page => {
            if (!Array.isArray(page.items)) throw new Error('历史格式不完整')
            result.triggers = page.items
          }).catch(err => {
            checkAccess(err)
            missing.triggers = errorText(err)
          }),
        ])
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
          checkAccess(err)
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
          checkAccess(err)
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
          checkAccess(err)
          missing.proactive = errorText(err)
        }
      } else {
        missing.proactive = 'proactive'
      }
      result.unavailable = missing
    }

    const loadFeatures = async () => {
      try {
        result.info = await api.runtimeInfo()
        await loadUa2(result.info)
      } catch (err) {
        checkAccess(err)
        result.info = null
        if (!isEndpointUnavailable(err)) result.unavailable.runtime = errorText(err)
      }
    }
    await Promise.all([loadReminders(), loadFeatures()])
    return result
  }, { clearOnError: true })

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

  // useLoader 挂载时已取过一次，筛选和页数改变时从第一页重查，避免沿用旧授权快照。
  useEffect(() => {
    if (!loadedDone.current) {
      loadedDone.current = true
      return
    }
    void reload()
  }, [includeDone, schedulePages, reload])

  useEffect(() => {
    const refresh = () => { if (!document.hidden && !writing.current) refreshIfIdle() }
    window.addEventListener('focus', refresh)
    document.addEventListener('visibilitychange', refresh)
    const timer = window.setInterval(refresh, 30000)
    return () => {
      window.removeEventListener('focus', refresh)
      document.removeEventListener('visibilitychange', refresh)
      window.clearInterval(timer)
    }
  }, [refreshIfIdle])

  const act = async (fn: () => Promise<unknown>, okText: string) => {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setNotice(null)
    setLocalError(null)
    try {
      await fn()
      setNotice(okText)
    } catch (err) {
      if (isDenied(err) || (err instanceof ApiError && err.status === 404)) invalidate()
      setLocalError(`操作未确认，已请求最新状态，请核实后再操作。${errorText(err)}`)
    } finally {
      await reload()
      writing.current = false
      setBusy(false)
    }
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
  const shownError = error && error !== dismissed ? errorText(error) : localError

  return (
    <div className="ops__pane">
      <OpsError error={shownError} onDismiss={() => { setLocalError(null); setDismissed(error) }} />
      <OpsNotice notice={notice} onDismiss={() => setNotice(null)} />

      <div className="auto__stats" aria-label="自动化概览">
        <div className="astat">
          <b className={activeCount ? 'is-run' : ''}>{activeCount}</b>
          <span>已启用{data?.moreSchedules ? '（已加载）' : ''}</span>
        </div>
        <div className="astat">
          <b>{pausedCount}</b>
          <span>已暂停</span>
        </div>
        <div className="astat">
          <b>{nextAt ? formatClock(nextAt, { withSeconds: false, monthDay: true, empty: '—' }) : '—'}</b>
          <span>下次触发（本机时间）</span>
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
            <OpsActionButton onClick={refreshIfIdle} disabled={busy || loading}>刷新自动化</OpsActionButton>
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
                    disabled={busy || loading}
                    onChange={(event) => setIncludeDone(event.target.checked)}
                  />
                  显示已完成
                </label>
              )}
            </div>
            {remFeatureError && remFeatureError !== 'reminders' ? (
              <OpsEmpty>提醒查询失败：{remFeatureError}</OpsEmpty>
            ) : remFeatureError ? (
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
              <span className="auto__gnum">{schedules.length}{data?.moreSchedules && ` / ${data.scheduleTotal}`}</span>
              {features && (
                <span className="ops__hint">
                  {features.scheduler ? '统一调度引擎可用' : '当前后端未装配统一调度引擎'}
                </span>
              )}
            </div>
            {unavailable.runtime ? (
              <OpsEmpty>能力查询失败：{unavailable.runtime}</OpsEmpty>
            ) : !features || !features.scheduler ? (
              <Unavailable feature="scheduler" what="统一调度引擎" />
            ) : unavailable.scheduler ? (
              <OpsEmpty>调度查询失败：{unavailable.scheduler}</OpsEmpty>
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
                        {item.status === 'active' ? '已启用' : item.status === 'completed' ? '调度已结束' : statusText(item.status)}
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
                      <span>错过时：{missedPolicy(item)}</span>
                      {item.fire_count != null && <span>已触发 {item.fire_count} 次</span>}
                      <span className="ops__spacer" />
                      <ScheduleActions item={item} busy={busy || loading} act={act} />
                    </div>
                    <div className="acard__meta"><span>最近结果：<ScheduleResult item={item} /></span></div>
                    {item.kind === 'schedule' && item.execution_bound === true && (
                      <div className="acard__meta"><span>写入和执行命令须逐次确认，不沿用会话授权。</span></div>
                    )}
                    <details className="auto__more">
                      <summary>技术字段</summary>
                      <span>
                        id <code>{item.id}</code> · kind={item.kind ?? '—'} · status={item.status ?? '—'}
                        {item.scope ? ` · scope=${item.scope}` : ''}
                        {item.timezone ? ` · timezone=${item.timezone}` : ''}
                        {item.version !== undefined ? ` · version=${item.version}` : ''}
                        {item.last_trigger && <> · 上次触发 <code>{item.last_trigger.id}</code></>}
                        {item.last_trigger?.delivery_session_id && <> · 实际会话 <code>{item.last_trigger.delivery_session_id}</code></>}
                      </span>
                    </details>
                  </article>
                )
              })
            )}
            {data?.moreSchedules && <OpsActionButton disabled={loading || busy} onClick={() => setSchedulePages(n => n + 1)}>加载更多调度</OpsActionButton>}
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
            {unavailable.triggers && <OpsEmpty>调度历史暂不可用：{unavailable.triggers}</OpsEmpty>}
            {timeline.length === 0 && !unavailable.triggers ? (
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
