import { useEffect, useState } from 'react'

import { api, ApiError } from '../../core/api/client'
import type { TaskExecutionTrace, TaskHistoryEntry } from '../../core/contracts/types'
import { TRACE_END, TRACE_OUTCOME, TRACE_TOOL } from './taskService'

const ACTIONS = new Map(Object.entries({
  create: '创建任务', activate: '激活任务', bind_session: '绑定会话',
  amend_brief: '修改要求', reject_brief_change: '拒绝变更',
  set_plan: '设置计划', replan: '重新规划', start_step: '启动步骤',
  advance_step: '步骤完成', advance_step_declared: '声明步骤完成', evidence_advance: '依据证据推进',
  fail_step: '步骤失败', recover: '重启后标记结果未知', child_result: '收到子任务结果',
  await_approval: '等待审批', release_approval: '审批等待结束',
  dispatch_first_execution: '首次派发', dispatch_steps: '派发计划步骤',
  dispatch_approval: '批准后新派一轮', extend_rounds: '追加任务轮数',
  dispatch_interrupted: '派发中断，需核对结果',
  run_state: '更新运行状态', notify_state: '更新通知状态', complete: '记录核验结论',
  pause: '暂停任务', resume: '恢复任务', cancel: '取消任务', archive: '归档任务',
}))
const ACTORS = new Map(Object.entries({ system: '系统', model: '模型', user: '用户' }))

/** 由详情轮询更新，不依赖本机操作历史，也不自行拉取会话或变更全文。 */
export function ExecutionTrace({ trace }: { trace?: TaskExecutionTrace }) {
  const [expanded, setExpanded] = useState(false)
  if (!trace) return <p className="taskdetail__faint">主会话执行记录暂不可用。</p>
  if (!trace.turns.length) return <p className="taskdetail__faint">主会话中暂无可明确归属本任务的轮次。</p>
  return (
    <section className="taskdetail__section taskhistory">
      <button type="button" className="btn btn--ghost btn--tiny" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        {expanded ? '收起执行记录' : '查看执行记录'}
      </button>
      {expanded && <>
        <p className="taskdetail__faint">仅主会话 · 最新轮次在前 · 序号对应会话日志，工具成功不代表任务通过核验。</p>
        {trace.truncated && <p className="taskdetail__faint">记录已截取：最多显示最近 10 轮，每轮最后 10 次调用。</p>}
        <ol aria-label="主会话执行记录">
          {[...trace.turns].reverse().map(row => (
            <li key={row.turn}>
              <span>第 {row.turn} 轮</span>
              <span>{row.end_reason === null ? '未见明确收尾' : TRACE_END[row.end_reason]}</span>
              {!row.tools.length && <span>无可核对的工具调用</span>}
              {row.tools.map(call => (
                <div key={call.call_seq} style={{ flexBasis: '100%' }}>
                  步骤 {call.step} · {TRACE_TOOL[call.tool]} · {TRACE_OUTCOME[call.outcome]}
                  <div className="taskdetail__faint">
                    调用 #{call.call_seq}{call.result_seq !== null && ` → 结果 #${call.result_seq}`}
                    {call.change_id && <> · 关联变更 <code>{call.change_id}</code></>}
                  </div>
                </div>
              ))}
            </li>
          ))}
        </ol>
        <p className="taskdetail__faint">变更号仅表示记录关联，不代表文件当前状态。没有变更号也不能排除写入。</p>
      </>}
    </section>
  )
}

/** 仅在用户展开时访问现有本机历史端点；按任务和修订隔离在途请求。 */
export function TaskHistory({ taskId, revision }: { taskId: string; revision: number | null }) {
  const [expanded, setExpanded] = useState(false)
  return (
    <section className="taskdetail__section taskhistory">
      <button type="button" className="btn btn--ghost btn--tiny" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        {expanded ? '收起任务记录' : '查看任务记录'}
      </button>
      {expanded && <HistoryRows key={`${taskId}:${revision}`} taskId={taskId} />}
    </section>
  )
}

function HistoryRows({ taskId }: { taskId: string }) {
  const [rows, setRows] = useState<TaskHistoryEntry[]>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    void api.taskHistory(taskId, controller.signal).then(({ history }) => {
      if (controller.signal.aborted) return
      if (!Array.isArray(history) || !history.every(row => row && typeof row.at === 'string' &&
        typeof row.actor === 'string' && typeof row.action === 'string')) throw new Error('任务记录格式异常')
      // 不保存、透传或渲染原始 detail/reason（可能包含工具参数）。
      setRows(history.map(({ actor, action, at }) => ({ actor, action, at })).reverse())
    }).catch(err => {
      if (!controller.signal.aborted) setError(err instanceof ApiError && [401, 403, 404].includes(err.status)
        ? '当前设备无权访问或记录不存在。' : '记录暂不可读，请稍后重试。')
    })
    return () => controller.abort()
  }, [taskId, attempt])
  if (error) return (
    <div role="alert" className="err">无法读取本机任务记录：{error}
      <button type="button" className="btn btn--tiny" onClick={() => {
        setError('')
        setAttempt(value => value + 1)
      }}>重试读取记录</button>
    </div>
  )
  if (!rows) return <p>正在读取任务记录…</p>
  if (!rows.length) return <p>暂无任务记录。</p>
  return (
    <>
      <p className="taskdetail__faint">最近 {rows.length} 条 · 最新在前 · 最多保留 200 条</p>
      <ol aria-label="任务记录">
        {rows.map(({ action, actor, at }, index) => (
          <li key={`${at}-${index}`}>
            <span>{ACTIONS.get(action) ?? action}</span>
            <span>{ACTORS.get(actor) ?? actor}</span>
            <time dateTime={at}>{Number.isFinite(Date.parse(at)) ? new Date(at).toLocaleString('zh-CN') : '时间未知'}</time>
          </li>
        ))}
      </ol>
    </>
  )
}
