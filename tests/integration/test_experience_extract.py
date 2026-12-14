"""后台提炼的**接线**契约：装配层给了什么、Agent 拿到了什么、子会话能做什么。

单元测试（`tests/unit/test_experience_watch.py`）证明调度本身是对的；这里证明它在真
的装配里被正确地接上。五件事，每一件都不是"能不能跑"而是"能不能被绕过"：

1. **`off` 连 Watcher 都不建**。建了但不干活，等于给"其实在跑"留了个口子。
2. **`ask` 不写候选**。后台没有可用的审批通道，所以它的正确答案是不提炼。
3. **子会话只有 `experience_write`**。没有 confirm / reject / update / forget，
   "自己写一条、自己批一条"在工具集上就表达不出来。
4. **出处验的是父会话**，且轮次用 Digest 的锚点——用子会话自己的第 1 轮去核对父会话，
   结果是"每条证据都不在第 1 轮"，一条也写不进来。
5. **跨轮的证据真的能过**。这是 E1-4 阶段一修的那条路，端到端再走一遍。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from universal_agent.agent.context.experience.origin import build_origin_verifier
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.intelligence.contracts.types import LlmRequest, StreamChunk
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

CITABLE = re.compile(r"可引用的 seq（只能填这些，逗号分隔）：([0-9, ]+)")
SELECTION = ModelSelection(provider="fake", model="m")


# ------------------------------------------------------------------ 装配


def settings_with(tmp_path: Path, mode: str, *, permission: PermissionMode) -> Settings:
    """不 import `test_product.settings_for`：那要靠 pytest 的收集顺序把 `tests/e2e`
    塞进 `sys.path`（`e` 在 `i` 前面才碰巧成立），换一个 `-k` 就会 ImportError。"""
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        experience_extract=mode,
    )


async def runtime_with(
    tmp_path: Path, mode: str, script: list[list[StreamChunk]], *, permission: PermissionMode
) -> tuple[Runtime, ScriptedExtractor]:
    fake = ScriptedExtractor(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        settings_with(tmp_path, mode, permission=permission), llm=registry
    )
    return runtime, fake


class ScriptedExtractor:
    """父会话按脚本回放；脚本用完之后，把后续调用当成**提炼子会话**来演。

    子会话要引用的 seq 从提示词里读——这正是要验证的那件事：交给模型的那串数字必须
    是它真能填的。写死一个 seq 的测试只能证明"服务端会拒绝错的"，证明不了"对的能过"。
    """

    name = "fake"

    def __init__(self, parent: list[list[StreamChunk]]) -> None:
        self._parent = list(parent)
        self._child_steps = 0
        self.requests: list[LlmRequest] = []
        self.writes: list[dict[str, object]] = []
        # 让提炼子会话的模型调用直接炸掉。父会话脚本用完之后才会走到这里，所以
        # 打开它只影响子会话，不影响被测的主链路。
        self.crash_children = False

    @property
    def calls(self) -> int:
        return len(self.requests)

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        chunks = self._parent.pop(0) if self._parent else self._child(request)

        async def generator() -> AsyncIterator[StreamChunk]:
            for chunk in chunks:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                yield chunk

        return generator()

    def _child(self, request: LlmRequest) -> list[StreamChunk]:
        if self.crash_children:
            raise RuntimeError("子会话的模型调用炸了")
        self._child_steps += 1
        if self._child_steps > 1:
            return text_stream("没有更多要写的了")
        seqs = _citable_seqs(request)
        quote = _quote_from(request)
        self.writes.append({"seqs": seqs, "observed": quote})
        return tool_stream(
            [
                (
                    "w1",
                    "experience_write",
                    {
                        "text": "取文件之前先确认它存在；缺文件时先建再取，别直接读",
                        "type": "solution",
                        "conditions": "路径来自上一次调用",
                        # 逐字摘录：从材料里抄一行，写死的字符串过不了引用校验。
                        "observed": quote,
                        "seqs": seqs,
                    },
                )
            ]
        )


_FENCED_LINE = re.compile(r"^[ \t]*\| ?(.+)$", re.MULTILINE)


def _quote_from(request: LlmRequest) -> str:
    """从证据材料里抄一行原文（去掉 digest 的 `| ` 前缀），作为 `observed`。

    `experience_write` 会核对这段原文是否逐字出现在被引用事件里，所以它必须真的从
    材料里取——写死一句只能测到拒绝分支。
    """
    for match in _FENCED_LINE.finditer(_request_text(request)):
        line = match.group(1).strip()
        if len(line) >= 6:
            return line[:60]
    return ""


def _request_text(request: LlmRequest) -> str:
    parts: list[str] = []
    for message in request.messages:
        for block in getattr(message, "content", ()) or ():
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _citable_seqs(request: LlmRequest) -> str:
    found = CITABLE.search(_request_text(request))
    assert found is not None, "提炼提示词里没有可引用的 seq 清单——模型只能猜"
    return found.group(1)


# ------------------------------------------------------------------ 装配契约


async def test_off_builds_no_watcher_at_all(tmp_path: Path) -> None:
    """`off` 不是"建了但不干活"：连 Watcher 都不该存在。

    建了但不干活，等于给"其实在跑"留了个口子——而这条链路的每一步都只在后台
    留一行日志，没人看得出来。
    """
    runtime, _ = await runtime_with(tmp_path, "off", [], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="s")
        agent = runtime.agent(log)
        assert agent._watcher is None
        assert "experience_extract" not in agent._services
    finally:
        await runtime.close()


async def test_allow_wires_a_watcher(tmp_path: Path) -> None:
    runtime, _ = await runtime_with(tmp_path, "allow", [], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="s")
        agent = runtime.agent(log)
        assert agent._watcher is not None
        assert agent._watcher.mode == "allow"
    finally:
        await runtime.close()


async def test_a_subagent_never_gets_the_extract_hook(tmp_path: Path) -> None:
    """提炼子会话自己不能再提炼。

    少了这一条，一条自己喂自己的链路会开始繁殖会话：每个会话都在生会话。
    """
    runtime, _ = await runtime_with(tmp_path, "allow", [], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父")
        # `_make_spawner` 走的就是这条路：`tools` 非 None = 这是一个子代理。
        child = runtime.agent(log, tools=runtime.tools.subset(("read_file",)))
        assert child._watcher is None
    finally:
        await runtime.close()


async def test_the_child_registry_holds_only_experience_write(tmp_path: Path) -> None:
    """子会话的工具集只有一条：写候选。

    没有 confirm / reject / update / forget，于是"自己写一条、自己批一条"在工具集上
    就表达不出来——这比在提示词里写"不许自己批"可靠得多。
    """
    runtime, _ = await runtime_with(tmp_path, "allow", [], permission=PermissionMode.ALLOW)
    try:
        registry = runtime._experience_write_registry(turn=2, kind="failure_then_success")
        assert registry.names == ("experience_write",)
    finally:
        await runtime.close()


async def test_the_extract_verifier_reads_the_parent_log(tmp_path: Path) -> None:
    """出处验的是**父会话**，轮次取装配时给的锚点。

    两处都必须这样，缺一条链路就成摆设：scope 不对 → 每条 seq 都"不在子会话里"；
    轮次用子会话自己的第 1 轮 → 每条证据都"不属于第 1 轮"。两种失败都是**拒绝**，
    所以表面上"很安全"，实际上一条经验也写不进来。
    """
    script = [
        tool_stream([("c1", "read_file", {"path": "missing.txt"})]),
        text_stream("读不到这个文件"),
    ]
    runtime, _ = await runtime_with(tmp_path, "allow", script, permission=PermissionMode.ALLOW)
    try:
        parent = await runtime.new_session(title="父")
        # 父会话里真的跑一轮，才有真实 seq 可引。
        writer = runtime.agent(parent, tools=runtime.tools.subset(("read_file",)))
        writer.send("读一个不存在的文件")
        await writer.run_turn()

        child = await runtime.new_session(title="子", parent_session=str(parent.session_id))
        calls = tuple(
            event.seq for event in parent.events if event.type is SessionEventType.TOOL_CALL
        )
        assert calls, "父会话里没有真实调用，这条用例就没验到东西"

        verify = build_origin_verifier(runtime.store, scope="parent", fixed_turn=1, span=3)
        # 调用方传的是 99：如果 `fixed_turn` 没生效，窗口会变成 [96..99]，全被拒。
        (origin,) = await verify(session_id=str(child.session_id), seqs=calls, turn=99)
        assert origin.session_id == str(parent.session_id)
        assert origin.turn == 1

        # 反过来：拿子会话自己的 seq 去核对父会话，必须失败（它根本不在父日志里）。
        child_own = tuple(event.seq for event in child.events)
        try:
            await verify(session_id=str(child.session_id), seqs=(max(child_own) + 100,), turn=99)
        except ValueError:
            pass
        else:  # pragma: no cover - 走不到这里说明校验被削掉了
            raise AssertionError("子会话的 seq 不该能在父会话的日志里成立")
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 端到端


async def test_allow_extracts_a_cross_turn_experience(tmp_path: Path) -> None:
    """第 1 轮读文件失败、第 2 轮同一个调用成功 → 子会话写出一条候选。

    这条用例把 E1-4 的两段合在一起验：信号在**第 2 轮**，而证据跨第 1、2 两轮。
    整条链路上只要有一处还按"正好这一轮"核对，这里就会写不进来。
    """
    script = [
        # 第 1 轮：文件还不存在，读失败。
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到这个文件"),
        # 第 2 轮：同一个调用，这次成功。
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await runtime_with(tmp_path, "allow", script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)

        agent.send("读一下 data.txt")
        await agent.run_turn()
        # 第 1 轮只有失败，不构成"失败后成功"，Watcher 不该动。
        assert fake.writes == []
        await agent._watcher.wait_idle()

        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()

        # 提炼在后台跑，等它收敛。
        assert agent._watcher is not None
        await agent._watcher.wait_idle()

        assert fake.writes, "提炼子会话没有调 experience_write"
        candidates = runtime.memory.experiences(status="candidate")
        assert len(candidates) == 1
        record = candidates[0]
        assert record.experience is not None
        # `origin` 是 `OriginVerifier` 的返回形态（元组）：一次写入只验一条出处。
        (origin,) = record.experience.origin
        # 出处指向**父会话**，不是子会话；轮次是锚点轮（第 2 轮，信号所在那一轮）。
        assert origin.session_id == str(log.session_id)
        assert origin.turn == 2
        assert origin.seqs

        # 子会话确实存在，且它的父指针是这次对话。
        sessions = await runtime.list_sessions()
        children = [meta for meta in sessions if meta.parent_session == str(log.session_id)]
        assert len(children) == 1
    finally:
        await runtime.close()


async def test_ask_mode_writes_nothing(tmp_path: Path) -> None:
    """`ask` 下信号照常检出，但**一条候选都不写**。

    这是"不绕过审批"的可观测形式：既然没法安全地问，就什么都不做，而不是替用户批了。
    """
    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await runtime_with(tmp_path, "ask", script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)

        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()

        assert agent._watcher is not None
        await agent._watcher.wait_idle()

        assert fake.writes == []
        assert runtime.memory.experiences(status="candidate") == []
        # 只跑了主会话的两轮，没有子会话。
        sessions = await runtime.list_sessions()
        assert [meta for meta in sessions if meta.parent_session] == []
    finally:
        await runtime.close()


async def test_a_crashed_extract_leaves_the_parent_alone(tmp_path: Path) -> None:
    """子会话崩一次：主会话照常，候选不写，**同一个信号也不再烧第二次调用**。

    指纹是在开跑**之前**记下的（`_remember` 在 `create_task` 之前）。这是刻意的：
    崩溃的原因通常是持久的（模型名配错、网关没开），而"失败就不记指纹"会让这个信号
    在每跑完一轮之后重试一次、每次一条模型调用，直到进程退出——"每轮开一个子会话"
    正是这条链路要避免的事。所以取的是"同一个信号最多尝试一次"。
    """
    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到这个文件"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await runtime_with(tmp_path, "allow", script, permission=PermissionMode.ALLOW)
    fake.crash_children = True
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)

        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()

        assert agent._watcher is not None
        await agent._watcher.wait_idle()

        # 崩的是子会话：主会话那两轮照常结束（上面两个 `run_turn` 都没抛）。
        assert fake.writes == [], "子会话本该在写之前就崩掉"
        assert runtime.memory.experiences(status="candidate") == []
        assert not agent._watcher.running
        # 指纹已记：同一个信号不会再被提炼一遍。
        assert agent._watcher.seen != ()
    finally:
        await runtime.close()
