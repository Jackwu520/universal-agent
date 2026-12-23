import { useEffect, useState } from 'react'

import { api, errorText } from '../../core/api/client'
import type {
  ExtensionEntry,
  ExtensionsStatus,
  SkillError,
  SkillInfo,
} from '../../core/contracts/types'
import { Icon } from '../../shared/Icon'
import { CapsPane } from '../settings/SettingsDialog'

/**
 * 能力中心：工具组开关（复用设置里同一份真实开关）、已安装技能清单、
 * MCP 扩展状态（`GET /extensions`；旧后端没有该端点时如实说明，不造假）。
 */
export function CapabilityPage() {
  const [skills, setSkills] = useState<SkillInfo[] | null>(null)
  const [skillErrors, setSkillErrors] = useState<SkillError[]>([])
  const [skillError, setSkillError] = useState<string | null>(null)
  const [ext, setExt] = useState<ExtensionsStatus | null>(null)
  const [extError, setExtError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    const load = async () => {
      try {
        const list = await api.skills()
        if (alive) setSkills(Array.isArray(list) ? list : [])
      } catch (err) {
        if (alive) setSkillError(errorText(err))
      }
      try {
        const broken = await api.skillErrors()
        if (alive && Array.isArray(broken)) setSkillErrors(broken)
      } catch {
        // 加载失败清单缺失不影响技能主列表。
      }
      try {
        const loader = (api as { extensions?: () => Promise<ExtensionsStatus> }).extensions
        if (typeof loader === 'function') {
          const status = await loader()
          if (alive) setExt(status ?? null)
        } else if (alive) {
          setExtError('当前后端不提供扩展状态接口')
        }
      } catch (err) {
        if (alive) setExtError(errorText(err))
      }
    }
    void load()
    return () => {
      alive = false
    }
  }, [])

  const extensionSkills = new Map<string, ExtensionEntry>()
  for (const entry of ext?.skills ?? []) extensionSkills.set(entry.name, entry)
  const mcpServers = ext?.mcp_servers ?? []

  return (
    <div className="page capability">
      <header className="page__head">
        <h2 className="tasks__title">能力中心</h2>
        <p className="tasks__sub">
          工具组开关、已安装技能与 MCP 扩展。开关只决定模型能不能看到这组工具，不会断开后台连接。
        </p>
      </header>

      <div className="page__grid capability__grid">
        <section className="pagecard">
          <CapsPane />
        </section>

        <section className="pagecard" aria-label="技能">
          <div className="pagecard__head">
            <h3 className="pane__title">技能</h3>
            <span className="small faint mono">
              {skills ? `${skills.length} 个` : skillError ? '读取失败' : '读取中…'}
            </span>
          </div>
          <p className="pane__hint">
            在对话输入框打 <code>/</code> 可直接调用技能与内置命令；停用的技能不出现在面板里。
          </p>
          {skillError ? <div className="small cap__error">{skillError}</div> : null}
          {skillErrors.map((broken) => (
            <div className="capnote capnote--warn" key={`${broken.path}-${broken.message}`}>
              <Icon name="alert" size={14} />
              <span>
                技能加载失败（已跳过）：{broken.message}
                <code>{broken.path}</code>
              </span>
            </div>
          ))}
          {skills?.length === 0 ? (
            <div className="small faint">
              还没有技能。在 <code>.ua/skills/&lt;name&gt;/SKILL.md</code> 放一份说明，它会按{' '}
              <code>when</code> 关键词自动激活。
            </div>
          ) : null}
          <div className="capcards">
            {skills?.map((skill) => {
              const entry = extensionSkills.get(skill.name)
              const enabled = skill.enabled !== false && entry?.enabled !== false
              return (
                <div className="card" key={skill.name}>
                  <div className="card__title">
                    <span
                      className={`status-dot status-dot--${enabled ? 'ok' : 'unknown'}`}
                      aria-hidden="true"
                    />
                    <span>{skill.name}</span>
                    <span className="small faint">{entry?.state_label ?? (enabled ? '启用' : '已停用')}</span>
                  </div>
                  <div className="card__desc">{skill.description}</div>
                  <div className="card__tags">
                    {skill.when.map((keyword) => (
                      <span className="tag" key={keyword}>
                        {keyword}
                      </span>
                    ))}
                    {skill.tools.map((tool) => (
                      <span className="tag" key={tool}>
                        {tool}
                      </span>
                    ))}
                  </div>
                </div>
              )
            })}
          </div>
        </section>

        <section className="pagecard" aria-label="MCP 扩展">
          <div className="pagecard__head">
            <h3 className="pane__title">MCP 扩展</h3>
            <span className="small faint mono">
              {ext ? `${mcpServers.length} 台` : extError ? '不可用' : '读取中…'}
            </span>
          </div>
          {extError ? (
            <div className="ops__unavailable" role="status">
              <Icon name="alert" size={14} />
              <span>扩展状态不可用（{extError}）。不展示未经验证的 MCP 状态。</span>
            </div>
          ) : null}
          {ext && mcpServers.length === 0 ? (
            <div className="small faint">还没有配置 MCP 服务器。</div>
          ) : null}
          <div className="capcards">
            {mcpServers.map((server) => (
              <div className="card" key={server.name}>
                <div className="card__title">
                  <span
                    className={`status-dot status-dot--${server.enabled ? 'ok' : 'unknown'}`}
                    aria-hidden="true"
                  />
                  <span className="mono">{server.name}</span>
                  <span className="small faint">
                    {server.state_label ?? server.state ?? (server.enabled ? '启用' : '停用')}
                  </span>
                </div>
                {server.detail ? <div className="card__desc">{server.detail}</div> : null}
                {server.last_error ? <div className="small cap__error">{server.last_error}</div> : null}
              </div>
            ))}
          </div>
          {ext ? (
            <p className="pane__hint pane__hint--last">
              外部工具总开关：{ext.external_tools_enabled ? '已启用' : '未启用'} · 管理面放行：
              {ext.admin_gate ? '是' : '否'}（allow_external_tools）。
            </p>
          ) : null}
        </section>
      </div>
    </div>
  )
}
