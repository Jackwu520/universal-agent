import { useCallback, useEffect, useState } from 'react'

import { isVoiceAutoplayEnabled, VOICE_AUTOPLAY_KEY } from '../../core/voice/announcer'
import { fetchVoiceStatus, type VoiceStatus } from '../../core/voice/voiceClient'
import { Icon } from '../../shared/Icon'

/**
 * 语音交互（最小页）：只展示后端 `/voice/status` 的真实状态与真实可用的本地开关，
 * 不放假按钮、不伪造引擎信息。
 */
export function VoicePage() {
  const [status, setStatus] = useState<VoiceStatus | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [autoplay, setAutoplay] = useState(isVoiceAutoplayEnabled)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const next = await fetchVoiceStatus()
      setStatus(next)
      setError(null)
    } catch (err) {
      setStatus(null)
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const toggleAutoplay = () => {
    const next = !autoplay
    try {
      localStorage.setItem(VOICE_AUTOPLAY_KEY, next ? '1' : '0')
    } catch {
      // 隐私模式写不进去：本次页面内仍然生效。
    }
    setAutoplay(next)
  }

  const state: 'ok' | 'off' | 'down' | 'unknown' = !status
    ? 'unknown'
    : status.enabled && status.available
      ? 'ok'
      : !status.enabled
        ? 'off'
        : 'down'
  const stateLabel =
    state === 'ok' ? '可用' : state === 'off' ? '未启用' : state === 'down' ? '不可用' : loading ? '读取中…' : '未知'

  return (
    <div className="page voicepage">
      <header className="page__head">
        <h2 className="tasks__title">语音交互</h2>
        <p className="tasks__sub">
          电脑端语音输入与回答播报的状态来自后端 <code>/voice/status</code>；这里只展示真实可用的能力。
        </p>
      </header>

      <div className="page__grid capability__grid">
        <section className="pagecard" aria-label="语音服务状态">
          <div className="pagecard__head">
            <h3 className="pane__title">语音服务状态</h3>
            <span className={`voice-badge voice-badge--${state}`} role="status">
              {stateLabel}
            </span>
            <div className="grow" />
            <button
              type="button"
              className="btn btn--ghost btn--tiny"
              onClick={() => void load()}
              disabled={loading}
            >
              {loading ? '刷新中…' : '刷新'}
            </button>
          </div>

          {error ? (
            <div className="ops__unavailable" role="status">
              <Icon name="alert" size={14} />
              <span>语音服务状态读取失败：{error}</span>
            </div>
          ) : null}

          {status && !status.available && status.reason ? (
            <div className="capnote capnote--warn" role="status">
              <Icon name="alert" size={14} />
              <span>{status.reason}</span>
            </div>
          ) : null}

          {status ? (
            <dl className="readlist">
              <div>
                <dt>语音输入开关</dt>
                <dd>{status.enabled ? '已启用' : '未启用'}</dd>
              </div>
              <div>
                <dt>语音识别（ASR）</dt>
                <dd className="mono">{status.asr ?? '未装配'}</dd>
              </div>
              <div>
                <dt>语音播报（TTS）</dt>
                <dd className="mono">{status.tts ?? '未装配'}</dd>
              </div>
              <div>
                <dt>输入采样率</dt>
                <dd className="mono">{status.sample_rate} Hz</dd>
              </div>
              <div>
                <dt>播报采样率</dt>
                <dd className="mono">
                  {typeof status.tts_sample_rate === 'number' ? `${status.tts_sample_rate} Hz` : '—'}
                </dd>
              </div>
              <div>
                <dt>可区分说话人数</dt>
                <dd className="mono">
                  {typeof status.speakers === 'number' ? status.speakers : '—'}
                </dd>
              </div>
            </dl>
          ) : null}

          {status && status.missing.length > 0 ? (
            <div className="voice-missing">
              <span className="small faint">缺失依赖：</span>
              {status.missing.map((item) => (
                <span className="tag" key={item}>
                  {item}
                </span>
              ))}
            </div>
          ) : null}
        </section>

        <section className="pagecard" aria-label="语音使用方式">
          <div className="pagecard__head">
            <h3 className="pane__title">怎么用</h3>
          </div>
          <ol className="voice-steps">
            <li>
              <b>语音输入：</b>后端可用时，对话输入框会出现麦克风按钮。点一下开始听，说完点「完成」（或静音后自动收尾），转写出的文字会直接发送；正在运行时等价于插话。
            </li>
            <li>
              <b>麦克风权限：</b>浏览器首次使用会请求麦克风权限；如果采不到音频，请检查系统输入设备是否静音或被其它程序占用。
            </li>
            <li>
              <b>回答播报：</b>每轮回答结束后自动播报，受下面的本地开关与后端语音服务双重门控。
            </li>
          </ol>
          <button
            type="button"
            role="switch"
            aria-checked={autoplay}
            className={`switchrow${autoplay ? ' is-on' : ''}`}
            onClick={toggleAutoplay}
          >
            <span className="switchrow__text">
              <b>回答结束后自动播报</b>
              <span className="small faint">保存在本机浏览器（ua.voice.autoplay）；关闭后不再自动朗读回答</span>
            </span>
            <span className="switchrow__track" aria-hidden="true">
              <span className="switchrow__thumb" />
            </span>
          </button>
        </section>
      </div>
    </div>
  )
}
