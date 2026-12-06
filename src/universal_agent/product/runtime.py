"""装配层：把各层实例拼成一个能对话的 Agent。

这是**唯一**允许知道全部层的地方。上层（CLI / HTTP）只跟 `Runtime` 打交道，
所以换 UI 不需要改装配，装配改了也不需要改 UI。

`Runtime` 不做两件事，刻意的：

- **不拥有对话状态**：状态在 `SessionLog` 里。Runtime 可以被重建（进程重启），会话不会丢。
- **不缓存 Agent**：一个 session 可以同时被两个 Agent 打开吗？不行。所以 `agent()` 每次
  都基于同一个 `SessionLog` 实例构造，调用方负责"一个 session 只跑一个 turn"。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from universal_agent.execution.local import LocalExecution, Workspace
from universal_agent.extensions.connector import HttpConnector, load_connector
from universal_agent.extensions.skill import SkillRegistry, SkillSource
from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.events import TypedEventBus
from universal_agent.kernel.ids import SessionId, new_session_id
from universal_agent.llm.openai_compat import OpenAiCompatAdapter, OpenAiCompatConfig
from universal_agent.llm.registry import LlmRegistry
from universal_agent.memory.store import MemorySource, MemoryStore, build_memory_tools
from universal_agent.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    Approver,
    PermissionMode,
    Policy,
)
from universal_agent.product.config import Settings
from universal_agent.product.profiles import StaticSource, resolve, select
from universal_agent.runtime.agent import Agent, AgentConfig, TurnResult
from universal_agent.runtime.prompt import ContextSource
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore, SessionMeta
from universal_agent.tools.builtin import build_default_tools
from universal_agent.tools.builtin.task import (
    SubagentRequest,
    SubagentResult,
    SubagentSpawner,
)
from universal_agent.tools.executor import ToolExecutor
from universal_agent.tools.registry import ToolRegistry
from universal_agent.tools.spill import SpillStore
from universal_agent.worlds.home import build_home_tools, build_mock_home_tools
from universal_agent.worlds.home.ha import HaHomeStore
from universal_agent.worlds.home.mqtt import MqttHomeStore
from universal_agent.worlds.mobile import (
    AdbMobileStore,
    AttachmentStore,
    build_fake_mobile_tools,
    build_mobile_tools,
)
from universal_agent.worlds.mobile.vision import OpenAiVisionLocator

_LOGGER = logging.getLogger(__name__)


class Runtime:
    def __init__(
        self,
        settings: Settings,
        *,
        llm: LlmRegistry,
        store: JsonlStore,
        tools: ToolRegistry,
        skills: SkillRegistry,
        memory: MemoryStore,
        execution: LocalExecution,
        spill: SpillStore,
        home_store: MqttHomeStore | None = None,
        clock: Clock | None = None,
        connectors: Sequence[HttpConnector] = (),
        vision: OpenAiVisionLocator | None = None,
    ) -> None:
        self.settings = settings
        self.llm = llm
        self.store = store
        self.tools = tools
        self.skills = skills
        self.memory = memory
        self.execution = execution
        self.spill = spill
        self.home_store = home_store
        self.clock = clock or SystemClock()
        self._connectors = list(connectors)
        self._vision = vision

    # —— 装配 ——

    @classmethod
    async def create(
        cls,
        settings: Settings,
        *,
        llm: LlmRegistry | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
    ) -> Runtime:
        # `llm` 注入点：测试用假 provider，生产用环境变量装配。
        registry = llm or LlmRegistry.from_env(settings.llm, transport=transport)
        workspace = Workspace(settings.workspace)
        execution = LocalExecution(
            workspace, max_output_chars=settings.shell_max_output_chars
        )
        # 落盘目录固定在工作区内的 `.ua/spill`：模型已经有 read_file，能直接读回全文。
        # 放到数据目录会让模型读不到，那就得多一个读取工具，代价大于收益。
        spill = SpillStore(
            settings.workspace / ".ua" / "spill",
            workspace_root=settings.workspace,
            max_inline_chars=settings.spill_max_inline_chars,
        )

        memory = MemoryStore(settings.memory_file)
        tools = ToolRegistry()
        tools.extend(build_default_tools(execution))
        tools.extend(build_memory_tools(memory))
        # World 的装配只有这几行。接入第二个世界改的是"装哪个工具集"与"用哪个 store"，
        # 不是"Agent 怎么跑"。capability 定义（caps.py）两边共用。
        home_store: MqttHomeStore | None = None
        if settings.home_world == "mock":
            tools.extend(build_mock_home_tools())
        elif settings.home_world == "mqtt":
            home_store = MqttHomeStore(
                settings.mqtt_host,
                settings.mqtt_port,
                prefix=settings.home_topic_prefix,
                timeout_s=settings.mqtt_timeout_s,
            )
            # 连不上**就让启动失败**，不静默降级到 mock：用户以为在控制真设备，
            # 实际在操作内存里的假灯，是比启动失败严重得多的错误。
            home_store.start()
            tools.extend(build_home_tools(home_store))
        elif settings.home_world == "ha":
            ha_store = HaHomeStore(
                settings.ha_url, settings.ha_token, timeout_s=settings.ha_timeout_s
            )
            # 与 MQTT 同样的原则：连不上就让启动失败。HA 尤其危险——它连不上时
            # `/api/states` 直接报错，若静默降级成"0 个实体"，模型会回答"你家里没有设备"。
            count = ha_store.probe()
            _LOGGER.info("home world: Home Assistant %s（%d 个实体）", settings.ha_url, count)
            tools.extend(build_home_tools(ha_store))

        # 手机世界：与 Home 并列的装配件，装不装只由 `mobile_world` 决定。
        # 这里**不在启动时探设备**：手机没插不该让整个 Agent 起不来——它是可选配件，
        # 而不是像 MQTT 那样"配了就是要用"的主链路。首次调用返回 UNREACHABLE 更准确。
        vision: OpenAiVisionLocator | None = None
        if settings.mobile_world == "adb":
            attachments = AttachmentStore(
                settings.attachments_dir, workspace_root=settings.workspace
            )
            vision = _build_vision_locator(settings)
            tools.extend(
                build_mobile_tools(
                    AdbMobileStore(
                        settings.mobile_serial,
                        adb_path=settings.mobile_adb_path,
                        timeout_s=settings.mobile_adb_timeout_s,
                        attachments=attachments,
                    ),
                    vision=vision,
                    attachments=attachments,
                    auto_vision=settings.mobile_vision_auto,
                )
            )
        elif settings.mobile_world == "fake":
            # 假手机只用于离线验证：它的数据全是样本，会明确标注 `simulated`。
            tools.extend(
                build_fake_mobile_tools(
                    AttachmentStore(settings.attachments_dir, workspace_root=settings.workspace)
                )
            )

        connectors: list[HttpConnector] = []
        for raw in _load_connectors(settings.connectors_file):
            connector = load_connector(raw)
            connectors.append(connector)
            tools.extend(connector.tools())

        skills = SkillRegistry.load_dir(settings.skills_dir)
        return cls(
            settings,
            llm=registry,
            store=JsonlStore(settings.session_dir),
            tools=tools,
            skills=skills,
            memory=memory,
            execution=execution,
            spill=spill,
            home_store=home_store,
            clock=clock,
            connectors=connectors,
            vision=vision,
        )

    # —— 会话 ——

    async def new_session(
        self,
        *,
        title: str | None = None,
        cwd: str | Path | None = None,
        parent_session: str | None = None,
    ) -> SessionLog:
        return await SessionLog.create(
            self.store,
            self.clock,
            session_id=new_session_id(self.clock.now()),
            title=title,
            cwd=str(cwd or self.settings.workspace),
            parent_session=parent_session,
        )

    async def open_session(self, session_id: str) -> SessionLog:
        return await SessionLog.load(self.store, self.clock, SessionId(session_id))

    async def list_sessions(self) -> list[SessionMeta]:
        metas = await self.store.list_meta()
        return sorted(metas, key=lambda meta: meta.created, reverse=True)

    def build_agent(
        self,
        log: SessionLog,
        *,
        profile: str = "default",
        **kwargs: Any,
    ) -> Agent:
        """按 profile 名造一个 Agent 实例。

        这是"同一个 Agent Core + 不同装配"的唯一入口。名字比 `agent(profile=...)`
        更能表达意图：调用方说的是"给我一个 home_only 的 Agent"，而不是"我要构造一个
        Agent 并且顺便传一个 profile 参数"。
        """
        return self.agent(log, profile=profile, **kwargs)

    def agent(
        self,
        log: SessionLog,
        *,
        approver: Approver | None = None,
        permission: PermissionMode | None = None,
        bus: TypedEventBus | None = None,
        sources: Sequence[ContextSource] = (),
        config: AgentConfig | None = None,
        cancel: CancelToken | None = None,
        allow_subagents: bool = True,
        profile: str = "default",
        tools: ToolRegistry | None = None,
    ) -> Agent:
        async def on_ask(request: ApprovalRequest) -> None:
            log.approval_asked(
                request.tool_call_id,
                request.tool,
                str(request.danger),
                request.reason,
                request.arguments,
            )

        async def on_decided(request: ApprovalRequest, outcome: ApprovalOutcome) -> None:
            log.approval_decided(
                request.tool_call_id, approved=outcome.approved, note=outcome.note
            )

        spec = resolve(profile)
        # 显式传入的 `tools` 优先：子代理会用父代理裁剪过的注册表调回来，
        # 那时不该再按 profile 裁一次（会把 task 自己裁掉）。
        if tools is not None:
            registry = tools
        else:
            selected = select(self.tools.names, spec.tools)
            if spec.tools is not None and not selected:
                # 拼错一个字符（`hom_*`）会让 profile 静默地变成一个什么都不能做的 Agent，
                # 而现象是"模型说它没有工具"——不报错、极难查。宁可启动就失败。
                raise ValueError(f"profile {profile!r} 没选中任何工具，检查 patterns={spec.tools}")
            registry = self.tools if len(selected) == len(self.tools) else self.tools.subset(selected)

        mode = permission or self.settings.permission
        executor = ToolExecutor(
            registry,
            Policy(mode=mode),
            approver=approver,
            approval_timeout_s=self.settings.approval_timeout_s,
            clock=self.clock,
            on_ask=on_ask,
            on_decided=on_decided,
            spill=self.spill,
            remember_approvals=self.settings.remember_approvals,
        )
        services: dict[str, object] = {
            "execution": self.execution,
            "memory": self.memory,
            "skills": self.skills,
        }
        # 子代理能力是**按需注入**的：子代理自己的 services 里没有它，于是 `task` 工具
        # 在子代理里会明确返回"不可用"。这比一个 max_depth 计数器可靠——计数器漏减一次
        # 就是无限递归，而"服务不存在"没有状态可以搞错。
        if allow_subagents:
            # 把**当前这个 Agent 的**注册表往下传，而不是 self.tools（全量）。
            # 否则 home_only 的 Agent 派出的子代理会拿到完整工具集，限制变成摆设。
            services["subagent"] = self._make_spawner(
                log, approver, mode, registry=registry, profile=profile
            )

        return Agent(
            log=log,
            llm=self.llm,
            executor=executor,
            bus=bus,
            sources=[
                SkillSource(self.skills),
                MemorySource(self.memory),
                # profile 的 prompt 片段排在技能与记忆之前：它定义"我是谁、能做什么"，
                # 而技能与记忆是"怎么做"和"记得什么"。
                *([StaticSource(spec.title, spec.prompt)] if spec.prompt else []),
                *sources,
            ],
            services=services,
            cancel=cancel,
            clock=self.clock,
            config=config
            or AgentConfig(
                max_steps=self.settings.max_steps, max_chars=self.settings.max_prompt_chars
            ),
        )

    # —— 子代理 ——

    def _make_spawner(
        self,
        parent_log: SessionLog,
        approver: Approver | None,
        permission: PermissionMode,
        *,
        registry: ToolRegistry,
        profile: str,
    ) -> SubagentSpawner:
        """造一个"开子会话并跑完一个 turn"的闭包，交给 `task` 工具。

        闭包而不是类：它捕获的三样东西（父日志、审批通道、档位）都是这次装配的局部状态，
        单独建一个类只会多一层无实质内容的样板。
        """

        async def spawn(
            request: SubagentRequest, cancel: CancelToken | None
        ) -> SubagentResult:
            child_log = await self.new_session(
                # 前缀让侧栏一眼看出这是子会话；标题本身由模型给，通常就是任务名。
                title=f"↳ {request.title}",
                cwd=parent_log.meta.cwd,
                parent_session=str(parent_log.session_id),
            )
            # 父给了 capabilities 就按它裁，没给就继承父的注册表（不是全量）。
            # 两种路径都从 `registry` 出发，所以子代理**永远不会比父更大**。
            if request.capabilities:
                names = select(registry.names, request.capabilities)
                child_registry = registry.subset(names)
            else:
                child_registry = registry
            child_cancel = cancel.child() if cancel is not None else None
            relay = (
                _RelayApprover(approver, str(parent_log.session_id))
                if approver is not None
                else None
            )
            agent = self.agent(
                child_log,
                approver=relay,
                permission=permission,
                cancel=child_cancel,
                allow_subagents=False,
                profile=profile,
                tools=child_registry,
            )
            agent.send(request.prompt)
            result = await _run_child(agent)
            if result is None:  # pragma: no cover - 输入非空必然有 turn
                return SubagentResult(
                    session_id=str(child_log.session_id),
                    text="",
                    reason="error",
                    steps=0,
                    error="turn did not run",
                )
            return SubagentResult(
                session_id=str(child_log.session_id),
                text=result.text,
                reason=str(result.reason),
                steps=result.steps,
                error=_error_message(result.error),
            )

        return spawn

    async def close(self) -> None:
        if self.home_store is not None:
            self.home_store.close()
        for connector in self._connectors:
            await connector.aclose()
        if self._vision is not None:
            await self._vision.aclose()
        await self.llm.aclose()
        await self.store.close()


class _RelayApprover:
    """把子代理的审批请求转发到父会话。

    审批 UI 是按会话轮询的（`GET /sessions/{id}/approvals`）。子代理有自己的 session_id，
    原样交给 broker 的话，前端在父会话看不到任何弹窗——子代理会一直等到 300s 超时被拒，
    而用户只看到"任务卡住了"。

    改写 session_id 之后，用户看到的是"父对话要求批准一个写操作"，这正是他需要的上下文。
    `tool_call_id` 不改：它是全局唯一的随机串，broker 靠它定位等待中的 future。
    """

    def __init__(self, inner: Approver, parent_session: str) -> None:
        self._inner = inner
        self._parent = parent_session

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        return await self._inner.approve(
            request.model_copy(update={"session_id": self._parent})
        )


async def _run_child(agent: Agent) -> TurnResult | None:
    """跑完子代理的一个 turn，并保证它在父被硬取消时仍有收尾的机会。

    父取消时，工具执行器的看门狗会直接 `task.cancel()` 打断这个协程。子代理自己
    已经通过 `CancelToken` 的父子级联收到通知，只要让它跑完最后几步，就会正常写下
    `turn/end{aborted}`；被硬切断则会留下一条半开的 turn——而恢复逻辑要靠 turn/end
    判断那一轮到底结束没有。

    所以这里 shield + uncancel：先吸收这次取消，再等子协程自己收敛，最后把取消继续往上抛。
    等待设上限，避免子代理卡在一个不检查取消的调用上（比如网关不响应）时永远等下去。
    """
    inner = asyncio.ensure_future(agent.run_turn())
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None:
            # 3.11+：撤销一次取消计数，否则下面任何 await 都会立刻再抛。
            current.uncancel()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(asyncio.shield(inner), timeout=10)
        raise


def _error_message(error: dict[str, Any] | None) -> str | None:
    if not error:
        return None
    message = error.get("message")
    code = error.get("code")
    if isinstance(message, str) and message:
        return f"{code}: {message}" if code else message
    return str(code) if code else None


def _build_vision_locator(settings: Settings) -> OpenAiVisionLocator | None:
    """三项配置齐备才造视觉定位器，缺任何一项就返回 None（`mobile_locate` 随之不注册）。

    不在这里探活：视觉端点不可达不该让 Agent 起不来——它是可选兜底，不是主链路。
    真调不通时 `mobile_locate` 会如实报错，比启动时"悄悄不装"更容易查。
    """
    if not (
        settings.mobile_vision_base_url
        and settings.mobile_vision_api_key
        and settings.mobile_vision_model
    ):
        _LOGGER.info("mobile vision: 未配齐 UA_MOBILE_VISION_*，不注册 mobile_locate")
        return None
    extra_body = (
        {"reasoning_effort": settings.mobile_vision_reasoning_effort}
        if settings.mobile_vision_reasoning_effort
        else {}
    )
    adapter = OpenAiCompatAdapter(
        OpenAiCompatConfig(
            base_url=settings.mobile_vision_base_url,
            api_key=SecretStr(settings.mobile_vision_api_key),
            include_usage=False,
            timeout=120.0,
            extra_body=extra_body,
        )
    )
    return OpenAiVisionLocator(
        adapter,
        settings.mobile_vision_model,
        max_tokens=settings.mobile_vision_max_tokens,
    )


def _load_connectors(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("connectors", [])
    if not isinstance(data, list):
        raise ValueError(f"connectors file must contain a list: {path}")
    return [item for item in data if isinstance(item, dict)]
