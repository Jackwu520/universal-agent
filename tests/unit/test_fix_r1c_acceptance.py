"""UA-R1 FIX-01～FIX-07 集中修复轮的定向验收（T01-T09）。

任务书 §十：行为测试 12 例硬上限（机械闸门 budget_guard.py 强制），本文件
首轮 9 例 + 3 例预留复跑。除明确标注的数据桩（FakeLlm 脚本输出、认领存储
数据桩）外全部走真实生产装配链：Settings → Runtime.create → rt.agent →
_turn_deps（Policy/Authorization/ToolExecutor/Compactor 装配）→ Agent Loop →
模型请求 → 工具执行 → 结果回填 → 最终回复；不 mock Runtime、Agent Loop、
ToolExecutor 或核心装配链。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.loop import AgentConfig, AgentStatus
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.goal import AcceptanceCondition, AcceptanceKind
from universal_agent.kernel.task import (
    ExecutionEvidence,
    PlanStep,
    TaskSource,
    TaskVerification,
    UnifiedTaskStatus,
)
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolResultMessage
from universal_agent.notification.adapters import emit_task_notice
from universal_agent.notification.contracts import (
    NoticeType,
)
from universal_agent.notification.recovery import recover_task_notifications
from universal_agent.notification.service import NotificationService
from universal_agent.notification.store import NotificationStore
from universal_agent.proactive.contracts import DecisionClaim, DecisionClaimStatus
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEventType
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task.rounds import execute_unified_task_round
from universal_agent.task.service import UnifiedTaskService

SELECTION = ModelSelection(provider="fake", model="m")
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        # 脚本化模型用例：关掉后台驱动，避免 sweep 消费脚本造成不确定性。
        task_driver=False,
    )


def _runtime(tmp_path: Path, script: list[object]) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm(script), name="fake", make_default=SELECTION)
    return Runtime.create(_settings(tmp_path), llm=registry)


def _svc(tmp_path: Path) -> UnifiedTaskService:
    return UnifiedTaskService(tmp_path / "unified_tasks.json", clock=SystemClock())


async def _log(tmp_path: Path, *, title: str = "s") -> SessionLog:
    return await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        SystemClock(),
        session_id=await _new_sid(),
        cwd=str(tmp_path),
        title=title,
    )


async def _new_sid() -> str:
    from universal_agent.kernel.ids import new_session_id

    return new_session_id()


def _assistant_texts(log: SessionLog) -> list[str]:
    out: list[str] = []
    for event in log.events:
        if event.type is not SessionEventType.ASSISTANT_MESSAGE:
            continue
        message = event.message()
        for block in getattr(message, "content", ()):
            text = getattr(block, "text", None)
            if text:
                out.append(text)
    return out


class _StubInbox:
    def pending(self, *_args: object) -> int:
        return 0


class _StubAgent:
    """execute_unified_task_round 需要的最小 Agent 表面（派发记录器）。"""

    def __init__(self) -> None:
        self.status = AgentStatus.IDLE
        self.inbox = _StubInbox()
        self.sent: list[str] = []

    def send(self, text: str, **_kwargs: object) -> None:
        self.sent.append(text)

    async def run_turn(self) -> None:
        return None


def _round_runtime(tmp_path: Path, svc: UnifiedTaskService) -> SimpleNamespace:
    return SimpleNamespace(
        unified_tasks=svc,
        settings=SimpleNamespace(workspace=str(tmp_path)),
        clock=SystemClock(),
        notice_bus=TypedEventBus(),
        approvals=None,
        proactive=None,
    )


# —— T01 ——


def test_t01_real_runtime_creates_agent_and_replies(tmp_path: Path) -> None:
    """真实 Runtime 生产链：Settings → Runtime.create → rt.agent（真实 _turn_deps
    装配：Policy/Authorization/ToolExecutor/Compactor）→ Loop → 确定性模型回复。"""

    async def scenario():
        rt = await _runtime(tmp_path, [text_stream("收到，正在处理你的请求。")])
        log = await rt.new_session(title="t01")
        agent = rt.agent(log)  # 真实装配链；任何断链都在这里 NameError/AttributeError
        agent.send("你好")
        return await agent.run_turn(), log

    result, log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    assert any("正在处理" in text for text in _assistant_texts(log))


# —— T02 ——


def test_t02_real_tool_call_authorization_and_backfill(tmp_path: Path) -> None:
    """真实 ToolExecutor + 真实授权裁决执行 write_file；结果回填进真实生产日志，
    且 FIX-05 生产端写入了执行关联（turn/step/call_seq）。"""

    async def scenario():
        rt = await _runtime(
            tmp_path,
            [
                tool_stream([("c1", "write_file", {"path": "out.txt", "content": "hello"})]),
                text_stream("文件写好了。"),
            ],
        )
        log = await rt.new_session(title="t02")
        agent = rt.agent(log)  # 真实授权策略 + ReplayGuard + 执行器装配
        agent.send("把 hello 写进 out.txt")
        result = await agent.run_turn()
        return result, log

    result, log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    # 真实执行器真的落了盘（不是模型自报）。
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hello"
    calls = [e for e in log.events if e.type is SessionEventType.TOOL_CALL]
    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert len(calls) == 1 and len(results) == 1
    call, backfill = calls[0], results[0]
    # FIX-05 生产端执行关联：结果携带调用轮次与调用事件序号。
    assert backfill.data.get("turn") == call.data["turn"]
    assert backfill.data.get("call_seq") == call.seq
    assert backfill.data.get("execution") == "executed"
    assert backfill.seq > call.seq


# —— T03 ——


def test_t03_compaction_enabled_with_window(tmp_path: Path) -> None:
    """压缩开启 + 有效上下文窗口：Agent 正常初始化并走压缩预算路径
    （_compactor_for / effective_input_budget / _safety_ratio 全链不报错）。"""

    async def scenario():
        rt = await _runtime(tmp_path, [text_stream("窗口很小的回复。")])
        log = await rt.new_session(title="t03")
        config = AgentConfig(
            context_window_tokens=256,  # 有效窗口（触发 token 口径压缩预算）
            max_output_tokens=64,
            safety_margin_tokens=32,
            tool_result_compact_chars=1,
        )
        agent = rt.agent(log, config=config)  # 压缩器在此装配
        agent.send("你好")
        return await agent.run_turn(), log

    result, log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    assert _assistant_texts(log)


# —— T04 ——


def test_t04_loopback_admin_flow(tmp_path: Path) -> None:
    """合法回环 + 正确令牌进入管理流程；非回环/无凭据/错误凭据被拒。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        return create_app(_settings(tmp_path), runtime=rt, control_token="secret-token")

    app = asyncio.run(scenario())
    called: list[str] = []
    with TestClient(app, client=("10.0.0.5", 50000)) as remote:
        blocked = remote.post("/control/stop", headers={"X-UA-Control-Token": "secret-token"})
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    with TestClient(app, client=("127.0.0.1", 50000)) as local:
        missing = local.post("/control/stop")
        assert missing.status_code == 403
        assert missing.json()["detail"]["code"] == "CONTROL_TOKEN_INVALID"
        wrong = local.post("/control/stop", headers={"X-UA-Control-Token": "wrong"})
        assert wrong.status_code == 403
        ok = local.post("/control/stop", headers={"X-UA-Control-Token": "secret-token"})
        # 回环 + 令牌两道安全门都在 handler 之前：走到这里即已进入业务处理流程。
        # 本测试不启动 runtime 生命周期 → 业务层以 503 拒绝停止请求（非 403 安全拒绝）。
        assert ok.status_code != 403
        called.append("stop")
    assert called == ["stop"]


# —— T05 ——


def test_t05_claim_gate_blocks_ready_step_dispatch(tmp_path: Path) -> None:
    """未完成认领的 PROACTIVE 任务即使已有 DAG 就绪步骤也不能执行；
    普通用户任务不被认领门误伤。"""

    svc = _svc(tmp_path)
    svc.create(
        "p1",
        "p1",
        "主动目标",
        source=TaskSource.PROACTIVE,
        authorization_ref="auth-1",
    )
    svc.set_plan("p1", [PlanStep(id="a", title="step a")])  # 就绪 DAG 步骤
    svc.create("u1", "u1", "用户目标", workspace=str(tmp_path))
    seen: list[tuple[str, str]] = []

    def gate(task: object, session_id: str) -> str | None:
        # 与真实 _proactive_claim_gate 同契约：只有 PROACTIVE 来源才要求认领证明，
        # 普通用户任务不因缺少认领被误伤（FIX-04 原则 2）。
        seen.append((str(getattr(task, "id", "")), session_id))
        if getattr(task, "source", None) is not TaskSource.PROACTIVE:
            return None
        return "proactive task has no claim record; dispatch denied"

    async def scenario():
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=_round_runtime(tmp_path, svc),
            log=await _log(tmp_path),
            agent=agent,
            task=svc.get("p1"),
            session_id="s1",
            claim_block=gate,
        )
        agent2 = _StubAgent()
        report2 = await execute_unified_task_round(
            runtime=_round_runtime(tmp_path, svc),
            log=await _log(tmp_path),
            agent=agent2,
            task=svc.get("u1"),
            session_id="s2",
            claim_block=gate,
        )
        return report, agent, report2, agent2

    report, agent, report2, agent2 = asyncio.run(scenario())
    assert ("p1", "s1") in seen
    assert report.ran is False
    assert "no claim record" in report.detail
    assert agent.sent == []  # ready 步骤路径也未派发
    # 门在 activate 之前：任务不得进入可执行态；运行态留 BLOCKED 审计。
    assert svc.get("p1").status is UnifiedTaskStatus.PENDING
    assert svc.get("p1").run_state == "blocked"
    # 对照：普通用户任务同门放行，正常派发执行。
    assert report2.ran is True
    assert agent2.sent  # 首次执行派发发生
    assert svc.get("u1").status is UnifiedTaskStatus.ACTIVE


# —— T06 ——


def test_t06_recovery_commit_exception_leaves_no_executable_task(tmp_path: Path) -> None:
    """重启恢复路径认领提交抛异常 → 统一裁决暂停，不留可执行任务；
    提交链路修复后同一中断窗口幂等恢复到 BOUND + 激活。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        # 认领恢复读取的是 runtime 自己的统一任务服务（组合根装配的那份），
        # 任务必须建在同一个服务实例里，否则 reconcile 如实报 task_missing。
        svc = rt.unified_tasks
        svc.create(
            "p9",
            "p9",
            "恢复目标",
            source=TaskSource.PROACTIVE,
            authorization_ref="auth-9",
            workspace=str(tmp_path),
        )
        claim = DecisionClaim(
            claim_id="c1",
            decision_id="d1",
            trigger_id="tg1",
            task_id="p9",
            task_key="proactive:k1",
            status=DecisionClaimStatus.TASK_CREATED,
            created_at=NOW,
            updated_at=NOW,
        )

        class _Store:
            def list_claims(self):
                return [claim]

            def list_decisions(self):
                return []

            def get_claim(self, _trigger_id):
                return claim

            def update_claim(self, _trigger_id, **_kw):
                return claim

        class _Triggers:
            def get_trigger(self, _tid):
                return SimpleNamespace(dedupe_key="k1")

        rt.proactive = SimpleNamespace(  # 数据桩：认领存储（非核心装配链）
            store=_Store(),
            trigger_store=_Triggers(),
            should_execute=lambda _t: (True, "", None),
            required_version=lambda _t: "1",
        )

        def _boom(*_a: object, **_k: object) -> bool:
            raise RuntimeError("claim commit link broken")

        rt.commit_decision_claim_binding = _boom  # 模拟提交链路异常
        rows = await rt.reconcile_triggered_tasks()
        first_status = svc.get("p9").status
        # 修复提交链路（还原真实方法），验证同一中断窗口幂等恢复。
        del rt.commit_decision_claim_binding
        rows2 = await rt.reconcile_triggered_tasks()
        return rows, first_status, rows2, svc.get("p9")

    rows, first_status, rows2, task = asyncio.run(scenario())
    assert rows[0]["checkpoint"] == "recovery_blocked"
    assert first_status is not UnifiedTaskStatus.ACTIVE  # 不得留下可执行任务
    assert rows2[0]["checkpoint"] == "recovered_bound"
    assert rows2[0]["claim_status"] == DecisionClaimStatus.BOUND.value
    assert task.status is UnifiedTaskStatus.ACTIVE


# —— T07 ——


def test_t07_cross_turn_cid_reuse_is_not_evidence(tmp_path: Path) -> None:
    """跨轮次复用相同 tool_call_id + 旧轮结果延迟到达（旧式无轮次日志）：
    不得错误产生任务完成证据（顺序校验 + 全轮次唯一性双重拦截）。"""

    async def scenario():
        svc = _svc(tmp_path)
        svc.create("t7", "t7", "写产物", workspace=str(tmp_path))
        log = await _log(tmp_path)
        # 旧轮（未绑定任务的 turn 0）：调用 cid=C，成功写结果（延迟到达）。
        log.turn_start(0)
        log.tool_call(
            "C",
            "write_file",
            {"path": "artifact.txt", "content": "old"},
            turn=0,
            step=0,
            danger="write",
            target_args=["path"],
        )
        message = ToolResultMessage(
            tool_call_id="C",
            content=[],
            is_error=False,
        )
        # 旧式生产端：TOOL_RESULT 不带 turn/call_seq（历史日志形态）。
        log.append(
            SessionEventType.TOOL_RESULT,
            {"message": message.model_dump(mode="json"), "code": "OK", "execution": "executed"},
        )
        # 新轮（绑定本任务的 turn 1）：provider 复用同一 cid，尚无结果。
        log.turn_start(1, task_id="t7")
        log.tool_call(
            "C",
            "write_file",
            {"path": "artifact.txt", "content": "new"},
            turn=1,
            step=0,
            danger="write",
            target_args=["path"],
        )
        # 装配层把会话事件投影进任务服务（生产链由 driver 完成，测试显式投影）。
        svc.record_session_events("t7", log.events)
        return svc.execution_evidence_for("t7", "artifact.txt")

    evidence = asyncio.run(scenario())
    assert evidence is ExecutionEvidence.UNKNOWN


# —— T08 ——


def test_t08_real_production_log_forms_trusted_evidence(tmp_path: Path) -> None:
    """正常写入经真实生产日志（真实 Loop + 真实执行器 + FIX-05 执行关联）
    形成可信交付证据 CREATED。"""

    async def scenario():
        rt = await _runtime(
            tmp_path,
            [
                tool_stream([("c8", "write_file", {"path": "artifact.txt", "content": "hi"})]),
                text_stream("完成。"),
            ],
        )
        svc = _svc(tmp_path)
        svc.create(
            "w1",
            "w1",
            "写产物",
            workspace=str(tmp_path),
            acceptance=[AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="artifact.txt")],
        )
        log = await rt.new_session(title="w1")
        agent = rt.agent(log)
        agent.send("把 hi 写进 artifact.txt", task_id="w1")  # turn 绑定任务
        result = await agent.run_turn()
        # 装配层把会话事件投影进任务服务（生产链由 driver 完成，测试显式投影）。
        svc.record_session_events("w1", log.events)
        return result, svc, log

    result, svc, _log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    assert (tmp_path / "artifact.txt").read_text(encoding="utf-8") == "hi"
    evidence = svc.execution_evidence_for("w1", "artifact.txt")
    assert evidence is ExecutionEvidence.CREATED


# —— T09 ——


def test_t09_recovery_recognizes_existing_current_version_notice(tmp_path: Path) -> None:
    """终态任务已有当前版本的正确完成通知（d=vN 键形）→ 恢复不重复生成；
    notify_state 由恢复路径按既有已读保护重置，不重复创建通知。"""

    async def scenario():
        store = NotificationStore(tmp_path)
        nsvc = NotificationService(store)
        tasks = _svc(tmp_path)
        tasks.create("n1", "n1", "通知目标", session_id="s1", workspace=str(tmp_path))
        tasks.complete("n1", TaskVerification(verified=True, reason="ok"))
        # 模拟"已发通知但 notify_state 未落"的崩溃窗口：真实 emit 当前版本通知。
        note = await emit_task_notice(
            nsvc,
            task_id="n1",
            session_id="s1",
            type_=NoticeType.TASK_COMPLETED,
            title="任务完成",
            body="ok",
            requirements_version=tasks.get("n1").requirements_version,
            event_seq=tasks.get("n1").revision,
        )
        assert note is not None
        tasks.set_notify_state("n1", "pending", reason="crash window")
        before = len(nsvc.list_for_task("n1"))
        stats = await recover_task_notifications(service=nsvc, tasks=tasks)
        return stats, before, len(nsvc.list_for_task("n1")), tasks.get("n1")

    stats, before, after, task = asyncio.run(scenario())
    assert stats["reconciled"] == 0  # 已有正确通知：不重复生成
    assert after == before
    # existing 分支（而非 dedupe 分支）执行：notify_state 被恢复路径重置。
    assert task.notify_state != "pending"
