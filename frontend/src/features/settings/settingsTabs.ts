export type SettingsTab = 'model' | 'caps' | 'memory' | 'device' | 'look' | 'advanced' | 'diag'

/** 设置全部标签页；弹层只取桌面可改的四项，整页（SettingsPage）还包含记忆、设备与诊断。 */
export const SETTINGS_TABS: Array<{ key: SettingsTab; label: string }> = [
  { key: 'model', label: '模型与额度' },
  { key: 'caps', label: '能力与工具组' },
  { key: 'memory', label: '记忆与数据' },
  { key: 'device', label: '设备与语音' },
  { key: 'look', label: '外观' },
  { key: 'advanced', label: '高级' },
  { key: 'diag', label: '诊断' },
]
