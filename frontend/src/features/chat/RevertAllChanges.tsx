import { useCallback, useEffect, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import { notifyChangesChanged, onChangesChanged } from '../../shared/bus'

/** 全部撤销结果里失败项的错误码 → 中文说明（后端 message 是英文，给用户看中文）。 */
const FAILURE_HINT: Record<string, string> = {
  FS_STALE_VERSION: '文件在变更之后又被修改过，请先确认文件内容再决定是否强制撤销',
  TOOL_FAILED: '变更已无法撤销（可能已撤销或备份缺失）',
}

/**
 * 会话级「全部撤销」入口：只读当前会话的变更台账，只有存在已应用变更时才出现。
 * 倒序逐个回滚，遇第一条失败即停并把剩余数量如实显示出来。
 */
export function RevertAllChanges({ sessionId }: { sessionId: string | null }) {
  const [applied, setApplied] = useState(0)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const [error, setError] = useState('')

  const refresh = useCallback(async () => {
    // 旧测试/旧后端的 api mock 可能没有该方法：有就查，没有就当没有可撤销项。
    if (!sessionId || typeof api.listChanges !== 'function') {
      setApplied(0)
      return
    }
    try {
      const result = await api.listChanges(sessionId)
      // 与服务端 revert-all 的目标集合一致：已应用且不是回滚动作自身登记的记录。
      setApplied(
        result.changes.filter((entry) => entry.status === 'applied' && entry.tool !== 'revert_change')
          .length,
      )
    } catch {
      setApplied(0)
    }
  }, [sessionId])

  useEffect(() => {
    setNote('')
    setError('')
    void refresh()
  }, [refresh])

  useEffect(() => {
    if (!sessionId) return
    return onChangesChanged((changed) => {
      if (!changed || changed === sessionId) void refresh()
    })
  }, [refresh, sessionId])

  const revertAll = async () => {
    if (!sessionId || busy || typeof api.revertAllChanges !== 'function') return
    setBusy(true)
    setNote('')
    setError('')
    try {
      const result = await api.revertAllChanges(sessionId)
      notifyChangesChanged(sessionId)
      if (result.failed) {
        const hint = FAILURE_HINT[result.failed.code] ?? result.failed.message
        setError(`已撤销 ${result.reverted.length} 项，剩余 ${result.remaining} 项未撤销：${hint}`)
      } else {
        setNote(result.reverted.length > 0 ? `已撤销 ${result.reverted.length} 项变更` : '没有可撤销的变更')
      }
      await refresh()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  if (applied === 0 && !note && !error) return null

  return (
    <span className="chathead__changes" role="group" aria-label="会话变更">
      {applied > 0 && (
        <button
          type="button"
          className="btn btn--ghost btn--tiny chathead__changes-btn"
          disabled={busy}
          title={`倒序撤销本会话已应用的 ${applied} 项文件变更`}
          onClick={() => void revertAll()}
        >
          {busy ? '撤销中…' : `全部撤销（${applied}）`}
        </button>
      )}
      {note && (
        <span className="chathead__changes-note" role="status">
          {note}
        </span>
      )}
      {error && (
        <span className="chathead__changes-err" role="alert" title={error}>
          {error}
        </span>
      )}
    </span>
  )
}
