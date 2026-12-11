"""Home World 的数据模型：实体、状态、观察快照。

这一层的职责只有一句话：**把"一台设备"和"它能做什么"分开**。

之前的 Mock 把房间当成设备身份（`lights["living_room"] = True`），于是：

- 客厅有两盏灯就没有地方放第二盏——房间是唯一的键；
- "客厅"既是寻址方式又是显示名，改叫"起居室"要动状态表的 key；
- 加一台车库灯要改 `Room` 这个字面量类型。

现在设备有了自己的身份（`entity_id`），房间降级成 `metadata` 里的一个字段。
`metadata` 是**给人和模型看的**，不参与寻址——所以它可以随便改，不会动到任何状态。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from universal_agent.extensions.capabilities.contracts.types import ActionStatus


class EntityType(StrEnum):
    """实体的类别。它决定"能对它做什么"，而不是"它是谁"。"""

    LIGHT = "light"
    LOCK = "lock"
    SENSOR = "sensor"


class EntityState(BaseModel):
    """实体的当前状态。

    用一个宽模型带可选字段，而不是每个类型一个子类：

    - 观察结果常常跨类型混在一个列表里，子类会让 `HomeSnapshot` 变成判别联合，
      JSON 里就得多一个 `state_type` 字段才能还原；
    - 字段少（四五个）时，`None` 的语义足够清楚：`brightness=None` 就是"这个概念不适用"。
    """

    power: Literal["on", "off"] | None = None
    brightness: int | None = Field(default=None, ge=0, le=100)
    locked: bool | None = None
    temperature: float | None = None
    # 相对湿度（%RH）。传感器实体用；非传感器设备为 None。
    # 加它是为 ESP32-C3 的 SHT31 虚拟部件——温湿度本来就是一次 I2C 测量的两个值，
    # 拆成两个实体会让"同一次采样"在时间上失去对应关系。
    humidity: float | None = None
    # 设备是否可达。默认 True，所以内存实现与 MQTT 实现不需要任何改动。
    # 加这个字段的理由很具体：真实世界（HA 的 `unavailable`、MQTT 的 LWT）会把
    # "设备失联"表达成一种状态，而它与"设备关闭"在语义上完全相反——
    # 少了这个字段，离线的灯看起来就是"关着的灯"，Agent 会据此做物理决策。
    available: bool = True


class Entity(BaseModel):
    """World 里的一个具体对象。

    `entity_id` 是**唯一身份**，也是动作的 target。它形如 `light.living_room_main`：
    域 + 位置 + 序号，由世界自己保证唯一，Agent 只负责原样传回。
    """

    entity_id: str = Field(description="如 light.living_room_main")
    type: EntityType
    name: str = Field(description="给人看的名字，如「客厅主灯」")
    metadata: dict[str, str] = Field(
        default_factory=dict,
        description="不参与寻址的附加信息（room / floor / vendor）。可以随时改，不影响任何状态。",
    )
    state: EntityState


class HomeSnapshot(BaseModel):
    """一次完整观察。

    `revision` 每次状态变更 +1。它让"我说完话之后世界变了吗"变成一个可以比较的数字，
    而不是靠模型比对两份 JSON——后者在字段多的时候几乎总会漏看。
    """

    revision: int = 0
    entities: list[Entity] = Field(default_factory=list)

    def find(self, entity_id: str) -> Entity | None:
        return next((item for item in self.entities if item.entity_id == entity_id), None)

    def ids(self) -> list[str]:
        return [item.entity_id for item in self.entities]


class HomeError(Exception):
    """世界层的可归因失败。

    带 `status` 是刻意的：调用方（capability 层）不需要判断"这是什么错"，
    只需要把它翻译成 `ActionResult`。把分类放在抛出点，是因为只有世界知道
    "设备离线"和"参数不合法"的区别。
    """

    def __init__(self, status: ActionStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


__all__ = ["Entity", "EntityState", "EntityType", "HomeError", "HomeSnapshot"]
