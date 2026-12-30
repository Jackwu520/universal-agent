/** 两个纯界面偏好只影响本机，旧配置默认开启。 */
export type WorkspacePreference = 'suggestions' | 'intro'

export function enabled(key: WorkspacePreference) {
  try {
    return localStorage.getItem('ua.workspace.' + key) !== 'off'
  } catch {
    return true
  }
}

export function savePreference(key: WorkspacePreference, value: boolean) {
  try {
    localStorage.setItem('ua.workspace.' + key, value ? 'on' : 'off')
  } catch {
    // 隐私模式仍可在当前窗口内使用。
  }
}
