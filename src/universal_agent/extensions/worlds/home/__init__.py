"""Home World：住宅里的设备（灯、门锁、温控、传感器）。

包里的东西按"活得比一次调用更久"来分：

- `model.py` —— Entity / EntityState / HomeSnapshot，纯数据。
- `caps.py` —— capability 定义（`home_light_set_brightness` 之类）。**只描述能做什么。**
- `mock.py` —— 内存设备表，实现 `HomeStore` 的六个动作。不定义任何 capability。

这条分界是"换实现不改契约"的唯一保证：将来 `mqtt.py` 实现同一组动作，
`caps.py` 一个字都不用改，模型看到的工具与参数也完全不变。

对外只暴露"造工具集"这一件事，产品层不需要知道下面挂的是内存还是 MQTT。
"""

from universal_agent.extensions.worlds.home.caps import build_home_tools
from universal_agent.extensions.worlds.home.events import HomeEventBridge
from universal_agent.extensions.worlds.home.mock import MockHomeStore, build_mock_home_tools
from universal_agent.extensions.worlds.home.model import (
    Entity,
    EntityState,
    EntityType,
    HomeError,
    HomeSnapshot,
)

__all__ = [
    "Entity",
    "EntityState",
    "EntityType",
    "HomeError",
    "HomeEventBridge",
    "HomeSnapshot",
    "MockHomeStore",
    "build_home_tools",
    "build_mock_home_tools",
]
