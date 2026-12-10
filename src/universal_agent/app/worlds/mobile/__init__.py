"""Mobile World：一台 Android 手机。

包的分工与 Home 一致，但**多了一个文件**——`dump.py`：

- `model.py` —— DeviceInfo / UiNode / MobileSnapshot / ScreenshotRef / 判定词表，纯数据。
- `caps.py` —— `MobileStore` Protocol + 8 个 capability。
  **只描述能看什么、能做什么，不描述怎么做。**
- `adb.py` —— `AdbMobileStore`：唯一接触 subprocess 的地方，argv 全静态。
- `verify.py` —— 动作之后的判定树：生效了没有、凭什么这么判。
- `dump.py` —— uiautomator XML → 节点列表。纯函数，能离线覆盖各种畸形输入。
- `attachments.py` —— 截图落盘：哈希命名、目录封闭、原子替换。
- `fake.py` —— 内存假手机，用来在没有真机时验证 capability 与失败分支。

## 能力清单

与 `caps.build_mobile_tools` 的注册内容一一对应，**没有"文档里有、实现里没有"的项**：

| 工具 | 等级 | 判定依据 |
|---|---|---|
| `mobile_device_info` | READ | 型号非空（空型号说明设备处于异常状态） |
| `mobile_observe` | READ | — |
| `mobile_screenshot` | READ | 字节必须是结构完整的 PNG（签名前允许有设备警告前缀） |
| `mobile_tap` | WRITE | 命中控件 + 界面变化；命中却毫无变化 → `no_effect` |
| `mobile_press_key` | WRITE | home 与解析出的桌面组件比对；back 看界面变化 |
| `mobile_input_text` | WRITE | 目标文字在屏幕上的**出现次数增加**（追加，光标处插入） |
| `mobile_set_text` | WRITE | 输入框里**正好是**这段文字（替换：点框 → 清空 → 填 → 判全等） |
| `mobile_clear_text` | WRITE | 输入框里的**字数变少**（不填新内容时才用） |
| `mobile_launch_app` | WRITE | 前台**包名**变成目标包 |
| `mobile_swipe` | WRITE | 内容位移的方向与手势一致（阴/阳两轴分开报） |

写动作一律接现有 `Policy`（`DangerLevel.WRITE`）。store 只负责**送达**，判定是
capability 层在动作前后各抓一次屏幕做出来的——所以"命令发出去了"没法伪装成"操作成功了"。

**`set_text` 与 `input_text` 的分工**：前者替换、后者追加。搜索框里常留着上一页的字
或提示语（「搜索…」），模型分不清那行字是内容还是提示，于是先清空、发现没变、再清一次，
在真机的搜索页上反复转圈。所以"先清再填"不再交给模型判断：`set_text` 内部依次
点框、清空、填字，判据只问"框里是不是**正好**这段"，清空成没成功由它自己吸收。

## 两条明确的边界

**`input_text` 只支持 ASCII。** 中文需要设备端有一个能接收广播的输入法
（uiautomator2 那个 APK 提供 `ADB_KEYBOARD_INPUT_TEXT`，MIT 许可），但装它要改
`default_input_method` 且**不会自动还原**——那是产品决策，不该由这一层替用户做。
所以非 ASCII 字符会被**明确拒绝**，既不静默丢弃，也不先发一半再报错。

**`launch_app` 只认包名。** 应用名是多语言的人类标签，同一台机器上可能有两个 App
都叫「设置」。解析不到 launcher activity 时退 `monkey`；`am start` / `monkey` 在
失败时**退出码常常是 0**，所以判定看的是 stdout 与最终前台包名，不是退出码。

## 这一版刻意没做的事

- **截图**：默认只落盘给引用（`ScreenshotRef`）。`UA_LLM_IMAGES=1` 时主模型直接看压缩后的截图
  （`attachments.MODEL_IMAGE_MAX_SIDE` 长边的 JPEG），每次观察都带，动作判定没能确认时再附一张
  "动作后的屏幕"；坐标仍然只从控件树来（D-045）。
- **动作 DSL**：`scripted` 那类东西等真卡在"填长表单"时再做，提前设计只会得到没人用的抽象。
- **无线调试 / 多设备**：`serial` 必须显式配置，**不做自动选第一台**——多设备时自动选择
  正是点错设备的原因。
- **非 ASCII 输入**：见上。要做得先解决"装 APK 会改用户系统设置"这件事。
"""

from universal_agent.app.worlds.mobile.adb import AdbMobileStore
from universal_agent.app.worlds.mobile.attachments import AttachmentStore
from universal_agent.app.worlds.mobile.caps import MobileStore, build_mobile_tools
from universal_agent.app.worlds.mobile.dump import parse_ui_dump
from universal_agent.app.worlds.mobile.fake import FakeMobileStore, build_fake_mobile_tools
from universal_agent.app.worlds.mobile.model import (
    ConnectionKind,
    DeviceInfo,
    DeviceState,
    ForegroundApp,
    MobileError,
    MobileSnapshot,
    ScreenshotRef,
    UiDump,
    UiNode,
)

__all__ = [
    "AdbMobileStore",
    "AttachmentStore",
    "ConnectionKind",
    "DeviceInfo",
    "DeviceState",
    "FakeMobileStore",
    "ForegroundApp",
    "MobileError",
    "MobileSnapshot",
    "MobileStore",
    "ScreenshotRef",
    "UiDump",
    "UiNode",
    "build_fake_mobile_tools",
    "build_mobile_tools",
    "parse_ui_dump",
]
