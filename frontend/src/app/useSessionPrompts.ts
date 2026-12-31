import { useCallback, useEffect, useRef, useState } from 'react'

import { ApiError, api, errorText } from '../core/api/client'
import type { ApprovalRecordView, ApprovalRequest, ApprovalStatus, PendingQuestion, PermissionMode, SessionDetail } from '../core/contracts/types'
import {
  approvalExpired, approvalMetaFromEvents, approvalStatusLabel, canRememberApproval, enrichApprovals,
  isRecordApproval, needsLegacyMeta, readApprovalRows, type ApprovalCheck as Check, type ApprovalRef,
} from '../core/state/approval'
import { useOwner } from '../features/auth/ownerContext'
import { lastPermission, readPermission } from './urlState'

export type SessionSelection = { id: string; signal: AbortSignal }

type Options = {
  session: SessionSelection | null
  streaming: boolean
  setError: (message: string | null) => void
}

// 后端 decide 优先按授权记录 id 解析。群聊成员可能有相同的工具调用编号。
const decisionId = (item: ApprovalRequest) => item.id || item.tool_call_id

// 只保留核对身份需要的字段。普通审批兼容旧服务省略实例号；定时审批不得换号或丢号。
const reference = ({ id, session_id, task_id, version, tool, tool_call_id, requested_at, timeout_at, schedule_trigger_id }: ApprovalRef) =>
  ({ id, session_id, task_id, version, tool, tool_call_id, requested_at, timeout_at, schedule_trigger_id: schedule_trigger_id ?? null })
const sameRecord = (a: ApprovalRef, b: ApprovalRef) => JSON.stringify(reference(a)) === JSON.stringify(reference(b))
const denied = (err: unknown) => err instanceof ApiError && [401, 403, 404].includes(err.status)
const legacyKey = (view: SessionSelection, item: ApprovalRequest) => JSON.stringify([view.id, decisionId(item)])
const legacyRef = (item: ApprovalRequest) => JSON.stringify([item.id, item.session_id, item.output_session,
  item.tool_call_id, item.tool, item.task_id, item.requested_at, item.timeout_at, item.danger, item.arguments])

// 与现有的 owner 防重集合同寿命。重配仅带回未确认的记录引用，不保留参数或决定内容。
type PendingWrites = {
  busy: Set<string>; unresolved: Map<string, ApprovalRef>; finished: Set<string>
  submitted: Map<string, ApprovalRef>; hidden: Set<string>
  legacyBusy: Set<string>; legacyUnknown: Set<string>
}
const recovery = new WeakMap<Set<string>, PendingWrites>()
function pendingWrites(submitted: Set<string>): PendingWrites {
  let state = recovery.get(submitted)
  if (!state) {
    state = { busy: new Set(), unresolved: new Map(), finished: new Set(), submitted: new Map(), hidden: new Set(),
      legacyBusy: new Set(), legacyUnknown: new Set() }
    recovery.set(submitted, state)
  }
  return state
}

/** 两个视图只共享按主键提交的锁和回执；待办事实仍由服务端提供。 */
function useApprovalRecords(writes: PendingWrites, push: number, clearSession: () => void) {
  const [open, setOpen] = useState(false)
  const [selected, select] = useState<string | null>(null)
  const [rows, setRows] = useState<ApprovalRequest[] | null>(null)
  const [problem, setProblem] = useState('')
  const [notice, setNotice] = useState('')
  const [checks, setChecks] = useState(() => new Map<string, Check>(
    [...writes.unresolved].map(([id, target]) => [id, { target, phase: 'unknown' }]),
  ))
  const sequence = useRef(0)
  const authorized = useRef(0)
  const fetching = useRef<number | null>(null)
  const mounted = useRef(false)
  const invalidate = useCallback(() => { ++sequence.current }, [])
  const revoke = useCallback((error: unknown) => {
    // 两处展示都来自管理入口。拒绝后撤下旧参数，并使先前在途的两种列表响应失效。
    clearSession()
    invalidate()
    fetching.current = null
    setRows(null)
    select(null)
    setProblem(error instanceof ApiError && error.status === 403
      ? '此入口需要本机管理权限，请在已授权的本机工作台处理。'
      : '审批对象不可见或登录已过期，请刷新核对。')
  }, [clearSession, invalidate])
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const refresh = useCallback(async () => {
    const order = ++sequence.current
    fetching.current = order
    const started = Date.now()
    try {
      const items = readApprovalRows(await api.approvalRecords(), started, 'inbox')
      if (sequence.current !== order) return
      authorized.current = order
      setProblem('')
      setRows(items)
    } catch (err) {
      // 关闭只作废展示。相同身份收到拒权时，除非已有更新的成功读取，仍须清除会话副本。
      if (mounted.current && denied(err) && order > authorized.current) { revoke(err); return }
      if (sequence.current !== order) return
      setRows(null)
      setProblem(`无法读取审批中心：${errorText(err)}`)
    } finally {
      if (fetching.current === order) fetching.current = null
    }
  }, [revoke])

  useEffect(() => {
    if (!open) return
    // 避免 StrictMode 的试挂载与同一帧连续推送重复派发读取。
    const initial = window.setTimeout(() => void refresh(), 0)
    const tick = () => { if (document.visibilityState === 'visible' && fetching.current === null) void refresh() }
    const timer = window.setInterval(tick, 8000)
    window.addEventListener('online', tick)
    document.addEventListener('visibilitychange', tick)
    return () => {
      invalidate()
      window.clearTimeout(initial)
      window.clearInterval(timer)
      window.removeEventListener('online', tick)
      document.removeEventListener('visibilitychange', tick)
    }
  }, [open, push, refresh, invalidate])

  const visible = useCallback((item: ApprovalRequest) => {
    if (approvalExpired(item)) return false
    const id = decisionId(item)
    if (writes.finished.has(id) || writes.hidden.has(id)) return false
    const expected = writes.submitted.get(id)
    return !expected || (isRecordApproval(item) && sameRecord(expected, item))
  }, [writes])

  function status(item: ApprovalRecordView): Check | undefined {
    return checks.get(item.id)
  }

  function update(target: ApprovalRef, phase?: Check['phase']) {
    setChecks(prev => {
      const next = new Map(prev)
      if (phase) next.set(target.id, { target: reference(target), phase })
      else next.delete(target.id)
      return next
    })
  }

  function finish(target: ApprovalRef, actual: ApprovalStatus, checked: boolean) {
    writes.finished.add(target.id)
    writes.unresolved.delete(target.id)
    writes.submitted.delete(target.id)
    writes.hidden.delete(target.id)
    update(target)
    select(current => current === target.id ? null : current)
    setNotice(`${checked ? '回查结果' : '服务器已记录'}：${approvalStatusLabel(actual)} · ${target.id}。审批状态不代表工具执行结果。`)
  }

  // POST 不确定只查原记录。不从队列消失推断成功，不将另一端的决定当本端成功。
  async function resolve(target: ApprovalRef, approved?: boolean): Promise<boolean> {
    const { id, version } = target
    if (!mounted.current || writes.finished.has(id)) return false
    if (writes.busy.has(id)) {
      if (approved === undefined) setNotice('上次请求尚未结束，请稍后重新核对。')
      return false
    }
    if (approved !== undefined && writes.unresolved.has(id)) return false
    writes.busy.add(id)
    writes.submitted.set(id, reference(target))
    writes.unresolved.set(id, reference(target))
    setNotice('')
    try {
      if (approved !== undefined) {
        update(target, 'saving')
        try {
          const receipt = await api.decideRecord(id, version, approved)
          if (!mounted.current) return false
          if (receipt?.resolved === true && receipt.approval_id === id) {
            finish(target, approved ? 'approved' : 'rejected', false)
            return true
          }
        } catch (err) {
          // 即使是 2xx 非 JSON、409 或明确报错，也只通过原编号核对。
          if (mounted.current && denied(err)) revoke(err)
        }
      }
      if (!mounted.current) return false
      update(target, 'checking')
      const started = Date.now()
      const [current] = readApprovalRows(await api.approvalRecords(id), started, 'exact')
      if (!mounted.current) return false
      if (!isRecordApproval(current) || !sameRecord(current, target)) {
        throw new Error('服务端返回了不同的审批对象或版本')
      }
      if (current.status !== 'pending') {
        finish(target, current.status, true)
      } else if (!approvalExpired(current) && current.timeout_at) {
        writes.unresolved.delete(id)
        writes.hidden.delete(id)
        update(target)
        setNotice(`回查结果：${id} 仍待审批，请重新核对后手动决定。`)
      } else {
        throw new Error('无法确认有效期限')
      }
    } catch (err) {
      if (mounted.current) {
        if (denied(err)) {
          writes.hidden.add(id)
          revoke(err)
        }
        update(target, 'unknown')
        setNotice(`尚未确认 ${id} 的决定。请重新核对，未再次提交。`)
      }
    } finally {
      writes.busy.delete(id)
    }
    return false
  }

  const pending = rows?.filter(isRecordApproval).filter(visible) ?? []
  return {
    open, selected, select, refresh, problem, notice, status, visible, revoke,
    rows: pending, loading: rows === null && !problem,
    outstanding: [...checks.values()].filter(check => !pending.some(item => item.id === check.target.id)),
    show: () => {
      select(null)
      if (open) { void refresh(); return }
      setProblem(''); setRows(null); setOpen(true)
    },
    close: () => { invalidate(); setOpen(false); select(null); setRows(null) },
    dismiss: () => setNotice(''),
    recheck: (target: ApprovalRef) => resolve(target),
    submit: (target: ApprovalRecordView, approved: boolean) => {
      if (!visible(target) || target.status !== 'pending' || (approved && !target.timeout_at)) return Promise.resolve(false)
      return resolve(reference(target), approved)
    },
  }
}

// 信号只标识这一次打开，A → B → A 也不会复用。写请求不会因切换而重发。
export function useSessionPrompts({ session, streaming, setError }: Options) {
  const owner = useOwner()
  // 只有用户在权限选择器中的显式选择才是新会话的默认值。
  const [preferredPermission, setPreferredPermission] = useState(readPermission)
  const [sessionPermission, setSessionPermission] = useState<PermissionMode | null>(null)
  const permission = sessionPermission ?? preferredPermission
  const choiceRevision = useRef(0)
  const choosePermission = useCallback((value: PermissionMode) => {
    choiceRevision.current++
    setPreferredPermission(value)
    setSessionPermission(value)
    try {
      localStorage.setItem('ua.permission', value)
    } catch {
      // 浏览器禁用持久存储时保留当前页的显式选择。
    }
  }, [])
  const [submitted] = useState(() => owner?.submittedApprovals ?? new Set<string>())
  const [writes] = useState(() => pendingWrites(submitted))
  const [legacyPhases, setLegacyPhases] = useState(() => new Map<string, Check['phase']>(
    [...writes.legacyUnknown].map(key => [key, 'unknown']),
  ))
  // owner 只复用未决编号；完整旧快照的比对限定在本次挂载，不跨设备保存参数。
  const deciding = useRef(new Map<string, { phase: Check['phase']; identity?: string }>(
    [...legacyPhases].map(([key, phase]) => [key, { phase }]),
  ))
  const updateLegacy = useCallback(() => {
    setLegacyPhases(new Map([...deciding.current].map(([id, entry]) => [id, entry.phase])))
  }, [])
  const confirmed = useRef(new Set<string>())
  const answering = useRef(new Set<string>())
  const approvalRead = useRef(0)
  const questionRead = useRef(0)
  const [approvals, setApprovals] = useState<ApprovalRequest[] | null>(null)
  const [questions, setQuestions] = useState<PendingQuestion[]>([])
  const [dismissed, dismiss] = useState<string | null>(null)
  const [push, refreshApprovals] = useState(0)
  const accessEpoch = useRef(0)
  const clearSession = useCallback(() => {
    ++approvalRead.current
    ++accessEpoch.current
    setApprovals([])
  }, [])
  const inbox = useApprovalRecords(writes, push, clearSession)
  const { visible, revoke } = inbox
  const requestApprovalRefresh = useCallback(() => refreshApprovals(value => value + 1), [])
  const [initialCount, setInitialCount] = useState<number | null>(null)
  const initialized = useRef(false)
  const ready = initialCount !== null
  const interval = streaming ? 900 : 3000

  const resetPrompts = useCallback(() => {
    initialized.current = false
    setSessionPermission(null)
    confirmed.current.clear()
    setInitialCount(null)
    setApprovals(null)
    setQuestions([])
    dismiss(null)
  }, [])

  // 首份详情恢复权限与待办占位。之后只信专用列表，不让旧详情复活已处理项，
  // 也不让后台刷新把用户刚刚收紧的权限切回历史档位。
  const seedPrompts = useCallback((detail: SessionDetail) => {
    if (initialized.current) return
    initialized.current = true
    const recorded = lastPermission(detail.events)
    if (recorded) setSessionPermission(current => current ?? recorded)
    const pending = detail.pending_approvals
    setInitialCount(Array.isArray(pending) ? pending.length : pending ?? 0)
    setQuestions(detail.pending_questions ?? [])
  }, [])

  // 定时和推送合并在途 GET；显式回查可以抢占旧读取。任何列表请求本身都不提交决定。
  const reading = useRef<{ signal: AbortSignal; seq: number; next?: () => void } | null>(null)
  const readApprovals = useCallback(async (view: SessionSelection) => {
    const seq = ++approvalRead.current
    reading.current = { signal: view.signal, seq }
    const stale = () => view.signal.aborted || seq !== approvalRead.current
    try {
      const started = Date.now()
      let list = readApprovalRows(await api.approvals(view.id), started, 'session', view.id)
      if (stale()) return
      if (list.some(needsLegacyMeta)) {
        try {
          const detail = await api.getSession(view.id, view.signal)
          if (stale()) return
          list = enrichApprovals(list, approvalMetaFromEvents(detail.events))
        } catch (error) {
          if (denied(error)) throw error
          // 旧后端无法补齐时仍可逐次人工确认，缺值不等于允许。
        }
      }
      if (stale()) return
      // 有明确成功回执时，紧跟着的档位切换或推送可能仍读到旧快照。
      // 列表追上回执后立即释放记录，不在客户端另建审批历史。
      const present = new Set(list.map(decisionId))
      for (const id of confirmed.current) if (!present.has(id)) confirmed.current.delete(id)
      list = list.filter(item => isRecordApproval(item) || !confirmed.current.has(decisionId(item)))
      setApprovals(list)
      return list
    } catch (error) {
      if (stale()) return
      if (denied(error)) revoke(error)
      else if (!(error instanceof ApiError)) {
        setApprovals([])
        setError(errorText(error))
      }
    } finally {
      if (reading.current?.seq === seq) {
        const next = reading.current.next
        reading.current = null
        if (next && !stale()) queueMicrotask(next)
      }
    }
  }, [revoke, setError])

  const checkLegacy = useCallback(async (view: SessionSelection, item: ApprovalRequest) => {
    const key = legacyKey(view, item)
    const entry = deciding.current.get(key)
    if (!entry || entry.phase === 'checking' || view.signal.aborted) return
    if (writes.legacyBusy.has(key)) {
      setError('上次决定尚在提交，请稍后重新核对。')
      return
    }
    entry.identity ??= legacyRef(item)
    entry.phase = 'checking'
    updateLegacy()
    const list = await readApprovals(view)
    const same = list?.filter(row => decisionId(row) === decisionId(item))
    if (!view.signal.aborted && same?.length === 1 && !isRecordApproval(same[0]) && visible(same[0]) &&
      legacyRef(same[0]) === entry.identity) {
      deciding.current.delete(key)
      writes.legacyUnknown.delete(key)
    } else entry.phase = 'unknown'
    updateLegacy()
  }, [readApprovals, visible, updateLegacy, writes, setError])

  const submitLegacyDecision = useCallback(async (
    view: SessionSelection, target: ApprovalRequest, approved: boolean, note?: string,
  ) => {
    const id = decisionId(target)
    const key = legacyKey(view, target)
    const epoch = accessEpoch.current
    if (view.signal.aborted || !visible(target) || deciding.current.has(key) || confirmed.current.has(id) ||
        writes.legacyUnknown.has(key) || writes.legacyBusy.has(key)) return false
    writes.legacyUnknown.add(key)
    writes.legacyBusy.add(key)
    deciding.current.set(key, { phase: 'saving', identity: legacyRef(target) })
    updateLegacy()
    submitted.add(key)
    try {
      const result = await api.decide(view.id, id, approved, note)
      if (view.signal.aborted) return false
      // 旧接口若仅有工具号，不能拿它和回执主键比较。两端都有主键则必须一致。
      if (result?.resolved === true && (!target.id || result.approval_id === undefined || result.approval_id === target.id)) {
        confirmed.current.add(id)
        deciding.current.delete(key)
        writes.legacyUnknown.delete(key)
        updateLegacy()
        setApprovals(prev => prev?.filter(item => isRecordApproval(item) || decisionId(item) !== id) ?? null)
        return accessEpoch.current === epoch
      }
      setError('审批未生效：后端未确认本次决定，正在重新核对审批状态')
    } catch (err) {
      if (view.signal.aborted) return false
      if (denied(err)) revoke(err)
      setError(errorText(err))
    } finally {
      writes.legacyBusy.delete(key)
      if (view.signal.aborted) {
        const entry = deciding.current.get(key)
        if (entry) {
          entry.phase = 'unknown'
          updateLegacy()
        }
      }
    }
    await checkLegacy(view, target)
    return false
  }, [submitted, visible, setError, checkLegacy, revoke, updateLegacy, writes])

  const readQuestions = useCallback(async (view: SessionSelection) => {
    const seq = ++questionRead.current
    try {
      const list = await api.questions(view.id)
      if (!view.signal.aborted && seq === questionRead.current) setQuestions(list)
    } catch {
      // 重查失败保留弹窗与已填答案。
    }
  }, [])

  // 刷新时可能已经没有 SSE，但服务端仍在等待。先恢复本会话档位再开始轮询。
  useEffect(() => {
    if (!session || !ready) return
    let active = true
    const poll = async () => {
      if (!active || session.signal.aborted) return
      const epoch = accessEpoch.current
      const list = await readApprovals(session)
      if (!active || !list || permission !== 'allow' || epoch !== accessEpoch.current) return
      for (const item of list) {
        // 仅兼容旧自动档，不允许降级处理已进入现代审批流程的记录。
        if (isRecordApproval(item) || !visible(item) || item.must_confirm !== false || submitted.has(legacyKey(session, item))) continue
        if (list.filter(row => decisionId(row) === decisionId(item)).length !== 1) continue
        void submitLegacyDecision(session, item, true, 'allowed by permission=allow')
      }
    }
    const tick = () => {
      if (reading.current?.signal !== session.signal) void poll()
    }
    if (reading.current?.signal === session.signal) reading.current.next = () => void poll()
    else void poll()
    const timer = window.setInterval(tick, interval)
    return () => { active = false; window.clearInterval(timer) }
  }, [session, ready, interval, permission, push, readApprovals, submitted, submitLegacyDecision, visible])

  useEffect(() => {
    if (!session || !ready) return
    const tick = () => void readQuestions(session)
    tick()
    const timer = window.setInterval(tick, interval)
    return () => window.clearInterval(timer)
  }, [session, ready, interval, readQuestions])

  // 队首到期不能阻塞后项，也不能等待下一次网络成功。只淘汰本地展示，不产生写操作。
  const [tick, setTick] = useState(0)
  const visibleApprovals = approvals?.filter(visible) ?? []
  const deadline = [...visibleApprovals, ...inbox.rows].reduce(
    (current, item) => Math.min(current, item.localDeadline ?? Infinity), Infinity,
  )
  useEffect(() => {
    const now = Date.now()
    if (!Number.isFinite(deadline)) return
    const delay = Math.max(0, Math.min(deadline - now + 1, 2147483647))
    const timer = window.setTimeout(() => setTick(value => value + 1), delay)
    return () => window.clearTimeout(timer)
  }, [deadline, tick])
  const head = visibleApprovals[0]
  const legacyPhase = session && head && !isRecordApproval(head)
    ? legacyPhases.get(legacyKey(session, head)) : undefined
  const decide = async (target: ApprovalRequest, approved: boolean, applyToSession: boolean) => {
    if (!session || session.signal.aborted || !visible(target)) return
    const epoch = accessEpoch.current
    const revision = choiceRevision.current
    const apply = applyToSession && approved && canRememberApproval(target)
    if (isRecordApproval(target)) {
      const accepted = await inbox.submit(target, approved)
      if (accepted && apply && target.session_id === session.id && !target.output_session && !session.signal.aborted &&
          epoch === accessEpoch.current && choiceRevision.current === revision) setSessionPermission('allow')
      return
    }
    const resolved = await submitLegacyDecision(session, target, approved, apply ? 'allowed for session' : undefined)
    if (resolved && !session.signal.aborted) {
      approvalRead.current++
      if (apply && choiceRevision.current === revision) setSessionPermission('allow')
      setError(null)
    }
  }

  const visibleQuestion = questions.find(item => item.question_id !== dismissed) ?? null
  const submitAnswers = async (answers: string[]) => {
    if (!session || session.signal.aborted || !visibleQuestion) return
    const id = visibleQuestion.question_id
    const key = `${session.id}:${id}`
    if (answering.current.has(key)) return
    answering.current.add(key)
    try {
      const receipt = await api.answerQuestion(session.id, id, answers)
      if (session.signal.aborted) return
      if (receipt?.resolved !== true || receipt.question_id !== id) {
        setError('回答未确认，正在重新核对待答问题')
        await readQuestions(session)
        return
      }
      questionRead.current++
      dismiss(hidden => hidden === id ? null : hidden)
      setQuestions(prev => prev.filter(item => item.question_id !== id))
      setError(null)
    } catch (err) {
      if (session.signal.aborted) return
      setError(errorText(err))
      await readQuestions(session)
    } finally {
      answering.current.delete(key)
    }
  }

  return {
    permission, preferredPermission, choosePermission,
    resetPrompts, seedPrompts, decide, submitAnswers, visibleQuestion,
    approvalInbox: inbox, approvals: visibleApprovals, approvalCount: approvals ? visibleApprovals.length : initialCount ?? 0,
    legacyPhase, recheckLegacy: () => { if (session && head && legacyPhase === 'unknown') void checkLegacy(session, head) },
    dismissQuestion: () => dismiss(visibleQuestion?.question_id ?? null),
    requestApprovalRefresh,
  }
}
