"""Home World：住宅里的设备（灯、门锁、温控、传感器）。

包里的东西按"活得比一次调用更久"来分：

- `mock.py` —— 内存设备。**只用于验证链路**（Phase 0），进程重启即复位，不接任何硬件。
- 未来 `mqtt.py` / `devices.py` —— 真实连接与设备模型。它们与 `mock.py` 是**二选一**的
  状态持有者，capability 定义应当共用，否则同一台灯会有两套参数与两套错误文案。

对外只暴露"造这个 world 的工具集"这一件事，产品层不需要知道内部是 mock 还是 MQTT。
"""

from universal_agent.worlds.home.mock import build_mock_home_tools

__all__ = ["build_mock_home_tools"]
