import { useEffect, useState } from 'react'
import { ApiError, api } from '../lib/api'
import type { WorldInfo } from '../lib/types'

interface CapabilityDrawerProps {
  onClose: () => void
}

/**
 * 能力开关。
 *
 * 为什么做成一个抽屉而不是塞进工具列表：这些开关的语义是"这个 Agent 能不能操作
 * 一类东西"，不是"有哪些命令"。工具名（`mobile_swipe` / `phone_swipe`）对使用者
 * 没有意义，而"手机""家居"有。
 *
 * 文案上必须诚实两件事，否则开关会给人假的安全感：
 * ① 关掉只是模型看不到，不改变后台连接（MQTT 的线程还在）；
 * ② 关掉 ≠ 禁止——`shell` 还在，模型照样能敲 adb 命令碰手机。
 */
export function CapabilityDrawer({ onClose }: CapabilityDrawerProps) {
  const [worlds, setWorlds] = useState<WorldInfo[] | null>(null)
  const [totalTools, setTotalTools] = useState<number | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    Promise.all([api.worlds(), api.tools()])
      .then(([list, tools]) => {
        if (alive) {
          setWorlds(list)
          setTotalTools(tools.length)
        }
      })
      .catch((exc: unknown) => {
        if (alive) setError(exc instanceof ApiError ? exc.message : String(exc))
      })
    return () => {
      alive = false
    }
  }, [])

  async function toggle(world: WorldInfo) {
    if (busy) return
    setBusy(world.name)
    setError(null)
    try {
      const updated = await api.setWorld(world.name, !world.enabled)
      setWorlds((prev) =>
        prev ? prev.map((item) => (item.name === updated.name ? updated : item)) : prev,
      )
    } catch (exc: unknown) {
      setError(exc instanceof ApiError ? exc.message : String(exc))
    } finally {
      setBusy(null)
    }
  }

  // 常驻工具（文件 / 命令 / 记忆）不属于任何能力组，关掉全部开关后依然存在。
  // 把它们数进去，才不会出现"0 个工具已挂载"这种与 /tools 自相矛盾的提示。
  const groupTools = worlds?.reduce((sum, world) => sum + (world.enabled ? world.tool_count : 0), 0)
  const alwaysOn = totalTools !== null && groupTools !== undefined ? totalTools - groupTools : null

  return (
    <div className="backdrop" onClick={onClose}>
      <div
        className="dialog dialog--wide"
        role="dialog"
        aria-modal="true"
        aria-label="能力开关"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="dialog__head">
          <div className="dialog__title">
            <span>能力开关</span>
            {totalTools !== null ? (
              <span className="faint small">
                共 {totalTools} 个工具可用
                {alwaysOn !== null ? ` · 其中 ${alwaysOn} 个常驻` : ''}
              </span>
            ) : null}
          </div>
          <div className="small faint" style={{ marginTop: 4 }}>
            关掉一组，模型下一轮就看不到它。正在跑的这一轮不受影响。
            <br />
            文件、命令、记忆是常驻工具，不在这几个开关里。
          </div>
        </div>

        <div className="dialog__body">
          {worlds === null && error === null ? (
            <div className="small faint">读取中…</div>
          ) : null}

          {worlds?.map((world) => (
            <div className="cap" key={world.name}>
              <div className="cap__text">
                <div className="cap__label">
                  {world.label}
                  <span className="faint small">
                    {world.available ? ` · ${world.tool_count} 个工具` : ' · 不可用'}
                  </span>
                </div>
                <div className="small faint">{world.detail}</div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={world.enabled}
                aria-label={`${world.label}${world.enabled ? '已开启' : '已关闭'}`}
                className={`cap__switch${world.enabled ? ' cap__switch--on' : ''}`}
                disabled={busy !== null || !world.available}
                onClick={() => void toggle(world)}
              >
                <span className="cap__knob" />
              </button>
            </div>
          ))}

          {worlds?.length === 0 ? (
            <div className="small faint">这个版本没有可开关的能力组。</div>
          ) : null}

          {error !== null ? <div className="small cap__error">{error}</div> : null}
        </div>

        <div className="dialog__foot">
          <div className="small faint grow" style={{ lineHeight: 1.5 }}>
            开关只决定模型能不能看到这组工具，不会断开后台连接。它也不等于禁用——
            <code>shell</code> 仍然可用，模型照样能敲 adb 命令碰到手机。
          </div>
          <button type="button" className="btn btn--ghost" onClick={onClose}>
            关闭
          </button>
        </div>
      </div>
    </div>
  )
}
