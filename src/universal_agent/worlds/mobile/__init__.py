"""Mobile World：一台 Android 手机（M0：只读）。

包的分工与 Home 一致，但**多了一个文件**——`dump.py`：

- `model.py` —— DeviceInfo / UiNode / MobileSnapshot / ScreenshotRef，纯数据。
- `caps.py` —— `MobileStore` Protocol + `mobile_device_info / mobile_observe / mobile_screenshot`。
  **只描述能看什么，不描述怎么看。**
- `adb.py` —— `AdbMobileStore`：唯一接触 subprocess 的地方，argv 全静态。
- `dump.py` —— uiautomator XML → 节点列表。纯函数，能离线覆盖各种畸形输入。
- `attachments.py` —— 截图落盘：哈希命名、目录封闭、原子替换。
- `fake.py` —— 内存假手机，用来在没有真机时验证 capability 与失败分支。

## 这一版刻意没做的事

原本文档里写着"必须先有附件存储与 scripted 动作"，M0 把这两条都绕过去了，
不是遗忘，是重算过账：

- **截图**：默认不喂模型，只落盘给引用（`ScreenshotRef`），所以不需要完整的 T-35 附件系统；
  `attachments.py` 只做"安全地存一张 PNG"，一百多行，够用。
- **动作粒度**：M0 根本没有写操作，scripted 无从谈起；等 M1 真卡在"填长表单"时再做，
  那时才知道它该长什么样。提前设计一个 DSL 只会得到没人用的抽象。

## 接下来（M1）

`tap / swipe / press_key / input_text / launch_app` 五个写动作 + 操作后**再观察一次**
的校验（前台变了 → SUCCEEDED；前台没变但节点变了 → SUCCEEDED；都没变 → MISMATCH）。
写动作要接现有 `Policy`：`DESTRUCTIVE` 级别的包（支付、设置、卸载）逐次审批。
"""

from universal_agent.worlds.mobile.adb import AdbMobileStore
from universal_agent.worlds.mobile.attachments import AttachmentStore
from universal_agent.worlds.mobile.caps import MobileStore, build_mobile_tools
from universal_agent.worlds.mobile.dump import parse_ui_dump
from universal_agent.worlds.mobile.fake import FakeMobileStore, build_fake_mobile_tools
from universal_agent.worlds.mobile.model import (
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
