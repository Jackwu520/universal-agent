import { useMemo, useState } from 'react'

import type {
  JsonValue,
  Metrics,
  RuntimeInfo,
  SettingsView,
  Usage,
} from '../../core/contracts/types'
import type { ChatItem } from '../../core/state/chat'
import { Icon, type IconName } from '../../shared/Icon'
import type { TaskView } from '../tasks/taskModel'
import { MemoryTab } from './MemoryTab'

export type InspectorTab = 'memory' | 'run' | 'files'

export interface ConnectionInfo {
  /** `/notices` 常驻通知连接：连接中 / 正常 / 断开。 */
  notices: 'connecting' | 'live' | 'offline'
  /** 当前是否有对话流在跑。 */
  streaming: boolean
  /** 最近一次断线重同步的提示（空串表示没有）。 */
  resync: string
}

interface InspectorPanelProps {
  open: boolean
  onToggle: () => void
  task: TaskView | null
  items: ChatItem[]
  metrics: Metrics | null
  settings: SettingsView | null
  connection: ConnectionInfo
  workspace: string | null
  /** FE-04：后端运行信息（/runtime/info），缺失时按旧后端展示。 */
  runtimeInfo?: RuntimeInfo | null
  /** 最新一轮的用量与上下文占用（记忆页签的水位块展示；缺失时显示占位）。 */
  usage?: Usage
  contextTokens?: number
  turn?: number | null
  /** 当前会话 id（记忆页签的只读投影接口按会话拉取；没有会话时仍显示跨会话长期记忆）。 */
  sessionId?: string | null
  onOpenTaskCenter?: () => void
  onOpenMemoryCenter?: () => void
  onOpenFile: (path: string) => void
  onStop: () => void
}

const TABS: Array<{ key: InspectorTab; label: string; icon: IconName }> = [
  { key: 'memory', label: '记忆', icon: 'brain' },
  { key: 'run', label: '运行', icon: 'sliders' },
  { key: 'files', label: '文件', icon: 'folderOpen' },
]

const WRITE_TOOLS = new Set([
  'write_file',
  'write',
  'edit_file',
  'edit',
  'apply_patch',
  'create_file',
  'replace_in_file',
  'str_replace',
])

function argPath(args: Record<string, JsonValue>): string | null {
  for (const key of ['path', 'file_path', 'filePath', 'target_file', 'filename']) {
    const value = args[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return null
}

function contextWindowOf(settings: SettingsView | null): number | null {
  const value = settings?.llm_budget?.context_window ?? settings?.token_guard?.context_window ?? null
  return typeof value === 'number' && value > 0 ? value : null
}

/** 右侧可折叠检视面板：记忆 / 运行 / 文件（「记忆」为默认首屏）。 */
export function InspectorPanel({
  open,
  onToggle,
  task,
  items,
  metrics,
  settings,
  connection,
  workspace,
  runtimeInfo,
  usage,
  contextTokens = 0,
  turn = null,
  sessionId = null,
  onOpenTaskCenter,
  onOpenMemoryCenter,
  onOpenFile,
  onStop,
}: InspectorPanelProps) {
  const [tab, setTab] = useState<InspectorTab>('memory')

  const tools = useMemo(
    () => items.filter((item): item is Extract<ChatItem, { kind: 'tool' }> => item.kind === 'tool'),
    [items],
  )
  const artifacts = useMemo(() => {
    const seen = new Map<string, { path: string; tool: string; status: string }>()
    for (const tool of tools) {
      if (!WRITE_TOOLS.has(tool.name)) continue
      const path = argPath(tool.args)
      if (!path) continue
      seen.set(path, { path, tool: tool.name, status: tool.status })
    }
    return Array.from(seen.values())
  }, [tools])

  const tasksInfo = useMemo(() => tools.slice(-12).reverse(), [tools])

  if (!open) {
    return (
      <button
        type="button"
        className="inspector-rail"
        onClick={onToggle}
        aria-label="展开检视面板"
        title="展开检视面板：记忆 / 运行 / 文件"
      >
        <Icon name="panel" size={16} />
        <span className="inspector-rail__text">检视</span>
      </button>
    )
  }

  return (
    <>
      <button
        type="button"
        className="inspector-scrim"
        tabIndex={-1}
        aria-label="关闭检视面板"
        onClick={onToggle}
      />
      <aside className="inspector" aria-label="检视面板">
      <div className="inspector__head">
        <div className="inspector__tabs" role="tablist" aria-label="检视面板标签">
          {TABS.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={tab === item.key}
              className={`inspector__tab${tab === item.key ? ' is-on' : ''}`}
              onClick={() => setTab(item.key)}
              title={item.label}
            >
              <Icon name={item.icon} size={13} />
              <span>{item.label}</span>
            </button>
          ))}
        </div>
        <button
          type="button"
          className="icon-btn inspector__close"
          onClick={onToggle}
          aria-label="收起检视面板"
          title="收起"
        >
          <Icon name="chevronRight" size={15} />
        </button>
      </div>

      <div className="inspector__body">
        {tab === 'memory' && (
          <MemoryTab
            key={sessionId ?? 'none'}
            active={open && tab === 'memory'}
            refreshKey={`${turn ?? 'none'}:${connection.streaming ? 'run' : 'idle'}`}
            sessionId={sessionId}
            task={task}
            usage={usage}
            contextTokens={contextTokens}
            windowTokens={contextWindowOf(settings)}
            turn={turn}
            streaming={connection.streaming}
            onOpenTaskCenter={onOpenTaskCenter}
            onOpenMemoryCenter={onOpenMemoryCenter}
            onStop={onStop}
          />
        )}
        {tab === 'run' && (
          <div className="inspector__list">
            <div className="inspector__sectiontitle">
              执行活动 <span>{tasksInfo.length} 条</span>
            </div>
            {tasksInfo.length === 0 && <p className="inspector__empty">还没有工具执行记录。</p>}
            {tasksInfo.map((tool) => (
              <div key={tool.key} className={`actrow actrow--${tool.status}`}>
                <span className="actrow__dot" aria-hidden="true" />
                <span className="actrow__name">{tool.name}</span>
                <span className="actrow__meta">
                  {tool.status === 'running' ? '执行中…' : `${Math.round(tool.durationMs)} ms`}
                </span>
                {tool.decision && tool.decision !== 'allow' && (
                  <span className="actrow__decision">{tool.decision}</span>
                )}
              </div>
            ))}

            <div className="inspector__sectiontitle">
              运行信息 <span>{connection.streaming ? '正在运行' : '空闲'}</span>
            </div>
            <dl className="runtime">
              <div>
                <dt>模型</dt>
                <dd>{settings ? `${settings.provider} · ${settings.model}` : '读取中…'}</dd>
              </div>
              {runtimeInfo && (
                <div>
                  <dt>后端</dt>
                  <dd>
                    {runtimeInfo.backend === 'ua-2' ? 'UA-2 候选后端' : 'main 后端'} ·{' '}
                    {Object.values(runtimeInfo.features).filter(Boolean).length}/
                    {Object.keys(runtimeInfo.features).length} 项产品能力可用
                  </dd>
                </div>
              )}
              <div>
                <dt>工作区</dt>
                <dd className="runtime__mono">{workspace ?? '—'}</dd>
              </div>
              <div>
                <dt>连接</dt>
                <dd>
                  <span className={`connpill connpill--${connection.notices}`}>
                    通知{' '}
                    {connection.notices === 'live'
                      ? '已连接'
                      : connection.notices === 'connecting'
                        ? '连接中'
                        : '已断开'}
                  </span>
                  {connection.streaming && (
                    <span className="connpill connpill--run">对话流运行中</span>
                  )}
                </dd>
              </div>
              {connection.resync && <div className="runtime__resync">{connection.resync}</div>}
              {metrics && (
                <>
                  <div>
                    <dt>轮次</dt>
                    <dd>
                      开始 {metrics.turns_started} · 完成 {metrics.turns_completed} · 中断{' '}
                      {metrics.turns_aborted} · 失败 {metrics.turns_failed}
                    </dd>
                  </div>
                  <div>
                    <dt>步骤 / 工具</dt>
                    <dd>
                      {metrics.steps} 步 · {metrics.assistant_messages} 条回复 · {metrics.tool_calls}{' '}
                      次工具调用（失败 {metrics.tool_errors}）
                    </dd>
                  </div>
                  <div>
                    <dt>审批 / 重试</dt>
                    <dd>
                      询问 {metrics.approvals_asked} · 拒绝 {metrics.approvals_denied} · 模型重试{' '}
                      {metrics.retries}
                    </dd>
                  </div>
                  <div>
                    <dt>Token 用量</dt>
                    <dd>
                      入 {metrics.usage.input_tokens} · 出 {metrics.usage.output_tokens} · 缓存读{' '}
                      {metrics.usage.cache_read_tokens} · 缓存写 {metrics.usage.cache_write_tokens}
                    </dd>
                  </div>
                </>
              )}
              {settings?.token_guard && (
                <div>
                  <dt>上下文预算</dt>
                  <dd>
                    {settings.token_guard.enabled ? (
                      <>
                        已启用（来源 {settings.token_guard.source}）· 窗口{' '}
                        {settings.token_guard.context_window ?? '—'} · 输入预算{' '}
                        {settings.token_guard.effective_input_budget ?? '—'} · 输出预留{' '}
                        {settings.token_guard.output_reserve ?? '—'}
                        {typeof settings.token_guard.context_pressure === 'number' &&
                          ` · 当前压力 ${Math.round(settings.token_guard.context_pressure * 100)}%`}
                      </>
                    ) : (
                      <>未启用：{settings.token_guard.reason || '上下文窗口未知'}</>
                    )}
                  </dd>
                </div>
              )}
              {settings?.llm_budget && (
                <div>
                  <dt>LLM 预算（原始）</dt>
                  <dd>
                    {settings.llm_budget.enabled === false ? (
                      <>未启用：{settings.llm_budget.reason || '未知原因'}</>
                    ) : (
                      <>
                        窗口 {settings.llm_budget.context_window ?? '—'} · 输出上限{' '}
                        {settings.llm_budget.max_output_tokens ?? '—'} · 输入预算{' '}
                        {settings.llm_budget.effective_input_budget ?? '—'} · 输出预留{' '}
                        {settings.llm_budget.output_reserve ?? '—'}
                        {settings.llm_budget.source ? ` · 来源 ${settings.llm_budget.source}` : ''}
                      </>
                    )}
                  </dd>
                </div>
              )}
              <div>
                <dt>前端渲染</dt>
                <dd>{items.length} 条时间线条目</dd>
              </div>
            </dl>
          </div>
        )}
        {tab === 'files' && (
          <div className="inspector__list">
            <div className="inspector__sectiontitle">
              任务产物 <span>{artifacts.length} 个文件</span>
            </div>
            {artifacts.length === 0 && (
              <p className="inspector__empty">本会话还没有写入类工具产生的文件。</p>
            )}
            {artifacts.map((item) => (
              <button
                key={item.path}
                type="button"
                className="artifactrow"
                onClick={() => onOpenFile(item.path)}
                title="在文件抽屉中打开"
              >
                <Icon name="file" size={14} />
                <span className="artifactrow__path">{item.path}</span>
                <span className={`artifactrow__state is-${item.status}`}>{item.tool}</span>
              </button>
            ))}
            <button
              type="button"
              className="btn btn--ghost inspector__browse"
              onClick={() => onOpenFile('.')}
            >
              <Icon name="folderOpen" size={14} />
              浏览工作区目录
            </button>
          </div>
        )}
      </div>
    </aside>
    </>
  )
}
