import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { api } from '../../core/api/client'
import type { AttachmentRef, AttachmentUploadResult } from '../../core/contracts/types'

/** 输入框里的一枚附件：上传中 / 已就绪 / 失败三态。 */
interface PendingAttachment {
  key: string
  sessionId: string
  name: string
  mime: string
  status: 'uploading' | 'ready' | 'error'
  ref?: AttachmentRef
  error?: string
}

// 前端先按扩展名做一次快速判断，给出即时提示；后端仍会独立白名单校验。
const TEXT_EXT = /\.(txt|md|markdown|csv|json|jsonl|log|py|js|jsx|ts|tsx|java|c|cpp|h|hpp|go|rs|rb|php|sh|sql|yaml|yml|toml|ini|xml|html|css)$/i
const DOC_EXT = /\.(pdf|docx|xlsx|xls)$/i
const IMAGE_EXT = /\.(png|jpe?g|webp|gif|bmp)$/i
function fileBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const result = reader.result as string
      resolve(result.slice(result.indexOf(',') + 1))
    }
    reader.onerror = () => reject(new Error('读取文件失败'))
    reader.readAsDataURL(file)
  })
}

let attachmentSeq = 0
function nextKey(): string {
  attachmentSeq += 1
  return `att-${Date.now()}-${attachmentSeq}`
}

/** 附件只在当前输入台内暂存；提交快照按 key 清理，保留确认期间追加的文件。 */
export function useChatAttachments(sessionId: string | null, setNotice: (notice: string) => void) {
  const [uploads, setAttachments] = useState<PendingAttachment[]>([])
  // 移除或卸载后即使本地读取完成也不再发起上传。已发出的请求不伪装成撤回成功。
  const reading = useRef(new Set<string>())
  // 迟到的上传回执只能更新原会话的卡片，不能跟随当前会话切换。
  const attachments = uploads.filter(item => item.sessionId === sessionId)
  useLayoutEffect(() => {
    const pending = reading.current
    return () => pending.clear()
  }, [])

  const addFiles = useCallback(
    (files: File[]) => {
      if (!files.length) return
      if (!sessionId) {
        setNotice('请先选择一个会话，再上传附件')
        return
      }
      const accepted: File[] = []
      const rejected: string[] = []
      for (const file of files) {
        if ([TEXT_EXT, DOC_EXT, IMAGE_EXT].some(pattern => pattern.test(file.name))) accepted.push(file)
        else rejected.push(file.name)
      }
      if (rejected.length) {
        setNotice(`不支持的格式：${rejected.join('、')}。支持：TXT/MD/PDF/Word/Excel/CSV/JSON/源码/图片`)
      } else {
        setNotice('')
      }
      const pending: PendingAttachment[] = accepted.map((file) => ({
        key: nextKey(),
        sessionId,
        name: file.name,
        mime: file.type || 'application/octet-stream',
        status: 'uploading',
      }))
      setAttachments((prev) => [...prev, ...pending])
      accepted.forEach(async (file, i) => {
        const key = pending[i].key
        reading.current.add(key)
        try {
          const dataBase64 = await fileBase64(file)
          if (!reading.current.delete(key)) return
          const result: AttachmentUploadResult = await api.uploadAttachment(sessionId, {
            name: file.name,
            mime: file.type || 'application/octet-stream',
            dataBase64,
          })
          if (result.session_id !== sessionId) throw new Error('附件所属会话不一致，请移除后重新上传')
          const ref_: AttachmentRef = {
            attachment_id: result.attachment_id,
            name: result.name,
            mime: result.mime,
            category: result.category,
            text_path: result.text_path,
            workspace_path: result.workspace_path,
          }
          setAttachments((prev) =>
            prev.map((a) => (a.key === key ? { ...a, status: 'ready', ref: ref_ } : a)),
          )
        } catch (err) {
          reading.current.delete(key)
          const message = err instanceof Error ? err.message : String(err)
          setAttachments((prev) =>
            prev.map((a) =>
              a.key === key ? { ...a, status: 'error', error: message } : a,
            ),
          )
        }
      })
    },
    [sessionId, setNotice],
  )

  const removeAttachment = useCallback((key: string) => {
    reading.current.delete(key)
    setAttachments((prev) => prev.filter((a) => a.key !== key))
  }, [])

  const clearSent = useCallback((keys: string[]) => {
    if (!keys.length) return
    const sent = new Set(keys)
    setAttachments(previous => previous.filter(item => !sent.has(item.key)))
  }, [])

  const ready = attachments.filter((item): item is PendingAttachment & { ref: AttachmentRef } =>
    item.status === 'ready' && !!item.ref)
  return {
    attachments, addFiles, removeAttachment, clearSent,
    uploading: attachments.some(item => item.status === 'uploading'),
    readyRefs: ready.map(item => item.ref),
    readyKeys: ready.map(item => item.key),
  }
}
