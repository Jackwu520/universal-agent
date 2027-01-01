import { useCallback, useLayoutEffect, useMemo, useState, type RefObject } from 'react'
import type { SessionMeta } from '../core/contracts/types'
import { useOwner, type OwnerView } from '../features/auth/ownerContext'
import { readBrowseFromUrl, readBrowseRootFromUrl, readFileFromUrl, setUrlParams } from './urlState'

interface PanelContext {
  currentId: string | null
  currentIdRef: RefObject<string | null>
  currentMeta: SessionMeta | null
  workspaceKey: number
  workspacePath: string | null
  active: boolean
  showWorkspace: () => void
}

// null 表示关闭；打开后 path=null 表示目录树。显式浏览根只用于预览，绝不当执行根。
interface FileTarget {
  path: string | null
  root: string | null
  sessionId: string | null
}

function urlSession() {
  return new URLSearchParams(window.location.search).get('session') || null
}

function restoreTarget(owner: OwnerView | null): FileTarget | null {
  const saved = owner?.navigation.get('file')
  const path = saved ? saved.path : readFileFromUrl()
  if (!saved && path === null && !readBrowseFromUrl()) return null
  const root = saved ? saved.root : readBrowseRootFromUrl()
  return { path, root, sessionId: root ? null : urlSession() }
}

export function useWorkspacePanels({
  currentId, currentIdRef, currentMeta, workspaceKey, workspacePath, active, showWorkspace,
}: PanelContext) {
  const owner = useOwner()
  const [target, setTarget] = useState(() => restoreTarget(owner))
  const browseRoot = target?.root ?? null
  const editorRoot = browseRoot ?? currentMeta?.cwd ?? null
  const waitingForRoot = !!target?.sessionId && (
    currentMeta?.session_id !== target.sessionId || !currentMeta.cwd?.trim()
  )
  useLayoutEffect(() => {
    if (target) owner?.navigation.set('file', { path: target.path, root: target.root })
    else owner?.navigation.delete('file')
  }, [owner, target])

  // 展开终端会创建真实 PTY，不能从偏好自动恢复；仅显式点击才绑定当前界面上下文。
  const [editorTerminalContext, setEditorTerminalContext] = useState<symbol | null>(null)
  const [terminalContext, setTerminalContext] = useState<symbol | null>(null)
  const closeTerminals = useCallback(() => {
    setEditorTerminalContext(null)
    setTerminalContext(null)
  }, [])

  // 这只是面板生命周期，不是后端授权/执行根。上下文改变的同次渲染即卸载旧 PTY，
  // 不能等 effect 再关，否则 FileDrawer 的新 key 会短暂自动启动另一条 shell。
  // 团队首页和全景看板只把对话设为 inert；隐藏时撤销上下文，返回也不能重建 PTY。
  const context = active && !waitingForRoot ? JSON.stringify([currentId, workspaceKey, workspacePath, editorRoot]) : null
  // 即使 A → B → A 再次得到同一路径，也不能恢复 A 上次显式打开的终端。
  const terminalContextKey = useMemo(() => context === null ? null : Symbol(context), [context])
  const terminalOpen = terminalContextKey !== null && terminalContext === terminalContextKey
  const editorTerminalOpen = terminalContextKey !== null && editorTerminalContext === terminalContextKey
  const toggleEditorTerminal = useCallback(() => {
    setEditorTerminalContext(value => value === terminalContextKey ? null : terminalContextKey)
  }, [terminalContextKey])
  const toggleTerminal = useCallback(() => {
    setTerminalContext(value => value === terminalContextKey ? null : terminalContextKey)
  }, [terminalContextKey])

  const openFile = useCallback((path: string, root: string | null = null) => {
    showWorkspace()
    const selectedRoot = root?.trim() ? root : null
    if (selectedRoot !== browseRoot) closeTerminals()
    // 慢列表期间点击页眉仍然属于深链里的会话，不能清掉等待条件。
    const sessionId = selectedRoot ? null : currentIdRef.current ?? urlSession()
    const file = path === '.' ? null : path
    setTarget({ path: file, root: selectedRoot, sessionId })
    setUrlParams({ view: null, browse: file === null ? '1' : null, file, root: selectedRoot })
  }, [showWorkspace, browseRoot, closeTerminals, currentIdRef])

  const openBrowse = useCallback((root?: string | null) => openFile('.', root), [openFile])
  const closeFile = useCallback(() => {
    closeTerminals()
    setTarget(null)
    setUrlParams({ file: null, browse: null, root: null })
  }, [closeTerminals])

  return {
    codeOpen: target !== null, filePath: target?.path ?? null, browseRoot, editorRoot, waitingForRoot,
    openFile, openBrowse, closeFile, terminalContextKey, terminalOpen, editorTerminalOpen,
    toggleTerminal, toggleEditorTerminal, closeTerminals,
  }
}
