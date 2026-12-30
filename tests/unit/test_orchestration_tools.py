"""编排域内置工具（`orchestration_*`）与内置技能的单测。

覆盖：
- 工具契约：名字集合、全部 `danger=READ`（builtin:amo 以 READONLY 运行）、
  `orchestration_status` 并发安全、`orchestration_ask` 超时覆盖参数上限；
- 阻断：无服务 / worker 工具无派发绑定 / 协调者工具非群聊或子代理；
- worker 侧：report（结算一次、写任务回到 ready）、ask（答复返回 / 超时保持待答）、
  check（peek / 读取标已读 / ack）、send（地址解析与状态校验）；
- 协调者侧：task_create（参与者解析）、status、message_send（reply_to 自动答复 /
  worker_done 不能发群组）、answer；
- 内置技能文档可被 `parse_skill_markdown` 解析且 `path=None`；`retry_delay_from_env` 口径。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.orchestration import (
    DEFAULT_RETRY_DELAY,
    ORCHESTRATION_SKILL_MD,
    ORCHESTRATION_SKILL_NAME,
    OrchestrationStore,
    WorkerReport,
    retry_delay_from_env,
)
from universal_agent.orchestration import tools as orch_tools
from universal_agent.orchestration.tools import build_orchestration_tools
from universal_agent.security.permission import DangerLevel
from universal_agent.skill.skill import parse_skill_markdown
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

SESSION = "s_orch_tools"
PARTICIPANT = "builtin:amo"
OTHER = "cli:codex"

_WORKER_TOOLS = (
    "orchestration_report",
    "orchestration_ask",
    "orchestration_check",
    "orchestration_send",
)
_COORDINATOR_TOOLS = (
    "orchestration_task_create",
    "orchestration_status",
    "orchestration_message_send",
    "orchestration_answer",
)


class _FakeSessions:
    def __init__(self, meta: Any) -> None:
        self.metas: dict[str, Any] = meta if isinstance(meta, dict) else {"*": meta}

    async def read_meta(self, session_id: Any) -> Any:
        meta = self.metas.get(str(session_id)) or self.metas.get("*")
        if meta is None:
            raise KeyError(f"unknown session: {session_id}")
        return meta


def _group_meta() -> Any:
    return SimpleNamespace(
        session_id=SESSION,
        kind="group",
        participants=[
            SimpleNamespace(agent_id=PARTICIPANT, name="阿墨"),
            SimpleNamespace(agent_id=OTHER, name="Codex"),
        ],
    )


def _definitions() -> dict[str, ToolDefinition]:
    return {item.name: item for item in build_orchestration_tools()}


def _ctx(
    store: OrchestrationStore | None,
    *,
    binding: dict[str, object] | None = None,
    meta: Any = None,
    is_subagent: bool = False,
    session_id: str = SESSION,
    cancel: Any = None,
) -> ToolContext:
    services: dict[str, object] = {}
    if store is not None:
        services["orchestration"] = store
    if binding is not None:
        services["orchestration_dispatch"] = binding
    if meta is not None:
        services["session_store"] = _FakeSessions(meta)
    if is_subagent:
        services["is_subagent"] = True
    return ToolContext(session_id=session_id, turn=1, step=1, services=services, cancel=cancel)


def _binding(dispatch_id: str) -> dict[str, object]:
    return {
        "dispatch_id": dispatch_id,
        "participant": PARTICIPANT,
        "session_id": SESSION,
        "task_id": None,
        "run_id": None,
    }


async def _call(name: str, payload: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    definition = _definitions()[name]
    args = definition.args_model.model_validate(payload)
    return await definition.handler(ctx, args)


def _dispatch_fixture(
    store: OrchestrationStore,
    *,
    mode: str = "readonly",
    task_id: str = "task-1",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    run = store.ensure_run(SESSION, objective="把事做完")
    task = store.create_task(run["id"], "把事做完", task_id=task_id)
    dispatch = store.start_dispatch(
        run["id"], task["id"], session_id=SESSION, participant=PARTICIPANT, mode=mode
    )
    return run, task, dispatch


def test_build_orchestration_tools_contract(tmp_path: Path) -> None:
    definitions = _definitions()
    assert set(definitions) == set(_WORKER_TOOLS) | set(_COORDINATOR_TOOLS)
    for definition in definitions.values():
        assert definition.danger is DangerLevel.READ
        assert definition.category == "orchestration"
        assert definition.source == "builtin"
        assert definition.target_args == ()
    assert definitions["orchestration_status"].concurrency_safe is True
    for name in set(definitions) - {"orchestration_status"}:
        assert definitions[name].concurrency_safe is False
    # ask 内部可等满参数上限 1800s，工具总超时必须覆盖它。
    assert definitions["orchestration_ask"].timeout_s is not None
    assert definitions["orchestration_ask"].timeout_s >= 1800.0

    skill = parse_skill_markdown(ORCHESTRATION_SKILL_MD)
    assert skill.name == ORCHESTRATION_SKILL_NAME == "orchestration"
    assert skill.path is None
    assert "orchestration_task_create" in skill.instructions
    assert "orchestration_report" in skill.instructions

    store = OrchestrationStore(tmp_path)
    try:
        # 只构造不落盘也合法（store 属性存在即可）；这里顺带验证 close 幂等。
        store.close()
        store.close()
    except Exception as exc:  # pragma: no cover - 显式失败信息
        raise AssertionError(f"OrchestrationStore 构造/关闭异常：{exc}") from exc


def test_retry_delay_from_env() -> None:
    assert retry_delay_from_env({}) == DEFAULT_RETRY_DELAY
    assert retry_delay_from_env({"UA_ORCH_RETRY_DELAY": "2.5"}) == pytest.approx(2.5)
    assert retry_delay_from_env({"UA_ORCH_RETRY_DELAY": "oops"}) == DEFAULT_RETRY_DELAY
    assert retry_delay_from_env({"UA_ORCH_RETRY_DELAY": "-1"}) == 0.0


def test_tools_blocked_without_store_binding_or_group(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            # 服务缺失：八件工具全部 TOOL_BLOCKED，不抛异常。
            empty = _ctx(None)
            for name, payload in (
                ("orchestration_report", {"outcome": "succeeded"}),
                ("orchestration_ask", {"question": "怎么做？"}),
                ("orchestration_check", {}),
                ("orchestration_send", {"subject": "进展"}),
                ("orchestration_task_create", {"spec": "做事"}),
                ("orchestration_status", {}),
                ("orchestration_message_send", {"subject": "提醒"}),
                ("orchestration_answer", {"question_id": "q_x", "answer": "好"}),
            ):
                outcome = await _call(name, payload, empty)
                assert outcome.is_error and outcome.code == str(ErrorCode.TOOL_BLOCKED), name

            # worker 工具：有服务但不在派发中 → TOOL_BLOCKED。
            plain = _ctx(store, meta=_group_meta())
            for name, payload in (
                ("orchestration_report", {"outcome": "succeeded"}),
                ("orchestration_ask", {"question": "怎么做？"}),
                ("orchestration_check", {}),
                ("orchestration_send", {"subject": "进展"}),
            ):
                outcome = await _call(name, payload, plain)
                assert outcome.is_error and outcome.code == str(ErrorCode.TOOL_BLOCKED), name

            # 协调者工具：非群聊会话 / 无会话存储 / 子代理 → TOOL_BLOCKED。
            chat_ctx = _ctx(store, meta=SimpleNamespace(kind="chat", participants=[]))
            sub_ctx = _ctx(store, meta=_group_meta(), is_subagent=True)
            for ctx in (chat_ctx, sub_ctx, _ctx(store)):
                outcome = await _call("orchestration_task_create", {"spec": "做事"}, ctx)
                assert outcome.is_error and outcome.code == str(ErrorCode.TOOL_BLOCKED)
            assert "群聊" in _blocked_text(await _call("orchestration_status", {}, chat_ctx))
        finally:
            store.close()

    asyncio.run(run())


def _blocked_text(outcome: ToolOutcome) -> str:
    return outcome.content


def test_worker_report_settles_once(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            run_row, task, dispatch = _dispatch_fixture(store)
            ctx = _ctx(store, binding=_binding(dispatch["id"]))
            first = await _call(
                "orchestration_report",
                {"outcome": "succeeded", "summary": "已完成", "files": [" a.py ", ""]},
                ctx,
            )
            assert not first.is_error, first.content
            assert isinstance(first.value, dict)
            assert first.value["task_status"] == "completed"
            settled_task = store.get_task(task["id"])
            assert settled_task is not None and settled_task["status"] == "completed"
            assert settled_task["result"] == "已完成"
            dispatch_row = store.get_dispatch(dispatch["id"])
            assert dispatch_row is not None and dispatch_row["status"] == "completed"

            again = await _call("orchestration_report", {"outcome": "failed"}, ctx)
            assert again.is_error and again.code == str(ErrorCode.TOOL_FAILED)
            assert "已结算" in again.content
            # 先到者生效：第二次上报不改写结论。
            assert store.get_task(task["id"])["status"] == "completed"  # type: ignore[index]

            # 写任务成功 → 任务回到 ready 等待评审。
            write_dispatch = store.start_dispatch(
                run_row["id"],
                (store.create_task(run_row["id"], "改文件", task_id="task-w")).get("id", ""),
                session_id=SESSION,
                participant=PARTICIPANT,
                mode="write",
            )
            write_ctx = _ctx(store, binding=_binding(write_dispatch["id"]))
            written = await _call(
                "orchestration_report",
                {"outcome": "succeeded", "summary": "已改"},
                write_ctx,
            )
            assert not written.is_error, written.content
            assert isinstance(written.value, dict)
            assert written.value["task_status"] == "ready"
            assert "评审" in written.content
        finally:
            store.close()

    asyncio.run(run())


def test_worker_ask_waits_for_answer(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            _, _, dispatch = _dispatch_fixture(store)
            ctx = _ctx(store, binding=_binding(dispatch["id"]))

            async def answer_soon() -> None:
                for _ in range(100):
                    question = store.latest_question_for_dispatch(dispatch["id"])
                    if question is not None:
                        store.answer_question(question["id"], "用方案 A")
                        return
                    await asyncio.sleep(0.02)
                raise AssertionError("提问未登记")

            ask_task = asyncio.create_task(
                _call(
                    "orchestration_ask",
                    {"question": "选哪个方案？", "options": ["A", "B"], "timeout_s": 5},
                    ctx,
                )
            )
            await answer_soon()
            outcome = await ask_task
            assert not outcome.is_error, outcome.content
            assert isinstance(outcome.value, dict)
            assert outcome.value["status"] == "answered"
            assert outcome.value["answer"] == "用方案 A"
            assert "用方案 A" in outcome.content
            # 答复后派发仍是 waiting，等待唤醒循环续跑（不是工具直接改状态）。
            dispatch_row = store.get_dispatch(dispatch["id"])
            assert dispatch_row is not None and dispatch_row["status"] == "waiting"
        finally:
            store.close()

    asyncio.run(run())


def test_worker_ask_timeout_leaves_question_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            _, _, dispatch = _dispatch_fixture(store)
            ctx = _ctx(store, binding=_binding(dispatch["id"]))
            ticks = iter([0.0, 100.0])
            monkeypatch.setattr(orch_tools, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
            outcome = await _call(
                "orchestration_ask", {"question": "选哪个？", "timeout_s": 5}, ctx
            )
            assert not outcome.is_error, outcome.content
            assert isinstance(outcome.value, dict)
            assert outcome.value["status"] == "pending"
            assert outcome.value["timed_out"] is True
            question = store.latest_question_for_dispatch(dispatch["id"])
            assert question is not None and question["status"] == "pending"
            dispatch_row = store.get_dispatch(dispatch["id"])
            assert dispatch_row is not None and dispatch_row["status"] == "waiting"
        finally:
            store.close()

    asyncio.run(run())


def test_worker_check_peek_read_and_ack(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            _, _, dispatch = _dispatch_fixture(store)
            message = store.send_message(
                SESSION,
                subject="协调者消息",
                body="请继续推进",
                to_addr=f"dispatch:{dispatch['id']}",
                message_type="status",
                from_addr="user",
                payload={"dispatch_id": dispatch["id"]},
            )
            ctx = _ctx(store, binding=_binding(dispatch["id"]))

            peek = await _call("orchestration_check", {"peek": True}, ctx)
            assert not peek.is_error and "请继续推进" in peek.content
            assert isinstance(peek.value, dict)
            ids = [item["id"] for item in peek.value["messages"]]
            assert message["id"] in ids
            assert store.message_receipts(message["id"]) == []

            acked = await _call("orchestration_check", {"ack": True}, ctx)
            assert not acked.is_error
            assert isinstance(acked.value, dict)
            assert message["id"] in acked.value["acknowledged"]
            receipts = store.message_receipts(message["id"])
            assert len(receipts) == 1
            assert receipts[0]["acked_at"]

            # 已读后默认 unread_only 再查为空。
            empty = await _call("orchestration_check", {}, ctx)
            assert not empty.is_error and "收件箱为空" in empty.content
        finally:
            store.close()

    asyncio.run(run())


def test_worker_send_address_resolution_and_state_checks(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            run_row, _, dispatch = _dispatch_fixture(store)
            peer_task = store.create_task(
                run_row["id"], "另一件事", task_id="task-2", assignee=OTHER
            )
            peer_dispatch = store.start_dispatch(
                run_row["id"],
                peer_task["id"],
                session_id=SESSION,
                participant=OTHER,
                mode="readonly",
            )
            ctx = _ctx(store, binding=_binding(dispatch["id"]))

            default = await _call("orchestration_send", {"subject": "进展", "body": "一半"}, ctx)
            assert not default.is_error, default.content
            assert isinstance(default.value, dict)
            sent = default.value["message"]
            assert isinstance(sent, dict)
            assert sent["to"] == "user" and sent["from"] == PARTICIPANT
            assert sent["payload"]["dispatch_id"] == dispatch["id"]
            assert sent["payload"]["task_id"] == dispatch["task_id"]

            broadcast = await _call("orchestration_send", {"subject": "同步", "to": "@all"}, ctx)
            assert not broadcast.is_error
            assert isinstance(broadcast.value, dict)
            assert broadcast.value["message"]["to"] == "@all"

            to_peer = await _call(
                "orchestration_send",
                {"subject": "给你", "to": f"dispatch:{peer_dispatch['id']}"},
                ctx,
            )
            assert not to_peer.is_error
            assert isinstance(to_peer.value, dict)
            assert to_peer.value["message"]["to"] == f"dispatch:{peer_dispatch['id']}"

            unknown_dispatch = await _call(
                "orchestration_send", {"subject": "?", "to": "dispatch:dsp_missing"}, ctx
            )
            assert unknown_dispatch.is_error
            assert unknown_dispatch.code == str(ErrorCode.TOOL_NOT_FOUND)

            bad_address = await _call(
                "orchestration_send", {"subject": "?", "to": "外人不认识"}, ctx
            )
            assert bad_address.is_error
            assert bad_address.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

            # 派发结算后不能再发消息。
            store.submit_report(dispatch["id"], WorkerReport(outcome="succeeded", summary="完成"))
            settled = await _call("orchestration_send", {"subject": "晚了"}, ctx)
            assert settled.is_error and settled.code == str(ErrorCode.TOOL_FAILED)
            assert "已结算" in settled.content
        finally:
            store.close()

    asyncio.run(run())


def test_coordinator_task_create_status_answer_and_message(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            meta = _group_meta()
            ctx = _ctx(store, meta=meta)

            created = await _call(
                "orchestration_task_create",
                {"spec": "排查登录失败", "title": "排查", "assignee": "codex"},
                ctx,
            )
            assert not created.is_error, created.content
            assert isinstance(created.value, dict)
            task = created.value["task"]
            assert isinstance(task, dict)
            assert task["assignee"] == OTHER
            assert task["status"] == "ready"
            task_id = str(task["id"])
            assert task_id in created.content

            bad_assignee = await _call(
                "orchestration_task_create", {"spec": "x", "assignee": "ghost"}, ctx
            )
            assert bad_assignee.is_error
            assert bad_assignee.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
            assert OTHER in bad_assignee.content

            status = await _call("orchestration_status", {}, ctx)
            assert not status.is_error
            assert task_id in status.content
            assert isinstance(status.value, dict)
            assert status.value["run"]["id"]
            assert len(status.value["tasks"]) == 1

            # 派发 + 提问，然后分别用 answer 与 reply_to 答复。
            dispatch = store.start_dispatch(
                str(created.value["run"]["id"]),
                task_id,
                session_id=SESSION,
                participant=OTHER,
                mode="readonly",
            )
            question = store.ask_question(dispatch["id"], "要不要动数据库？", asked_by=OTHER)
            with_question = await _call("orchestration_status", {}, ctx)
            assert "待答提问" in with_question.content
            assert question["id"] in with_question.content

            answered = await _call(
                "orchestration_answer",
                {"question_id": question["id"], "answer": "先不动"},
                ctx,
            )
            assert not answered.is_error, answered.content
            assert isinstance(answered.value, dict)
            assert answered.value["question"]["status"] == "answered"
            assert store.get_dispatch(dispatch["id"])["status"] == "waiting"  # type: ignore[index]

            # 另一条派发：message_send(reply_to=提问邮件) 自动答复。
            run_id = str(created.value["run"]["id"])
            second_task = store.create_task(run_id, "第二件事", task_id="task-2", assignee=OTHER)
            second_dispatch = store.start_dispatch(
                run_id,
                second_task["id"],
                session_id=SESSION,
                participant=OTHER,
                mode="readonly",
            )
            second_q = store.ask_question(second_dispatch["id"], "用哪个方案？", asked_by=OTHER)
            replied = await _call(
                "orchestration_message_send",
                {
                    "subject": "答复：用 A",
                    "body": "用方案 A",
                    "to": f"dispatch:{second_dispatch['id']}",
                    "reply_to": second_q["message_id"],
                },
                ctx,
            )
            assert not replied.is_error, replied.content
            assert isinstance(replied.value, dict)
            assert replied.value["auto_answered"] == second_q["id"]
            assert store.get_question(second_q["id"])["answer"] == "用方案 A"  # type: ignore[index]

            # 发群组消息：留空 to → 整个运行（run:<id>），发送者为协调者。
            group_msg = await _call(
                "orchestration_message_send",
                {"subject": "请留意", "body": "进度同步"},
                ctx,
            )
            assert not group_msg.is_error, group_msg.content
            assert isinstance(group_msg.value, dict)
            assert group_msg.value["message"]["to"] == f"run:{run_id}"
            assert group_msg.value["message"]["from"] == "user"

            # worker_done 不能发群组地址。
            worker_done = await _call(
                "orchestration_message_send",
                {"subject": "完工", "type": "worker_done"},
                ctx,
            )
            assert worker_done.is_error
            assert worker_done.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

            # 按参与者引用发给非协调者的其他参与者；未知地址 → INVALID_ARGUMENTS。
            to_peer = await _call(
                "orchestration_message_send",
                {"subject": "催一下", "to": "cli:codex"},
                ctx,
            )
            assert not to_peer.is_error, to_peer.content
            assert isinstance(to_peer.value, dict)
            assert to_peer.value["message"]["to"] == OTHER
            unknown = await _call(
                "orchestration_message_send", {"subject": "?", "to": "不存在的人"}, ctx
            )
            assert unknown.is_error and unknown.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

            # 已结算派发不可再投递。
            store.submit_report(dispatch["id"], WorkerReport(outcome="succeeded", summary="完成"))
            late = await _call(
                "orchestration_message_send",
                {"subject": "晚了", "to": f"dispatch:{dispatch['id']}"},
                ctx,
            )
            assert late.is_error and late.code == str(ErrorCode.TOOL_FAILED)

            # 未知提问 / 跨会话提问 → NOT_FOUND。
            missing = await _call(
                "orchestration_answer", {"question_id": "q_missing", "answer": "x"}, ctx
            )
            assert missing.is_error and missing.code == str(ErrorCode.TOOL_NOT_FOUND)
            other_session = _ctx(store, meta=meta, session_id="s_other")
            foreign = await _call(
                "orchestration_answer",
                {"question_id": question["id"], "answer": "x"},
                other_session,
            )
            assert foreign.is_error and foreign.code == str(ErrorCode.TOOL_NOT_FOUND)
        finally:
            store.close()

    asyncio.run(run())


def test_coordinator_status_empty_run(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            ctx = _ctx(store, meta=_group_meta())
            outcome = await _call("orchestration_status", {}, ctx)
            assert not outcome.is_error
            assert "还没有编排运行" in outcome.content
            assert isinstance(outcome.value, dict)
            assert outcome.value["run"] is None
        finally:
            store.close()

    asyncio.run(run())


def test_coordinator_tools_resolve_group_session_from_participant_sub_session(
    tmp_path: Path,
) -> None:
    """内置参与者在输出子会话（kind=chat、parent_session=群聊）里运行：
    编排台账挂在群聊会话上，协调者工具应解析到父会话而不是子会话。"""
    store = OrchestrationStore(tmp_path)

    async def run() -> None:
        try:
            group = _group_meta()
            child = SimpleNamespace(
                session_id="s_child", kind="chat", parent_session=SESSION, participants=[]
            )
            sessions = _FakeSessions({SESSION: group, "s_child": child})
            ctx = ToolContext(
                session_id="s_child",
                turn=1,
                step=1,
                services={"orchestration": store, "session_store": sessions},
            )
            created = await _call("orchestration_task_create", {"spec": "子会话里建任务"}, ctx)
            assert not created.is_error, created.content
            assert isinstance(created.value, dict)
            group_run = store.latest_run(SESSION)
            assert group_run is not None
            assert created.value["run"]["id"] == group_run["id"]
            assert store.latest_run("s_child") is None
            status = await _call("orchestration_status", {}, ctx)
            assert not status.is_error and "子会话里建任务" in status.content

            # 非群聊且父会话也不是群聊 → 仍被阻断。
            orphan = SimpleNamespace(
                session_id="s_orphan", kind="chat", parent_session=None, participants=[]
            )
            orphan_sessions = _FakeSessions(orphan)
            orphan_ctx = ToolContext(
                session_id="s_orphan",
                turn=1,
                step=1,
                services={"orchestration": store, "session_store": orphan_sessions},
            )
            blocked = await _call("orchestration_task_create", {"spec": "x"}, orphan_ctx)
            assert blocked.is_error and blocked.code == str(ErrorCode.TOOL_BLOCKED)
        finally:
            store.close()

    asyncio.run(run())
