"""记忆的跨项目隔离：A 的规矩不许出现在 B 的 system 里。

这一组测的不是"记忆能不能存"，而是**换工作区之后它归谁**。所以每条用例都从两个
真实目录出发，走 `Runtime.switch_workspace()` 这条生产路径——直接改
`settings.workspace` 也能让断言变绿，但那样恰好绕过了这次要修的重建，等于没测。

四个持有者必须一起换：配置里的 `memory_file`、`MemoryStore` 实例、四个工具的闭包、
以及 `agent()` 现造的 `MemorySource`。少换一个，症状都是"刚记下的东西搜不到"，
而它们各自的表现还不一样（写进旧文件 / 注入旧内容 / 读到旧记录），所以分开钉。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.memory.scope import MemoryScope
from universal_agent.memory.store import (
    MemorySource,
    MemoryStore,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
)

SELECTION = ModelSelection(provider="fake", model="m")

_CTX = ToolContext(session_id="s_isolation", turn=0, step=0)


def _workspaces(tmp_path: Path) -> tuple[Path, Path]:
    """两个真实工作区。返回 resolved 路径：`switch_workspace` 会 resolve，比不了未解析的。"""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a.resolve(), b.resolve()


def _settings(a: Path, b: Path, *, memory_file: Path | None = None) -> Settings:
    """A 是当前工作区，B 在白名单里——与 UI 里"能切过去"的形态一致。"""
    data = a / ".ua"
    return Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=memory_file or data / "memory.jsonl",
    )


async def _runtime_for(settings: Settings) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


async def _runtime(a: Path, b: Path) -> Runtime:
    return await _runtime_for(_settings(a, b))


async def _call(runtime: Runtime, name: str, **kwargs: object) -> object:
    """调一个**注册表里**的工具，而不是新造一个。

    这是重点：`build_memory_tools` 的 handler 把 store 闭在闭包里，新造的工具永远指向
    新 store，只有注册表里那一个才可能还指着旧的。
    """
    tool: ToolDefinition = runtime.tools.require(name)
    return await tool.handler(_CTX, tool.args_model(**kwargs))


def _store_of(tool: ToolDefinition) -> MemoryStore:
    """从 handler 的闭包里取出它捕获的 store。

    断言"闭包里是谁"而不是"代码看起来对不对"：换 store 却不重注册时，代码读起来
    完全正常，只有闭包知道真相。
    """
    for cell in tool.handler.__closure__ or ():
        try:
            value = cell.cell_contents
        except ValueError:  # pragma: no cover - 尚未绑定的空 cell
            continue
        if isinstance(value, MemoryStore):
            return value
    raise AssertionError(f"{tool.name} 的闭包里没有 MemoryStore")


async def test_memory_follows_workspace_and_comes_back(tmp_path: Path) -> None:
    """A 写 → 切到 B（看不到）→ B 写（落 B 的盘）→ 切回 A（A 的还在）。"""
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        await _call(runtime, "memory_write", text="A 项目部署用 uvicorn", tags="部署", kind="rule")
        assert "uvicorn" in (a / ".ua" / "memory.jsonl").read_text(encoding="utf-8")

        runtime.switch_workspace(b)

        assert runtime.memory.path == b / ".ua" / "memory.jsonl"
        # B 里一条都没有：既不是"检索不到"，也不是"注入了但对不上关键词"。
        assert runtime.memory.all() == []
        assert runtime.memory.search("uvicorn") == []

        await _call(runtime, "memory_write", text="B 项目部署用 gunicorn", tags="部署", kind="rule")

        b_file = b / ".ua" / "memory.jsonl"
        assert b_file.exists(), "写进 B 的记忆必须落在 B 自己的文件里"
        assert "gunicorn" in b_file.read_text(encoding="utf-8")
        assert "gunicorn" not in (a / ".ua" / "memory.jsonl").read_text(encoding="utf-8")

        runtime.switch_workspace(a)

        assert runtime.memory.path == a / ".ua" / "memory.jsonl"
        assert [record.text for record in runtime.memory.rules()] == ["A 项目部署用 uvicorn"]
        assert runtime.memory.search("gunicorn") == []
    finally:
        await runtime.close()


async def test_store_tools_and_source_share_the_rebuilt_instance(tmp_path: Path) -> None:
    """三处持有者必须都指向 `runtime.memory`（同一个当前实例）。

    只对一处而不同时对其余，故障是静默的：工具写旧文件、source 注入旧内容、
    `search` 读新文件，三者各自看起来都能用。
    """
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        runtime.switch_workspace(b)

        assert runtime.memory.path == b / ".ua" / "memory.jsonl"
        for name in ("memory_write", "memory_search", "memory_update", "memory_forget"):
            assert _store_of(runtime.tools.require(name)) is runtime.memory, name

        log = await runtime.new_session(title="B 的会话")
        agent = runtime.agent(log)
        sources = [source for source in agent._sources if isinstance(source, MemorySource)]
        assert len(sources) == 1
        assert sources[0]._store is runtime.memory
    finally:
        await runtime.close()


def _scope_of(tool: ToolDefinition) -> MemoryScope:
    """从 handler 的闭包里取出它捕获的 `MemoryScope`。

    与 `_store_of` 同一个理由，但对象更小、更容易被"看起来对"骗过去：新造一个
    `MemoryScope()` 传进去，代码完全说得通，只有闭包知道它是不是那一个。
    """
    for cell in tool.handler.__closure__ or ():
        try:
            value = cell.cell_contents
        except ValueError:  # pragma: no cover - 尚未绑定的空 cell
            continue
        if isinstance(value, MemoryScope):
            return value
    raise AssertionError(f"{tool.name} 的闭包里没有 MemoryScope")


def _memory_source(agent: object) -> MemorySource:
    sources = [source for source in agent._sources if isinstance(source, MemorySource)]  # type: ignore[attr-defined]
    assert len(sources) == 1
    return sources[0]


async def test_source_and_tools_share_one_scope_object(tmp_path: Path) -> None:
    """注入侧与工具侧必须是**同一个** `MemoryScope` 实例，不是两个等值的。

    等值就够了的话，`visible` 每轮现算这件事就失去了意义：profile 一换，两边各自
    拿着自己的副本，一个按新身份渲染、一个按旧身份判越权。
    """
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        log = await runtime.new_session(title="scope 一致性")
        source = _memory_source(runtime.agent(log))

        assert source._scope is runtime._memory_scope
        for name in ("memory_write", "memory_search", "memory_update", "memory_forget"):
            assert _scope_of(runtime.tools.require(name)) is runtime._memory_scope, name
    finally:
        await runtime.close()


async def test_workspace_switch_keeps_scope_shared(tmp_path: Path) -> None:
    """换工作区会重建 store 与工具——重注册时必须把**原来那个** scope 传回去。

    漏传的症状很隐蔽：新工具拿到默认 `MemoryScope(profile="default")`，于是注入侧
    按旧 profile 过滤、工具按默认 profile 判越权，"有些记忆搜得到却改不了"。
    """
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        scope = runtime._memory_scope
        runtime.switch_workspace(b)

        assert runtime._memory_scope is scope, "scope 与工作区无关，不该跟着重建"
        for name in ("memory_write", "memory_search", "memory_update", "memory_forget"):
            assert _scope_of(runtime.tools.require(name)) is scope, name

        log = await runtime.new_session(title="切换之后")
        assert _memory_source(runtime.agent(log))._scope is scope
    finally:
        await runtime.close()


async def test_profile_rebind_updates_scope_for_both_sides(tmp_path: Path) -> None:
    """换 profile 不能重建 scope——只能改它的内容，否则 source 手里那个永远改不到。

    `rebind_agent` 只换 executor/services，不换 sources（阶段 0 核实过），所以
    "每轮传一个新 scope"这条路对注入侧无效。这里钉的是"传引用、改内容"。
    """
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        log = await runtime.new_session(title="换 profile")
        agent = runtime.agent(log)
        source = _memory_source(agent)
        assert source._scope.profile == "default"

        runtime.rebind_agent(agent, log, profile="home_only")

        assert runtime._memory_scope.profile == "home_only"
        assert source._scope.profile == "home_only", "注入侧必须立刻看到新身份"
        assert _scope_of(runtime.tools.require("memory_write")) is source._scope
    finally:
        await runtime.close()


async def test_new_workspace_system_prompt_carries_no_old_memory(tmp_path: Path) -> None:
    """要求 7 的直接形态：B 的 system 里不能出现 A 记下的那句话。"""
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        await _call(runtime, "memory_write", text="A 项目部署用 uvicorn", tags="部署", kind="rule")
        log = await runtime.new_session(title="跨工作区的会话")
        spec = runtime.llm.prepare()

        before = runtime.agent(log)._system_prompt(spec).text
        assert "uvicorn" in before, "前提没成立：A 的规则本来就没被注入"

        runtime.switch_workspace(b)

        after = runtime.agent(log)._system_prompt(spec).text
        assert "uvicorn" not in after
    finally:
        await runtime.close()


def test_memory_file_outside_the_workspace_is_not_moved(tmp_path: Path) -> None:
    """写了 workspace 之外的绝对路径，就是"所有项目共用一份记忆"，不许替他搬。

    这条和上面几条方向相反，放在一起才说明判据是"文件在不在 workspace 里面"，
    而不是"每次切换都改 memory_file"。
    """
    a, b = _workspaces(tmp_path)
    shared = tmp_path / "shared" / "memory.jsonl"
    settings = Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=a / ".ua",
        skills_dir=a / ".ua" / "skills",
        memory_file=shared,
    )

    settings.rebind_workspace(b)

    assert settings.workspace == b
    assert settings.memory_file == shared


def test_switching_workspace_drops_idle_resident_agents(tmp_path: Path) -> None:
    """常驻 Agent 的 sources 里握着旧 `MemorySource`，切工作区必须让它重建。

    `_resident` 把 `(log, agent)` 缓存在 API 层，`rebind_agent` 不换 sources——所以
    "切了工作区但没清缓存"会让下一个请求继续注入旧项目的记忆。这里从 HTTP 层看，
    因为缓存在这一层。
    """
    a, b = _workspaces(tmp_path)
    settings = _settings(a, b)
    runtime = asyncio.run(_runtime(a, b))
    app = create_app(settings, runtime=runtime)

    # FIX-02 后管理/审批接口要求本机回环 + 管理凭据；测试从装配注入的值读取。
    client = TestClient(app, client=("127.0.0.1", 50000))
    client.headers.update({"x-ua-control-token": app.state.admin_token})  # type: ignore[attr-defined]
    with client:
        session_id = client.post("/sessions", json={"title": "常驻"}).json()["session_id"]
        status_url = f"/sessions/{session_id}/status"
        assert client.get(status_url).json()["resident"] is False

        # `/inject` 不启动 turn，但会建常驻 Agent——正好用来把缓存填上。
        client.post(f"/sessions/{session_id}/inject", json={"text": "记一下"})
        assert client.get(status_url).json()["resident"] is True

        switched = client.post("/workspace/switch", json={"path": str(b)})
        assert switched.status_code == 200
        assert client.get(status_url).json()["resident"] is False


async def test_preference_follows_workspace_like_rules(tmp_path: Path) -> None:
    """偏好属于**当前工作区**：切过去之后就只读新文件里的那几条。

    这是"scope=workspace"这个决定的直接后果，也是它的代价。写在这里，是为了让它
    以后被改掉时先红一次，而不是等到某个用户发现"换个项目偏好就丢了"。
    """
    a, b = _workspaces(tmp_path)
    runtime = await _runtime(a, b)
    try:
        await _call(runtime, "memory_write", text="回答尽量简洁", kind="preference")
        log = await runtime.new_session(title="偏好的归属")
        spec = runtime.llm.prepare()
        assert "回答尽量简洁" in runtime.agent(log)._system_prompt(spec).text

        runtime.switch_workspace(b)

        assert runtime.memory.preferences() == []
        assert "回答尽量简洁" not in runtime.agent(log)._system_prompt(spec).text

        runtime.switch_workspace(a)

        assert "回答尽量简洁" in runtime.agent(log)._system_prompt(spec).text
    finally:
        await runtime.close()


async def test_external_memory_file_shares_preferences_across_workspaces(tmp_path: Path) -> None:
    """把 `UA_MEMORY_FILE` 指到工作区外，偏好就跟着文件跨项目共享——不需要新代码。

    这是"偏好属于当前工作区"的**另一半**：可见范围等于记忆文件的可见范围。两条用例
    放在一起，才说明这个语义不是靠 scope token 硬编码出来的。
    """
    a, b = _workspaces(tmp_path)
    shared = tmp_path / "shared" / "memory.jsonl"
    runtime = await _runtime_for(_settings(a, b, memory_file=shared))
    try:
        await _call(runtime, "memory_write", text="回答尽量简洁", kind="preference")

        runtime.switch_workspace(b)

        assert runtime.memory.path == shared, "工作区外的记忆文件不该被搬走"
        log = await runtime.new_session(title="共享记忆")
        assert "回答尽量简洁" in runtime.agent(log)._system_prompt(runtime.llm.prepare()).text
        assert [record.text for record in runtime.memory.preferences()] == ["回答尽量简洁"]
    finally:
        await runtime.close()
