# M2 证据：屏幕状态、dump 稳定性、分辨率口径（小米平板 5 / MIUI V130 / Android 11）

设备：`192.168.191.2:5555`（WiFi adb），横向，`wm size` 报 `Physical size: 1600x2560`。
全部是 2026-12-05 夜间的真机记录；对应的代码改动见 `CHANGELOG.md` 的 Unreleased 段。

## 1. 「空树」是屏幕状态，不是界面没内容

同一台平板、同一块桌面，连续观察到三棵树：

| 文件 | 原始节点 | 保留节点 | 说明 |
|---|---|---|---|
| `keyguard_38nodes.xml` | 38 | 9–10 | 锁屏：`8:10`、`周六晚上/12/05`、`上滑解锁`、`请上滑重试` |
| `dim_shell_3nodes.xml` | 3 | 0 | 屏幕变暗/熄灭：只剩 `com.android.systemui:id/scrim_behind` 与 `scrim_in_front`，1129 字节 |
| `launcher_196nodes.xml` | 196 | 60（上限截断） | 真正的桌面 |

`uiautomator dump` 在三种状态下**退出码都是 0**，stderr 都只有一条与
`/data/system/theme_config/theme_compatibility.xml` 有关的堆栈噪声。

**上一轮"桌面 dump 不稳（0/3、10/38、60/196）"的三个数正好对应上表三行**，
不是桌面本身抖。

## 2. 唤醒后的状态时间线（锁屏、无触摸，三轮一致）

用 `input keyevent 224` 唤醒后逐秒采样 `dumpsys power` / `dumpsys display`：

| 唤醒后 | `mWakefulness` | `Display Power: state` | `mUserActivitySummary` | dump |
|---|---|---|---|---|
| 0.7 – 6.3 s | Awake | ON | `0x1`（亮） | 38 节点（锁屏） |
| ≈ 7.0 – 10.5 s | **Awake** | **ON** | `0x2`（**变暗**） | **3 节点空壳**，screencap 全黑（19838 字节） |
| ≥ 10.6 s | Asleep | OFF | `0x0` | 3 节点空壳 |

也就是说**变暗的那 3 秒里，只看 `mWakefulness` 会以为屏幕亮着**。锁屏无操作自动熄屏的
10 秒来自 `dumpsys power` 的 `mUserActivityTimeoutOverrideFromWindowManager=10000`
（`mLockScreenTimeout=600000` 是另一回事）。

## 3. 桌面在"亮屏 + 已解锁"时是稳的

连续 8 次 dump（间隔 1 秒）：每次 ~2.1 秒、原始 196 节点、XML 大小 68442 字节、
sha1 全部相同（`b1ef9db1d9…`）。文件见 `launcher_196nodes.xml`。

## 4. 两个工具的分辨率口径

`verify_device_info_vs_observe.log`：`mobile_device_info` 与 `mobile_observe`
都报 `2560x1600（横屏）`，`rotation=1`，面板自然尺寸 `1600x2560`。
来源是 `dumpsys window displays` 的 `init=1600x2560 360dpi cur=2560x1600` 与 `mRotation=1`。

## 5. 瞬时 dump 失败（小米笔记 WebView 编辑器）

同一屏连着两次 `uiautomator dump` 以退出码 1 失败，stderr 只能读到主题资源噪声；
几分钟后同样的屏连续成功。后果实测到了：中文已经输进输入框（笔记标题变成「中文验证」），
而紧接着的 `after` 观察撞上这个失败，整次调用被报成"输入失败"。
