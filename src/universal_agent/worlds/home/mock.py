"""Home World 的内存实现：不接硬件的家居设备，用来验证"能力 + 观察 + 策略"这条链路。

它不是玩具。它的用途是回答一个具体问题：**不碰 Core 一行，能不能把第二个世界接进来。**
如果接进来需要改 `runtime/` 或 `session/`，那说明抽象的位置错了；如果只需要在装配处加一行，
说明现有的工具层本来就够用，World 只是它的一个分组维度。

刻意照着真实家居设备的样子造：

- 一次动作**返回新的完整状态**（IoT 的真实形态：动作之后要读新状态才算完成）；
- 状态是**结构化的**（`MockSnapshot`），不是一段中文。这是 `output_model` 的第一个真实用户；
- 有一个**不可撤销**的动作（门锁），用来验证 `always_confirm`；
- 有一个**批量场景**（回家 / 离家），用来验证"一个动作改多个设备"是正常需求。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import ToolContext, ToolDefinition, ToolOutcome

Room = Literal["living_room", "bedroom", "kitchen"]
Scene = Literal["home", "away", "sleep"]

_ROOM_LABEL: dict[str, str] = {"living_room": "客厅", "bedroom": "卧室", "kitchen": "厨房"}


class MockSnapshot(BaseModel):
    """一次完整观察。

    模型每一步都从它开始判断，所以它必须是结构化的：如果观察是一段中文描述，
    模型既没法稳定引用"客厅的灯"，也没法判断"我上一次改的是哪个"。
    """

    lights: dict[str, bool] = Field(description="房间 → 灯是否亮")
    brightness: dict[str, int] = Field(description="房间 → 亮度 0-100")
    door_locked: bool = Field(description="入户门是否上锁")
    temperature_c: float = Field(description="室内温度（摄氏度）")


class _MockHome:
    """设备状态的唯一持有者。工具是它的薄封装，不各自存一份状态。"""

    def __init__(self) -> None:
        self._lights: dict[str, bool] = {room: False for room in _ROOM_LABEL}
        self._brightness: dict[str, int] = {room: 60 for room in _ROOM_LABEL}
        self._locked = True
        self._temperature = 22.0

    def snapshot(self) -> MockSnapshot:
        return MockSnapshot(
            lights=dict(self._lights),
            brightness=dict(self._brightness),
            door_locked=self._locked,
            temperature_c=self._temperature,
        )

    def set_light(self, room: str, on: bool) -> None:
        self._lights[room] = on

    def set_brightness(self, room: str, level: int) -> None:
        self._brightness[room] = level
        # 亮度 0 就是关灯。写成 `if level > 0: 开灯` 会留下"亮度 0 但灯还亮着"的状态——
        # 真实设备上这是"调暗到看不见"，接口文档写的却是"0 等于关灯"，两者必须一致。
        self._lights[room] = level > 0

    def set_lock(self, locked: bool) -> None:
        self._locked = locked

    def scene(self, name: Scene) -> None:
        # 场景是**一个动作改多台设备**。home world 里这种需求比单设备动作更常见，
        # 所以它必须能在一个 capability 里表达，而不是让模型连调五次。
        if name == "home":
            self._lights["living_room"] = True
            self._lights["kitchen"] = True
            self._locked = False
        elif name == "away":
            self._lights = {room: False for room in _ROOM_LABEL}
            self._locked = True
        else:  # sleep
            self._lights = {room: False for room in _ROOM_LABEL}
            self._lights["bedroom"] = True
            self._brightness["bedroom"] = 15
            self._locked = True


class ObserveArgs(BaseModel):
    pass


class LightArgs(BaseModel):
    room: Room = Field(description="房间")
    on: bool = Field(description="true 开灯，false 关灯")


class BrightnessArgs(BaseModel):
    room: Room = Field(description="房间")
    level: int = Field(ge=0, le=100, description="亮度 0-100，0 等于关灯")


class LockArgs(BaseModel):
    locked: bool = Field(description="true 上锁，false 开锁")


class SceneArgs(BaseModel):
    name: Scene = Field(description="home=回家（开客厅厨房灯、开锁）；away=离家（全关灯、上锁）；sleep=睡眠（仅卧室微亮）")


def _describe(state: MockSnapshot) -> str:
    lights = "、".join(
        f"{_ROOM_LABEL[room]}{'亮' if on else '灭'}" for room, on in state.lights.items()
    )
    return (
        f"灯光：{lights}；门锁：{'已上锁' if state.door_locked else '未上锁'}；"
        f"温度：{state.temperature_c:.1f}°C"
    )


def build_mock_home_tools() -> list[ToolDefinition]:
    """一个 World 的全部能力。装配处只需要 `registry.extend(...)` 这一行。

    工具名带 `mock_` 前缀，`world` 字段却是 `"home"`——这是刻意的：名字说明**这是模拟实现**，
    让模型别把"灯真的亮了"当真；归属说明**它操作的是哪个系统**，策略要按后者分组。
    将来接真实 MQTT，工具名改成 `home_*`，`world` 一个字都不用动，策略也不用重写一遍。
    """
    home = _MockHome()

    def outcome(state: MockSnapshot, action: str) -> ToolOutcome:
        # content 给人/models 读，value 给 UI 与后续步骤读。这是 D-025 的分工，
        # 在 World 场景里第一次变得明显：人要看懂"现在什么状态"，程序要拿到结构化快照。
        return ToolOutcome(
            content=f"{action}\n当前状态：{_describe(state)}",
            value=state.model_dump(mode="json"),
        )

    async def observe(ctx: ToolContext, args: ObserveArgs) -> ToolOutcome:
        return outcome(home.snapshot(), "已读取全部设备状态。")

    async def set_light(ctx: ToolContext, args: LightArgs) -> ToolOutcome:
        home.set_light(args.room, args.on)
        label = _ROOM_LABEL[args.room]
        return outcome(home.snapshot(), f"{label}的灯已{'打开' if args.on else '关闭'}。")

    async def set_brightness(ctx: ToolContext, args: BrightnessArgs) -> ToolOutcome:
        home.set_brightness(args.room, args.level)
        label = _ROOM_LABEL[args.room]
        return outcome(home.snapshot(), f"{label}亮度已设为 {args.level}。")

    async def lock_door(ctx: ToolContext, args: LockArgs) -> ToolOutcome:
        home.set_lock(args.locked)
        return outcome(home.snapshot(), f"入户门已{'上锁' if args.locked else '开锁'}。")

    async def scene(ctx: ToolContext, args: SceneArgs) -> ToolOutcome:
        home.scene(args.name)
        label = {"home": "回家", "away": "离家", "sleep": "睡眠"}[args.name]
        return outcome(home.snapshot(), f"已切换到「{label}」场景。")

    return [
        ToolDefinition(
            name="mock_observe",
            description="读取模拟住宅的全部设备状态（灯、亮度、门锁、温度）。做任何动作前先看一眼。",
            args_model=ObserveArgs,
            handler=observe,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            output_model=MockSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="mock_set_light",
            description="开关某个房间的灯。动作会返回新的完整状态，不需要再单独观察。",
            args_model=LightArgs,
            handler=set_light,
            danger=DangerLevel.WRITE,
            output_model=MockSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="mock_set_brightness",
            description="设置某个房间的亮度（0-100）。大于 0 会同时开灯。",
            args_model=BrightnessArgs,
            handler=set_brightness,
            danger=DangerLevel.WRITE,
            output_model=MockSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="mock_lock_door",
            description="给入户门上锁或开锁。开锁不可撤销（人可能已经进出门），每次都要确认。",
            args_model=LockArgs,
            handler=lock_door,
            danger=DangerLevel.DESTRUCTIVE,
            # 不可撤销 + 影响物理安全：不参与 turn 内授权复用。
            always_confirm=True,
            output_model=MockSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="mock_scene",
            description="切换预设场景（回家 / 离家 / 睡眠）。一个动作会同时改变多台设备。",
            args_model=SceneArgs,
            handler=scene,
            danger=DangerLevel.WRITE,
            output_model=MockSnapshot,
            world="home",
        ),
    ]


__all__ = ["MockSnapshot", "build_mock_home_tools"]
