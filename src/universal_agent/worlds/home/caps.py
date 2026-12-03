"""Home World 的 capability 定义：Action 的契约层。

这一层的边界很关键：**它只说"能做什么"，不说"怎么做到"。**

- 它知道"灯可以开到 50% 亮度"，不知道命令走 MQTT 还是 HTTP；
- 它知道"门锁不可撤销"，不知道 QoS 是 1 还是 2；
- 它只认 `target` + 参数，不认 topic、payload、设备地址。

所以换实现（内存 → MQTT → Home Assistant）时，这一层一个字都不用改：换的是注入进来的
`HomeStore`。这也是"Action Contract"的全部含义——它不是接口，是一组**已经写好的
capability 定义 + 一个只依赖行为的存储协议**。

`target_type` 是这一层唯一的"类型知识"：`home_light_set_brightness` 声明自己作用于
`light`，于是拿它去调门锁时，世界会明确拒绝，而不是把 `brightness` 字段悄悄塞进锁里。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.worlds.home.model import Entity, EntityState, HomeError, HomeSnapshot

_MOCK_NOTE = "（当前连接的是模拟设备，状态在内存里，重启即复位）"


class HomeStore(Protocol):
    """capability 层对世界的最低要求：六个语义动作 + 一次观察。

    为什么是六个方法而不是一个 `apply(action, **kwargs)`：后者会把"动作名"变成字符串，
    于是每个实现都要写一遍 `if action == "turn_on": ...` 的分派，而分派里的分支
    没有任何类型检查——工具层辛苦建立的参数校验就白费了。

    六个方法看起来啰嗦，但每个实现只需要两行：发一条命令、返回新状态。
    """

    def observe(self) -> HomeSnapshot: ...

    def turn_on(self, target: str) -> Entity: ...

    def turn_off(self, target: str) -> Entity: ...

    def set_brightness(self, target: str, level: int) -> Entity: ...

    def lock(self, target: str) -> Entity: ...

    def unlock(self, target: str) -> Entity: ...

    def run_scene(self, name: str) -> HomeSnapshot: ...


class EmptyArgs(BaseModel):
    """观察不需要参数。用空的 pydantic 模型而不是 `BaseModel` 本身：
    后者没有字段校验，`model_json_schema()` 会生成一个不能用的 schema。"""


class TargetArgs(BaseModel):
    target: str = Field(
        description=(
            "实体 id（不是房间名）。必须先 home_observe 拿到真实 id，"
            "形如 light.living_room_main、lock.front_door"
        )
    )


class BrightnessArgs(TargetArgs):
    level: int = Field(ge=0, le=100, description="目标亮度 0-100；0 等于关灯")


class SceneArgs(BaseModel):
    name: Literal["home", "away", "sleep"] = Field(
        description="home=回家（客厅厨房灯开、门解锁）；away=离家（全关、上锁）；sleep=睡眠（仅卧室微亮）"
    )


def _format_state(state: EntityState) -> str:
    """状态压成一行 `key=value`。

    为什么不写成中文句子：模型需要**精确引用**某个字段（"brightness 是多少"），
    而自然语言描述每次措辞都可能不同，引用起来要靠猜。结构化的一行两者兼得。
    """
    parts: list[str] = []
    if state.power is not None:
        parts.append(f"power={state.power}")
    if state.brightness is not None:
        parts.append(f"brightness={state.brightness}")
    if state.locked is not None:
        parts.append(f"locked={'true' if state.locked else 'false'}")
    if state.temperature is not None:
        parts.append(f"temperature={state.temperature}")
    return " ".join(parts) or "（无状态字段）"


def _describe(snapshot: HomeSnapshot, highlight: str | None = None) -> str:
    lines = [f"共 {len(snapshot.entities)} 个实体（revision={snapshot.revision}）："]
    for entity in snapshot.entities:
        mark = "»" if entity.entity_id == highlight else "-"
        room = entity.metadata.get("room")
        suffix = f"（{room}）" if room else ""
        lines.append(
            f"{mark} {entity.entity_id} {entity.name}{suffix}：{_format_state(entity.state)}"
        )
    return "\n".join(lines)


def _success(
    entity: Entity, store: HomeStore, done: str
) -> ToolOutcome:
    snapshot = store.observe()
    return ToolOutcome(
        content=(
            f"{entity.name}（{entity.entity_id}）{done}。\n"
            f"状态：{_format_state(entity.state)}"
        ),
        value=snapshot.model_dump(mode="json", exclude_none=True),
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=entity.entity_id,
            observed=entity.state.model_dump(mode="json", exclude_none=True),
        ),
    )


def _failure(target: str, error: HomeError) -> ToolOutcome:
    return ToolOutcome(
        content=f"{target}：{error.message}",
        is_error=True,
        # 世界层的失败一律归到 TOOL_FAILED：对 Agent Loop 而言它们都是"这个动作没成"，
        # 细分在 action.status 里——那是给模型判断下一步用的，不是给重试策略用的。
        code=str(ErrorCode.TOOL_FAILED),
        action=ActionResult(
            status=error.status,
            target=target,
            detail=error.message,
        ),
    )


def _mismatch(target: str, problem: str, store: HomeStore) -> ToolOutcome:
    """命令被接受、也执行了，但状态没变。

    这是最需要单独报出来的一种失败：如果只说"失败"，模型会重发一次同样的命令；
    而实际情况是"再发十次也一样"。必须告诉它"命令生效了但设备没动"，
    它才会考虑换目标或者叫人来修。
    """
    snapshot = store.observe()
    found = snapshot.find(target)
    return ToolOutcome(
        content=f"{target}：命令已发出，但状态没有变化（{problem}）。重发同样的命令不会有用。",
        is_error=True,
        code=str(ErrorCode.TOOL_FAILED),
        value=snapshot.model_dump(mode="json", exclude_none=True),
        action=ActionResult(
            status=ActionStatus.MISMATCH,
            target=target,
            observed=found.state.model_dump(mode="json", exclude_none=True) if found else None,
            detail=problem,
        ),
    )


def build_home_tools(store: HomeStore, *, simulated: bool = False) -> list[ToolDefinition]:
    """造出这个 world 的全部 capability。

    `simulated` 只影响描述文案，不影响任何行为：模型需要知道"这是模拟设备"，
    否则它会跟用户说"灯已经开了"而用户家里其实什么都没发生。
    """
    note = _MOCK_NOTE if simulated else ""

    def act(
        fn: Callable[[], Entity],
        *,
        target: str,
        done: str,
        expect: Callable[[Entity], str | None] | None = None,
    ) -> ToolOutcome:
        """统一的三段式：执行 → 校验期望 → 变成 ActionResult。

        校验放在这里而不是各个 handler 里：**每个动作都应该被验证**，
        而"记得加验证"这件事不能靠人。少加一个，那个动作就会永远报成功。
        """
        try:
            entity = fn()
        except HomeError as exc:
            return _failure(target, exc)
        if expect is not None:
            problem = expect(entity)
            if problem is not None:
                return _mismatch(target, problem, store)
        return _success(entity, store, done)

    async def observe(ctx: ToolContext, args: EmptyArgs) -> ToolOutcome:
        snapshot = store.observe()
        return ToolOutcome(
            content=_describe(snapshot),
            value=snapshot.model_dump(mode="json", exclude_none=True),
        )

    async def turn_on(ctx: ToolContext, args: TargetArgs) -> ToolOutcome:
        return act(
            lambda: store.turn_on(args.target),
            target=args.target,
            done="已打开",
            expect=lambda e: None if e.state.power == "on" else "power 仍不是 on",
        )

    async def turn_off(ctx: ToolContext, args: TargetArgs) -> ToolOutcome:
        return act(
            lambda: store.turn_off(args.target),
            target=args.target,
            done="已关闭",
            expect=lambda e: None if e.state.power == "off" else "power 仍不是 off",
        )

    async def set_brightness(ctx: ToolContext, args: BrightnessArgs) -> ToolOutcome:
        return act(
            lambda: store.set_brightness(args.target, args.level),
            target=args.target,
            done=f"亮度已设为 {args.level}",
            expect=lambda e: (
                None
                if e.state.brightness == args.level
                else f"brightness 仍是 {e.state.brightness}，期望 {args.level}"
            ),
        )

    async def lock(ctx: ToolContext, args: TargetArgs) -> ToolOutcome:
        return act(
            lambda: store.lock(args.target),
            target=args.target,
            done="已上锁",
            expect=lambda e: None if e.state.locked is True else "locked 仍不是 true",
        )

    async def unlock(ctx: ToolContext, args: TargetArgs) -> ToolOutcome:
        return act(
            lambda: store.unlock(args.target),
            target=args.target,
            done="已开锁",
            expect=lambda e: None if e.state.locked is False else "locked 仍不是 false",
        )

    async def scene(ctx: ToolContext, args: SceneArgs) -> ToolOutcome:
        try:
            snapshot = store.run_scene(args.name)
        except HomeError as exc:
            return _failure(f"scene:{args.name}", exc)
        label = {"home": "回家", "away": "离家", "sleep": "睡眠"}[args.name]
        return ToolOutcome(
            content=f"已切换到「{label}」场景。\n{_describe(snapshot)}",
            value=snapshot.model_dump(mode="json", exclude_none=True),
            action=ActionResult(status=ActionStatus.SUCCEEDED, target=f"scene:{args.name}"),
        )

    return [
        ToolDefinition(
            name="home_observe",
            description=(
                "读取家庭里所有实体的当前状态。**做任何动作之前先调它**，"
                "从中拿到真实的 entity_id 与当前状态。" + note
            ),
            args_model=EmptyArgs,
            handler=observe,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_light_turn_on",
            description=f"打开一盏灯。target 必须是 light.* 的实体 id。动作会返回新状态。{note}",
            args_model=TargetArgs,
            handler=turn_on,
            danger=DangerLevel.WRITE,
            target_type="light",
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_light_turn_off",
            description=f"关闭一盏灯。{note}",
            args_model=TargetArgs,
            handler=turn_off,
            danger=DangerLevel.WRITE,
            target_type="light",
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_light_set_brightness",
            description=f"设置一盏灯的亮度（0-100，0 等于关灯）。{note}",
            args_model=BrightnessArgs,
            handler=set_brightness,
            danger=DangerLevel.WRITE,
            target_type="light",
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_lock_lock",
            description=f"给门锁上锁。上锁是安全的默认方向，可以直接做。{note}",
            args_model=TargetArgs,
            handler=lock,
            danger=DangerLevel.WRITE,
            target_type="lock",
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_lock_unlock",
            description=(
                f"给门锁开锁。开锁**不可撤销**（人可能已经进出门），每次都要用户确认。{note}"
            ),
            args_model=TargetArgs,
            handler=unlock,
            danger=DangerLevel.DESTRUCTIVE,
            always_confirm=True,
            target_type="lock",
            output_model=HomeSnapshot,
            world="home",
        ),
        ToolDefinition(
            name="home_scene",
            description=f"切换整屋场景（回家 / 离家 / 睡眠），一个动作改多台设备。{note}",
            args_model=SceneArgs,
            handler=scene,
            danger=DangerLevel.WRITE,
            output_model=HomeSnapshot,
            world="home",
        ),
    ]


__all__ = [
    "BrightnessArgs",
    "EmptyArgs",
    "HomeStore",
    "SceneArgs",
    "TargetArgs",
    "build_home_tools",
]
