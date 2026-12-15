"""E1-4 阶段三：Experience 的**完整闭环**，一条链从用户输入走到用户裁决。

与 `test_experience_extract.py` 的分工：那个文件证明"接线接对了"（hook 装到谁身上、
注册表裁剪成什么样）；这个文件证明"跑一遍真的出成果"——真实 Runtime、真实
`SessionEvent`、真实 `MemoryStore` 落盘、真实审批通道，只把模型换成脚本。

**不 Mock 的那几样**正是这条链路的承重墙：`ExperienceWatcher`、`_make_spawner`、
`experience_write` 的注册与出处校验、`OriginVerifier`、`confirm`/`reject` 的状态机。
把它们换成假货，测出来的就是假货的闭环。

七个场景各自对应一组用例，`scenario` 前缀是给交付报告用的，不要改名。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from universal_agent.agent.context.experience.evidence import QUOTE_MIN_CHARS
from universal_agent.agent.context.session.events import SessionEvent, SessionEventType
from universal_agent.agent.intelligence.contracts.types import (
    LlmRequest,
    StreamChunk,
    ToolResultMessage,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)

SELECTION = ModelSelection(provider="fake", model="m")

# 提示词里那份"可引用的 seq"清单。子会话照抄它——这正是要验的事：
# 交给模型的数字必须真的能过 `OriginVerifier`。
_CITABLE = re.compile(r"可引用的 seq（只能填这些，逗号分隔）：([0-9, ]+)")

# 提炼子会话写出来的那句正文。做成常量是为了让"系统提示词里没有它"这类断言
# 有一个唯一的字面量可比，而不是在两处各抄一遍。
EXPERIENCE_TEXT = "取文件之前先确认它存在；缺文件时先建再取，别直接读"


# ------------------------------------------------------------------ 装配


def _settings(
    tmp_path: Path, *, mode: str = "allow", permission: PermissionMode = PermissionMode.ALLOW
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        experience_extract=mode,
    )


async def _runtime(
    tmp_path: Path,
    script: list[list[StreamChunk]],
    *,
    mode: str = "allow",
    permission: PermissionMode = PermissionMode.ALLOW,
    child: ChildSpec | None = None,
    gate: asyncio.Event | None = None,
) -> tuple[Runtime, _Scripted]:
    fake = _Scripted(script, child=child, gate=gate)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        _settings(tmp_path, mode=mode, permission=permission), llm=registry
    )
    return runtime, fake


@dataclass(frozen=True)
class ChildSpec:
    """提炼子会话该写什么。默认写一条 solution。"""

    text: str = EXPERIENCE_TEXT
    ttype: str = "solution"
    # `None` = 照抄提示词里的清单；给一个字符串 = 故意引一个可疑的 seq。
    seqs: str | None = None
    # 写完之后再说一句话收尾（子会话的第二轮）。
    then: str = "已记录。"
    # 让子会话的第一次模型调用直接炸掉，演"提炼失败"。
    crash: bool = False
    # 子会话改调别的工具（用来验它手上没有确认/否决权）。
    probe: str | None = None
    # 故意给一段与材料无关的"引用"，用来验引用校验会拒。
    observed: str = ""


class _Scripted:
    """父会话按脚本回放；脚本用完之后，后续调用都当成提炼子会话。

    子会话要引用的 seq 从**提示词的**清单里读。写死一个 seq 的测试只能证明"服务端
    会拒绝错的"，证明不了"对的能过"。
    """

    name = "fake"

    def __init__(
        self,
        parent: list[list[StreamChunk]],
        *,
        child: ChildSpec | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self._parent = list(parent)
        self._child_spec = child or ChildSpec()
        self._gate = gate
        self._child_steps = 0
        self.requests: list[LlmRequest] = []
        self.writes: list[dict[str, object]] = []
        self.child_entered = asyncio.Event()

    @property
    def calls(self) -> int:
        return len(self.requests)

    def system_prompts(self) -> list[str]:
        """每次请求的 system 正文。用来验"经验没进提示词"。"""
        out: list[str] = []
        for request in self.requests:
            for message in request.messages:
                if getattr(message, "role", None) == "system":
                    out.append(getattr(message, "text", ""))
        return out

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        # 是不是子会话必须在 `pop` **之前**定下来：pop 完最后一条父脚本时列表刚好
        # 变空，事后再看会把父会话的最后一次请求误判成子会话，然后一起等 gate。
        is_child = not self._parent
        chunks = self._child(request) if is_child else self._parent.pop(0)

        async def generator() -> AsyncIterator[StreamChunk]:
            if is_child and self._gate is not None:
                # 把子会话按在门口：主会话此刻必须已经结束了。
                self.child_entered.set()
                await self._gate_or_cancel(cancel)
            for chunk in chunks:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                yield chunk

        return generator()

    async def _gate_or_cancel(self, cancel: CancelToken | None) -> None:
        """等 gate，但**也**听令牌。

        只听 gate 的话，"关停时正在提炼"这条用例要等满 `_close_extract` 的 8 秒
        超时才会被硬取消——测试变慢只是表象，真正的问题是它证明的是"超时兜住了"，
        而不是"取消路径通了"。
        """
        assert self._gate is not None
        waiter = asyncio.ensure_future(self._gate.wait())
        if cancel is None:
            await waiter
            return
        token = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({waiter, token}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            token.cancel()
            waiter.cancel()
        cancel.raise_if_cancelled()

    def _child(self, request: LlmRequest) -> list[StreamChunk]:
        from fakes.fake_llm import text_stream, tool_stream

        spec = self._child_spec
        self._child_steps += 1
        if spec.crash and self._child_steps == 1:
            raise RuntimeError("提炼子会话的模型调用炸了")
        if self._child_steps > 1:
            return text_stream(spec.then)
        if spec.probe is not None:
            # 手上没有这个工具：不是"被拒绝"，是"根本不存在"。两者都要验，
            # 因为前者靠策略，后者靠注册表裁剪，漏一处都能"自己批自己"。
            self.writes.append({"probe": spec.probe})
            return tool_stream([("p1", spec.probe, {"id": "m_deadbeef"})])
        seqs = spec.seqs if spec.seqs is not None else _citable_seqs(request)
        quote = spec.observed if spec.observed else _quote_from(request)
        self.writes.append({"type": spec.ttype, "seqs": seqs, "observed": quote})
        return tool_stream(
            [
                (
                    "w1",
                    "experience_write",
                    {
                        "text": spec.text,
                        "type": spec.ttype,
                        "conditions": "路径来自上一次调用",
                        # 逐字摘录：由 `_quote_from` 从材料里抄一行，模拟真实提炼行为。
                        "observed": quote,
                        "seqs": seqs,
                    },
                )
            ]
        )


def _request_text(request: LlmRequest) -> str:
    parts: list[str] = []
    for message in request.messages:
        for block in getattr(message, "content", ()) or ():
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _citable_seqs(request: LlmRequest) -> str:
    found = _CITABLE.search(_request_text(request))
    assert found is not None, "提炼提示词里没有可引用的 seq 清单——模型只能猜"
    return found.group(1)


_FENCED_LINE = re.compile(r"^[ \t]*\| ?(.+)$", re.MULTILINE)


def _quote_from(request: LlmRequest) -> str:
    """从证据材料里"抄"一行原文，模拟模型逐字摘录。

    必须真的从材料里取，不能写死一句话：`experience_write` 现在会核对摘录是否逐字
    出现在被引用的事件里，写死的字符串只会让"摘录校验"永远走拒绝分支——那样测的是
    拒绝路径，不是闭环。

    取第一段带 `| ` 前缀的行（也就是 digest 里某条工具输出或用户原话的第一行），
    去掉前缀后截 60 字。它是原文的前缀，所以必然能被核对命中。
    """
    for match in _FENCED_LINE.finditer(_request_text(request)):
        line = match.group(1).strip()
        if len(line) >= QUOTE_MIN_CHARS:
            return line[:60]
    return ""


class _Approver:
    """脚本化的用户。`answers` 按调用顺序回放，用完之后沿用最后一个。"""

    def __init__(self, *answers: tuple[bool, str | None]) -> None:
        self._answers = list(answers)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        approved, note = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return ApprovalOutcome(approved=approved, note=note)


# ------------------------------------------------------------------ 观察


def _events(log: object, kind: SessionEventType) -> list[SessionEvent]:
    return [event for event in log.events if event.type is kind]  # type: ignore[attr-defined]


def _seqs(log: object, kind: SessionEventType) -> tuple[int, ...]:
    return tuple(event.seq for event in _events(log, kind))


def _is_failure(event: SessionEvent) -> bool:
    """这次工具调用失败了没。

    读消息载荷上的 `is_error` 而不是事件 `data["code"]`：工具自己返回
    `ToolOutcome(is_error=True)` 时没有 code，只有被**策略**或**运行时**挡下来
    （`TOOL_DENIED` / `TOOL_NOT_FOUND`）才带 code。两个都要能验——`code` 说明
    "为什么"，`is_error` 说明"成没成"。
    """
    if event.type is not SessionEventType.TOOL_RESULT:
        return False
    try:
        message = event.message()
    except Exception:  # 载荷坏了：这里只关心"是不是失败"，不值得为它中断
        return False
    return isinstance(message, ToolResultMessage) and message.is_error


def _calls(log: object) -> list[tuple[int, str]]:
    return [
        (event.seq, str(event.data.get("name")))
        for event in _events(log, SessionEventType.TOOL_CALL)
    ]


async def _wait_child(agent: object) -> None:
    watcher = agent._watcher  # type: ignore[attr-defined]
    assert watcher is not None
    await watcher.wait_idle()


def _candidates(runtime: Runtime) -> list[object]:
    return runtime.memory.experiences(status="candidate")


async def _child_log(runtime: Runtime, parent: object) -> object:
    """这次对话派生出来的那个子会话的日志。**必须恰好一个**。"""
    sessions = await runtime.list_sessions()
    kids = [m for m in sessions if m.parent_session == str(parent.session_id)]  # type: ignore[attr-defined]
    assert len(kids) == 1, f"子会话数量不对：{len(kids)}"
    return await runtime.open_session(str(kids[0].session_id))


async def _call_tool(
    runtime: Runtime,
    name: str,
    *,
    session_id: str = "s_probe",
    turn: int = 0,
    **kwargs: object,
) -> object:
    """按工具的真实入口调一次：参数过 pydantic 校验、handler 现取 scope。

    刻意不走 `store` 的裸 API——`store.search()` 默认**包含**经历，是 `memory_search`
    这个工具自己传了 `exclude=("experience",)`。用 store 测"隔离"会测出相反的结论。
    """
    tool = runtime.tools.require(name)
    ctx = ToolContext(session_id=session_id, turn=turn, step=0)
    return await tool.handler(ctx, tool.args_model(**kwargs))


# ------------------------------------------------------------------ 场景一


async def test_scenario_1_failure_then_success_lands_a_candidate(tmp_path: Path) -> None:
    """一次真实任务：第 1 轮读不到文件，第 2 轮同一个调用读到了。

    这条用例要同时证明六件事，任何一件不成立都说明闭环有一段是假通的：

    1. 主会话**不等**后台提炼（gate 一直按着，`run_turn` 照样返回）；
    2. 第 1 轮不构成信号，不提炼；
    3. 第 2 轮命中 `failure_then_success`；
    4. 子会话拿到的 seq 清单真的能过 `OriginVerifier`；
    5. 候选落进 `MemoryStore`，状态是 `candidate` 而不是 `confirmed`；
    6. 出处指向父会话的第 2 轮。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        # 第 1 轮：文件还不存在。
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到这个文件"),
        # 第 2 轮：同一个调用，这一次成功。
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    gate = asyncio.Event()
    runtime, fake = await _runtime(tmp_path, script, gate=gate)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)

        agent.send("读一下 data.txt")
        await agent.run_turn()
        assert fake.writes == [], "第 1 轮只有失败，不该提炼"

        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()

        # —— 不阻塞 ——
        # 子会话此刻被 gate 按在模型调用之前；`run_turn` 已经返回了。
        await asyncio.wait_for(fake.child_entered.wait(), timeout=5.0)
        assert not gate.is_set()
        assert _candidates(runtime) == [], "主会话没等它，候选此刻还不该在"

        # —— 放行，等它收敛 ——
        gate.set()
        await _wait_child(agent)

        assert fake.writes, "子会话没有调 experience_write"
        assert fake.writes[0]["type"] == "solution"

        candidates = _candidates(runtime)
        assert len(candidates) == 1
        record = candidates[0]
        assert record.experience is not None
        meta = record.experience

        # —— 内容 ——
        assert record.text.strip()
        assert meta.type in {"solution", "procedure", "pitfall"}
        assert meta.type == "solution"
        assert meta.status == "candidate", "候选不许自动变成已确认"

        # —— 出处 ——
        (origin,) = meta.origin
        assert origin.session_id == str(log.session_id), "出处必须是真实父会话"
        assert origin.turn == 2, "轮次必须是信号锚点那一轮"
        assert origin.seqs
        real = {event.seq for event in log.events}
        assert set(origin.seqs) <= real, "出处里有不在父会话日志里的 seq"

        # 跨轮：这组证据横跨第 1、2 两轮，不是"正好这一轮"。
        turns = {event.seq: event.data.get("turn") for event in log.events}
        cited = {turns.get(seq) for seq in origin.seqs if turns.get(seq) is not None}
        assert cited == {1, 2}, f"证据该跨两轮，实际只覆盖 {cited}"

        # 子会话确实存在，父指针指向这次对话。
        sessions = await runtime.list_sessions()
        children = [m for m in sessions if m.parent_session == str(log.session_id)]
        assert len(children) == 1
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景七


async def test_scenario_7_the_three_modes_differ_only_in_whether_they_write(
    tmp_path: Path,
) -> None:
    """同一条 `failure_then_success` 日志，三种模式的**可观测结果**。

    `off` 一条候选都不该有，`ask` 也是，`allow` 一条。混在一起测是因为它们的差别
    只在这一处——分开写容易写成"三个都没候选"这种看起来通过、其实啥也没验的用例。
    """
    from fakes.fake_llm import text_stream, tool_stream

    def script() -> list[list[StreamChunk]]:
        return [
            tool_stream([("c1", "read_file", {"path": "data.txt"})]),
            text_stream("读不到"),
            tool_stream([("c2", "read_file", {"path": "data.txt"})]),
            text_stream("读到了"),
        ]

    observed: dict[str, int] = {}
    for mode in ("off", "ask", "allow"):
        root = tmp_path / mode
        root.mkdir()
        runtime, fake = await _runtime(root, script(), mode=mode)
        try:
            log = await runtime.new_session(title=mode)
            agent = runtime.agent(log)
            agent.send("读一下 data.txt")
            await agent.run_turn()
            # 第 1 轮必须真的失败过，否则没有"失败后成功"这回事。
            (root / "data.txt").write_text("hello", encoding="utf-8")
            agent.send("再读一次")
            await agent.run_turn()
            if agent._watcher is not None:
                await agent._watcher.wait_idle()
            observed[mode] = len(_candidates(runtime))
            if mode == "off":
                assert agent._watcher is None, "off 连 Watcher 都不该建"
                assert fake.writes == []
            if mode == "ask":
                assert fake.writes == [], "ask 不许自动提炼"
            if mode == "allow":
                assert fake.writes, "allow 命中信号后应当提炼"
        finally:
            await runtime.close()

    assert observed == {"off": 0, "ask": 0, "allow": 1}


async def test_scenario_7_allow_still_needs_the_user_to_confirm(tmp_path: Path) -> None:
    """`allow` 只负责"写候选"，不负责"生效"。"""
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, _ = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)

        assert len(_candidates(runtime)) == 1
        assert runtime.memory.experiences(status="confirmed") == []
        # 候选不该出现在普通检索里：`memory_search` 才是"已知记忆"的入口。
        found = await _call_tool(runtime, "memory_search", query="取文件之前")
        assert "no matching memory" in found.content  # type: ignore[attr-defined]
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景二


async def test_scenario_2_a_completed_plan_produces_a_procedure(tmp_path: Path) -> None:
    """一轮里计划全部收尾、调用次数与工具种类都够 → `procedure_completed`。

    这条用例盯的是**"流程"这个形状**：光有多个成功调用不算，还必须有计划、
    计划全部完成、且每一步的最后一次尝试都是成功的。缺一条就退回"这不构成流程"。
    """
    from fakes.fake_llm import text_stream, tool_stream

    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    for name in ("d1", "d2"):
        (tmp_path / name).mkdir()

    plan = [
        {"content": "读取两份配置", "status": "completed"},
        {"content": "列出两个目录", "status": "completed"},
        {"content": "汇总结果", "status": "completed"},
    ]
    script = [
        tool_stream(
            [
                ("c1", "todo_write", {"todos": plan}),
                ("c2", "read_file", {"path": "a.txt"}),
                ("c3", "read_file", {"path": "b.txt"}),
            ]
        ),
        tool_stream(
            [
                ("c4", "list_dir", {"path": "d1"}),
                ("c5", "list_dir", {"path": "d2"}),
            ]
        ),
        text_stream("三步都做完了"),
    ]
    runtime, fake = await _runtime(tmp_path, script, child=ChildSpec(ttype="procedure"))
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("把两份配置和两个目录都看一遍")
        await agent.run_turn()
        await _wait_child(agent)

        assert fake.writes, "计划全完成的流程没有触发提炼"
        # 子会话拿到的材料里必须有计划与信号名，否则它无从判断这是"流程"。
        prompt = _request_text(fake.requests[-1])
        assert "procedure_completed" in prompt
        assert "计划" in prompt

        candidates = _candidates(runtime)
        assert len(candidates) == 1
        record = candidates[0]
        assert record.experience is not None
        assert record.experience.type == "procedure"
        (origin,) = record.experience.origin
        assert origin.session_id == str(log.session_id)
        assert origin.turn == 1
        # 流程信号是单轮证据：窗口为 0，所有 seq 都必须在第 1 轮。
        calls = _calls(log)
        assert {"todo_write", "read_file", "list_dir"} <= {name for _, name in calls}
        assert set(origin.seqs) <= {event.seq for event in log.events}
    finally:
        await runtime.close()


async def test_scenario_2_a_plain_successful_turn_writes_nothing(tmp_path: Path) -> None:
    """任务成功**本身**不是经验。没有信号就不该起子会话。

    这条防的是"每轮都写一条"：那不会写坏数据，但会让用户在几周后关掉整个功能。
    """
    from fakes.fake_llm import text_stream, tool_stream

    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    script = [
        tool_stream([("c1", "read_file", {"path": "a.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 a.txt")
        await agent.run_turn()
        await _wait_child(agent)

        assert fake.writes == []
        assert _candidates(runtime) == []
        sessions = await runtime.list_sessions()
        assert [m for m in sessions if m.parent_session] == []
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景三


async def test_scenario_3_a_repeat_failure_alone_does_not_trigger_anything(
    tmp_path: Path,
) -> None:
    """同一个调用连着失败两次，后台**不会**提炼。

    这不是"漏了"，是当前实现的事实，而且是有原因的：`repeat_failure` 的定义是
    "同一个坑在**别的会话**里也踩过"，判据 `foreign_failures` 只能由跨会话扫描产生，
    而 `ExperienceWatcher._detect` 并没有给它——那条扫描还没有生产者（见交付报告
    的 F2）。所以这里钉住的是**当前的安全行为**：宁可不动，也不把"同一轮里错两次"
    当成"反复踩坑"记成经验。

    将来给 Watcher 接上跨会话扫描时，这条用例必须**跟着改**——它是那个缺口的哨兵。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "missing.txt"})]),
        tool_stream([("c2", "read_file", {"path": "missing.txt"})]),
        text_stream("两次都读不到"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 missing.txt")
        await agent.run_turn()
        await _wait_child(agent)

        # 两次调用都在场，失败也确实发生了。
        calls = _calls(log)
        assert [name for _, name in calls] == ["read_file", "read_file"]
        results = _events(log, SessionEventType.TOOL_RESULT)
        assert len(results) == 2
        assert all(event.tool_result_code() for event in results)

        # 但没有任何跨会话证据 → 不提炼。
        assert fake.writes == []
        assert _candidates(runtime) == []
    finally:
        await runtime.close()


async def test_scenario_3_a_rejected_call_with_reason_produces_a_pitfall(
    tmp_path: Path,
) -> None:
    """用户拒绝一个操作并说明理由 → 这是**可达的** pitfall 来源。

    它是四种信号里唯一"证据就是用户原话"的一种：没有推断，所以不需要凑阈值。
    走到这里必须经过**真实审批通道**（策略 → 审批 → 决定落盘），不是伪造一条
    `approval/decided`。
    """
    from fakes.fake_llm import text_stream, tool_stream

    note = "这个目录是只读的，不要往这里写文件"
    script = [
        tool_stream([("c1", "write_file", {"path": "out.txt", "content": "x"})]),
        text_stream("好的，我不往这里写了"),
    ]
    runtime, fake = await _runtime(
        tmp_path, script, permission=PermissionMode.ASK, child=ChildSpec(ttype="pitfall")
    )
    try:
        log = await runtime.new_session(title="父")
        approver = _Approver((False, note))
        agent = runtime.agent(log, approver=approver)
        agent.send("把结果写到 out.txt")
        await agent.run_turn()
        await _wait_child(agent)

        # 审批真的走了一遍。
        assert len(approver.requests) == 1
        assert approver.requests[0].tool == "write_file"
        assert _seqs(log, SessionEventType.APPROVAL_ASKED)
        decided = _events(log, SessionEventType.APPROVAL_DECIDED)
        assert len(decided) == 1
        assert decided[0].data.get("approved") is False

        assert fake.writes, "用户写了理由的拒绝没有触发提炼"
        prompt = _request_text(fake.requests[-1])
        assert "rejected_with_reason" in prompt
        assert note in prompt, "子会话看不到用户原话，就只能编"

        candidates = _candidates(runtime)
        assert len(candidates) == 1
        assert candidates[0].experience is not None
        assert candidates[0].experience.type == "pitfall"
        (origin,) = candidates[0].experience.origin
        assert set(origin.seqs) <= {event.seq for event in log.events}
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景四


async def _produce_candidate(root: Path, name: str, *, text: str) -> str:
    """在**一份独立启动的 Runtime** 里跑出候选，返回它的 id。

    每份候选各用一个 Runtime，是为了绕开真实时钟上的 60 秒冷却——那个冷却测的是
    后台节流，不该在这里被当成"得等一分钟"。顺带证明候选是**落盘的**：后一个
    Runtime 是重新 `_load()` 出来的，看不到内存里的残影。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": name})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": name})]),
        text_stream("读到了"),
    ]
    runtime, _ = await _runtime(root, script, child=ChildSpec(text=text))
    try:
        log = await runtime.new_session(title=name)
        agent = runtime.agent(log)
        # 后一个 Runtime 会重新 `_load()` 出前一份候选，所以只认"这次新出现的"。
        before = {record.id for record in _candidates(runtime)}
        agent.send(f"读一下 {name}")
        await agent.run_turn()
        (root / name).write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)
        fresh = [record for record in _candidates(runtime) if record.id not in before]
        assert len(fresh) == 1, f"在 {name} 上没跑出候选"
        return fresh[0].id  # type: ignore[attr-defined]
    finally:
        await runtime.close()


async def test_scenario_4_the_user_review_chain_confirms_one_and_rejects_another(
    tmp_path: Path,
) -> None:
    """审核闭环：列表 → 确认 → 否决，全程走真实审批通道。

    不用"直接改 JSONL"或"直接调 store"来伪造审核结果——那样测出来的只是内存里的
    一个字符串变了，证明不了"有人点过头"。这里每一次确认/否决都经过
    `ToolExecutor` → `Policy` → `Approver`，日志里留下 `approval/asked` 与
    `approval/decided`。
    """
    from fakes.fake_llm import text_stream, tool_stream

    keep = await _produce_candidate(tmp_path, "keep.txt", text="先建文件再读，别直接读")
    drop = await _produce_candidate(tmp_path, "drop.txt", text="列目录前先确认它存在")

    script = [
        tool_stream([("r1", "experience_confirm", {"id": keep})]),
        text_stream("已确认第一条"),
        tool_stream([("r2", "experience_reject", {"id": drop})]),
        text_stream("已否决第二条"),
    ]
    runtime, _ = await _runtime(tmp_path, script, permission=PermissionMode.ASK)
    try:
        # 1) `experience_list` 找得到新候选，状态是 candidate。
        listed = await _call_tool(runtime, "experience_list", status="candidate")
        assert listed.value["count"] == 2  # type: ignore[index]
        assert listed.value["statuses"] == ["candidate", "candidate"]  # type: ignore[index]
        assert f"[{keep}]" in listed.content  # type: ignore[attr-defined]

        log = await runtime.new_session(title="审核")
        approver = _Approver((True, "确认"), (True, "否决"))
        agent = runtime.agent(log, approver=approver)
        agent.send("第一条留着，第二条不要")
        await agent.run_turn()
        agent.send("第二条确实不要")
        await agent.run_turn()

        # 2) 两次审批都真的问过、也真的答了。
        assert [request.tool for request in approver.requests] == [
            "experience_confirm",
            "experience_reject",
        ]
        assert len(_events(log, SessionEventType.APPROVAL_ASKED)) == 2
        decided = _events(log, SessionEventType.APPROVAL_DECIDED)
        assert [event.data.get("approved") for event in decided] == [True, True]

        # 3) 状态按规定变化。
        assert [record.id for record in runtime.memory.experiences(status="confirmed")] == [keep]
        assert [record.id for record in runtime.memory.experiences(status="rejected")] == [drop]
        assert runtime.memory.experiences(status="candidate") == []

        # 4) 已确认的那条进了专属检索，已否决的没有。
        confirmed = await _call_tool(runtime, "experience_list", status="confirmed")
        assert keep in confirmed.value["ids"]  # type: ignore[index]

        # 5) 非法状态转换按 Store 的规则走：确认过的不能再确认，否决过的也不能确认。
        with pytest.raises(ValueError):
            runtime.memory.confirm_experience(keep)
        with pytest.raises(ValueError):
            runtime.memory.confirm_experience(drop)
        # 否决不会把记录删掉——留着状态才能避免同一个候选被反复提出。
        assert runtime.memory.experiences(status="rejected")[0].text
    finally:
        await runtime.close()


async def test_scenario_4_the_extract_child_cannot_confirm_or_reject(
    tmp_path: Path,
) -> None:
    """提炼子会话手上**没有**确认/否决工具，所以"自己写一条、自己批一条"表达不出来。

    注意失败形态：不是"被策略拒绝"，而是 `TOOL_NOT_FOUND`——工具根本没有进它的
    注册表。前者靠规则，规则会被放宽；后者靠装配，放宽要先改 `capabilities`。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await _runtime(tmp_path, script, child=ChildSpec(probe="experience_confirm"))
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)

        assert fake.writes and fake.writes[0]["probe"] == "experience_confirm"
        child_log = await _child_log(runtime, log)
        codes = [
            event.tool_result_code() for event in _events(child_log, SessionEventType.TOOL_RESULT)
        ]
        assert ErrorCode.TOOL_NOT_FOUND in codes, f"子会话居然调到了确认工具：{codes}"

        # 没有任何东西被写进候选，也没有任何状态被改。
        assert _candidates(runtime) == []
        assert runtime.memory.experiences(status="confirmed") == []
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景五


async def test_scenario_5_experience_never_reaches_the_system_prompt(
    tmp_path: Path,
) -> None:
    """候选与已确认的经验都**不注入** System Prompt，也不进 `memory_search`。

    这条用例的对照组是规则与偏好：它们必须出现。少了那一半，"经验没出现"可能只是
    因为整个记忆注入都没生效——那样的绿灯毫无意义。
    """
    from fakes.fake_llm import text_stream

    experience = "确认文件存在之后再读取，缺了就先建"
    candidate = await _produce_candidate(tmp_path, "keep.txt", text=experience)

    script = [text_stream("收到"), text_stream("收到了")]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        # 用真实工具写一条规则、一条偏好、一条事实。
        await _call_tool(runtime, "memory_write", text="别动 D 盘备份", kind="rule")
        await _call_tool(runtime, "memory_write", text="回答简洁些", kind="preference")
        await _call_tool(runtime, "memory_write", text="D 盘的备份目录叫 bak", kind="fact")

        log = await runtime.new_session(title="隔离")
        agent = runtime.agent(log)

        # ① 候选阶段：还没人确认过，当然不能进提示词。
        agent.send("帮我看看 D 盘的情况")
        await agent.run_turn()
        while_candidate = fake.system_prompts()[-1]
        assert experience not in while_candidate

        # ② 已确认阶段。审核链本身在场景四验过，这里只要"存在一条 confirmed"。
        runtime.memory.confirm_experience(candidate)
        assert runtime.memory.experiences(status="confirmed")
        agent.send("再帮我看看 D 盘")
        await agent.run_turn()

        system = fake.system_prompts()[-1]
        assert system, "没有抓到 system 提示词，这条用例就没验到东西"
        # 对照组：三类普通记忆照旧注入——少了这一半，"经验没出现"可能只是因为
        # 整个记忆注入都没生效。
        assert "别动 D 盘备份" in system
        assert "回答简洁些" in system
        assert "D 盘的备份目录叫 bak" in system
        # 被验对象：经验一个字都不该出现，确认了也一样。
        assert experience not in system
        assert experience not in while_candidate

        # 普通检索只认记忆：经验不进 `memory_search`，但 `experience_list` 找得到。
        found = await _call_tool(runtime, "memory_search", query="确认文件存在之后再读取")
        assert "no matching memory" in found.content  # type: ignore[attr-defined]
        listed = await _call_tool(runtime, "experience_list", status="confirmed")
        assert listed.value["count"] == 1  # type: ignore[index]
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 场景六


async def test_scenario_6_a_fabricated_seq_lands_nothing(tmp_path: Path) -> None:
    """子会话（或它背后的模型）编一个不存在的 seq → 整条写入被拒。

    这是"模型不能伪造 Origin"的可观测形式：seqs 是模型唯一能填的证据字段，
    而它填什么都不作数，服务端要回父会话逐条核对。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await _runtime(tmp_path, script, child=ChildSpec(seqs="999999"))
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)

        # 它确实尝试写了，被拒绝了。
        assert fake.writes and fake.writes[0]["seqs"] == "999999"
        assert _candidates(runtime) == []
        child_log = await _child_log(runtime, log)
        results = _events(child_log, SessionEventType.TOOL_RESULT)
        assert results and all(_is_failure(event) for event in results), "写入没有被拒"
        assert _candidates(runtime) == []
    finally:
        await runtime.close()


async def test_scenario_6_closing_the_runtime_cancels_the_running_extraction(
    tmp_path: Path,
) -> None:
    """关停时正在提炼：取消、收尾、不留残余，更不留半条候选。

    判据不是"没报错"——`close()` 本来就不抛。要看三处：候选没落盘、任务集合空了、
    Watcher 也不在飞。少最后一条，进程退出时 asyncio 会打一堆
    "Task was destroyed but it is pending"，而那正是"没清干净"的样子。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    gate = asyncio.Event()
    runtime, fake = await _runtime(tmp_path, script, gate=gate)
    log = await runtime.new_session(title="父")
    agent = runtime.agent(log)
    agent.send("读一下 data.txt")
    await agent.run_turn()
    (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
    agent.send("再读一次")
    await agent.run_turn()

    await asyncio.wait_for(fake.child_entered.wait(), timeout=5.0)
    assert agent._watcher is not None and agent._watcher.running

    await runtime.close()

    assert _candidates(runtime) == [], "被取消的提炼不该留下半条候选"
    assert runtime._extract_tasks == set(), f"还有提炼任务没释放：{runtime._extract_tasks}"
    assert not agent._watcher.running
    # gate 从没被 set 过：能走到这里说明是**取消**放行的，不是超时兜住的。
    assert not gate.is_set()


async def test_scenario_6_a_store_failure_does_not_corrupt_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """落盘失败只是"这次没写成"，不是"记忆坏了"。

    `experience_write` 把 `OSError` 收敛成一个失败结果，不透传异常文本（里面有本机
    路径）。恢复之后记忆照常可用——这条比"报错音量"重要：写坏一次就不敢再写的记忆
    文件，等于每次启动都要人工修。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "data.txt"})]),
        text_stream("读不到"),
        tool_stream([("c2", "read_file", {"path": "data.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await _runtime(tmp_path, script)
    try:
        log = await runtime.new_session(title="父")
        agent = runtime.agent(log)
        agent.send("读一下 data.txt")
        await agent.run_turn()
        (tmp_path / "data.txt").write_text("hello", encoding="utf-8")

        def boom(*args: object, **kwargs: object) -> object:
            raise OSError("disk full")

        monkeypatch.setattr(runtime.memory, "remember", boom)
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)

        assert fake.writes, "子会话应该尝试写过"
        assert _candidates(runtime) == []
        child_log = await _child_log(runtime, log)
        results = _events(child_log, SessionEventType.TOOL_RESULT)
        assert results and all(_is_failure(event) for event in results)

        # 恢复之后一切照旧：没有"写坏一次就再也不写"。
        monkeypatch.undo()
        outcome = await _call_tool(runtime, "memory_write", text="恢复正常", kind="fact")
        assert "remembered" in outcome.content  # type: ignore[attr-defined]
    finally:
        await runtime.close()


# ------------------------------------------------------------------ 演示入口


async def test_demo_prints_a_traceable_timeline(tmp_path: Path) -> None:
    """把一条真实链路打印成**可追溯**的时间线。它同时是测试与演示入口。

        pytest -q -s tests/integration/test_experience_loop.py -k demo

    打印里每一个数字都是真实事件的 `seq`：信号、Digest、子会话的每一次工具调用、
    候选的 `origin`、审核前后的状态。不做"看起来很像"的摘要——演示一旦能编，
    它就只是在复述实现者的想象。
    """
    from fakes.fake_llm import text_stream, tool_stream

    script = [
        tool_stream([("c1", "read_file", {"path": "report.txt"})]),
        text_stream("读不到这个文件"),
        tool_stream([("c2", "read_file", {"path": "report.txt"})]),
        text_stream("读到了"),
    ]
    runtime, fake = await _runtime(
        tmp_path, script, permission=PermissionMode.ASK, child=ChildSpec(text=EXPERIENCE_TEXT)
    )
    try:
        log = await runtime.new_session(title="演示")
        approver = _Approver((True, "确认保存"))
        agent = runtime.agent(log, approver=approver)

        print(f"\n=== 1. 会话 {log.session_id} ===")
        agent.send("读一下 report.txt")
        await agent.run_turn()
        (tmp_path / "report.txt").write_text("季报", encoding="utf-8")
        agent.send("再读一次")
        await agent.run_turn()
        await _wait_child(agent)

        print("--- 主会话事件（真实 seq）---")
        for event in log.events:
            print(f"  seq={event.seq:<3} {event.type}")

        print("\n=== 2. 信号 + 3. Digest（子会话拿到的原文）===")
        prompt = _request_text(fake.requests[-1])
        for line in prompt.splitlines():
            if line.startswith(("信号：", "概述：", "可引用的 seq")):
                print(f"  {line}")

        print("\n=== 4. 提炼子会话 ===")
        child = await _child_log(runtime, log)
        print(f"  会话 {child.session_id}（parent={log.session_id}）")
        for event in child.events:
            mark = ""
            if event.type is SessionEventType.TOOL_RESULT:
                mark = " ✗" if _is_failure(event) else " ✓"
            print(f"  seq={event.seq:<3} {event.type}{mark}")

        print("\n=== 5. 写入的候选 ===")
        candidates = _candidates(runtime)
        assert len(candidates) == 1
        record = candidates[0]
        meta = record.experience
        assert meta is not None
        (origin,) = meta.origin
        print(f"  id={record.id} type={meta.type} status={meta.status}")
        print(f"  text={record.text}")
        print(f"  origin: session={origin.session_id} turn={origin.turn} seqs={origin.seqs}")
        assert set(origin.seqs) <= {event.seq for event in log.events}

        print("\n=== 6. 用户审核 ===")
        confirm = [
            tool_stream([("r1", "experience_confirm", {"id": record.id})]),
            text_stream("已确认"),
        ]
        fake._parent = confirm  # 这一次对话的脚本已经跑完了
        agent.send("这条经验留着")
        await agent.run_turn()

        assert [request.tool for request in approver.requests] == ["experience_confirm"]
        after = runtime.memory.experiences(status="confirmed")
        print(f"  审核前：candidate（{len(candidates)} 条）")
        print(f"  审核后：confirmed（{len(after)} 条）ids={[item.id for item in after]}")
        print(f"  approval/asked seqs={_seqs(log, SessionEventType.APPROVAL_ASKED)}")
        print(f"  approval/decided seqs={_seqs(log, SessionEventType.APPROVAL_DECIDED)}")

        assert [item.id for item in after] == [record.id]
        assert _candidates(runtime) == []
    finally:
        await runtime.close()
