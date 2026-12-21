"""UA-R1 最终工程收口轮的定向验收（任务书 §十：T01-T07）。

预算：budget_guard 机械闸门 10 例上限，本文件 7 例 + 预留 3 例失败复跑。
与上一轮（tests/unit/test_fix_r1c_acceptance.py）的区别：收口轮场景映射为
T01-T07，其中 T01 必须从**真实 Scheduler 生产入口**进入主动决策（不得手工
构造 PROACTIVE 任务替代），T05 必须 TestClient lifespan 正常启动并获得预期
业务响应，T07 为清理后完整冒烟。除明确标注的数据桩（FakeLlm 脚本输出）外
全部走真实生产装配链。
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.loop import AgentStatus
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.persistent import _proactive_claim_gate
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.task import (
    ExecutionEvidence,
    PlanStep,
    TaskActor,
    TaskSource,
    UnifiedTaskStatus,
)
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolResultMessage
from universal_agent.proactive.contracts import (
    DecisionClaimStatus,
    DecisionKind,
    DecisionRecord,
    DecisionSource,
)
from universal_agent.proactive.store import ProactiveStore
from universal_agent.scheduler.contracts import (
    ScheduleDefinition,
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerReason,
    TriggerRecord,
)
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
        # T01：真实 ProactiveAuthorizer 登记的授权引用（生产 Settings 字段）。
        proactive_authorized_refs=("auth-t01",),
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
    """execute_unified_task_round 需要的最小 Agent 表面（派发记录器）。

    `status` 必须是真实 `AgentStatus.IDLE`：round 入口按它判忙（生产契约）。
    """

    def __init__(self) -> None:
        self.status = AgentStatus.IDLE
        self.inbox = _StubInbox()
        self.sent: list[str] = []

    def send(self, text: str, **_kwargs: object) -> None:
        self.sent.append(text)

    async def run_turn(self) -> None:
        return None


def _trigger_task_id(prefix: str, dedupe_key: str) -> str:
    """与 bootstrap/application._trigger_task_id 同一算法（生产任务 id 可重现）。"""
    digest = hashlib.sha1(dedupe_key.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


# —— T01：真实 Scheduler 生产入口的主动任务认领 ——


def test_t01_real_scheduler_chain_claim_gate_blocks_invalidated_claim(
    tmp_path: Path,
) -> None:
    """从真实 Scheduler TASK 消费链（proactive.attach → 组合根 _claim_and_ensure）
    进入主动决策：生产入口创建的任务 source=SCHEDULE 且持有持久化认领；
    授权撤销后，即使任务已有 ready DAG 步骤，真实认领门也不得派发。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        scheduler = rt.scheduler
        assert scheduler is not None and rt.proactive is not None
        store = scheduler.scheduler_store
        now = rt.clock.now()
        # 0) 真实调度定义落盘（决策 stale 复核会查它：版本一致 + ACTIVE + 授权匹配）。
        store.add_schedule(
            ScheduleDefinition(
                id="sch-t01",
                kind=ScheduleKind.TASK,
                timing=ScheduleTiming(
                    type=ScheduleType.FIXED_INTERVAL,
                    first_fire_at=now - timedelta(seconds=5),
                    interval_seconds=3600.0,
                ),
                created_at=NOW,
                updated_at=NOW,
                payload={"authorization_ref": "auth-t01", "unified_task": True},
            )
        )
        # 1) 真实触发记录落盘（SCHEDULE 来源，TASK 种类）。
        trigger, _created = store.record_trigger(
            TriggerRecord(
                id="trg-t01",
                dedupe_key="t01-dedupe",
                origin=TriggerOrigin.SCHEDULE,
                schedule_id="sch-t01",
                schedule_version=1,
                schedule_kind=ScheduleKind.TASK,
                trigger_reason=TriggerReason.SCHEDULED,
                scheduled_for=now - timedelta(seconds=5),
                fired_at=now - timedelta(seconds=5),
                fire_count=1,
                scope="local",
                payload={"unified_task": True, "objective": "真实调度入口任务"},
            )
        )
        # 2) 真实决策落盘（consume 的幂等重放分支：决策已生成的生产状态，零模型）。
        rt.proactive.store.commit_decision(
            DecisionRecord(
                decision_id="dec-t01",
                trigger_id=trigger.id,
                decision=DecisionKind.EXECUTE,
                decision_source=DecisionSource.RULE,
                reason="真实调度入口验收",
                scope="local",
                authorization_ref="auth-t01",
                created_at=NOW,
            )
        )
        # 3) 生产装配链的 TASK 消费者（engine.consume 与组合根 _claim_and_ensure 的
        #    叠加闭包——生产 tick 派发时调用的同一个对象）。
        consumer = scheduler.get_consumer(ScheduleKind.TASK)
        assert consumer is not None
        outcome = await consumer(trigger)
        task_id = _trigger_task_id("sch", trigger.dedupe_key)
        task = rt.unified_tasks.get(task_id)
        claim = rt.proactive.store.get_claim_by_task(task_id)
        # 生产链快照必须在撤销授权**之前**取值：门禁拒绝后的统一裁决会把任务与
        # 认领改写为暂停/阻断（服务返回活引用），断言读旧值会与终态混淆。
        produced_source = task.source
        produced_task_status = task.status
        produced_claim_status = claim.status
        # 4) 制造认领失效：撤销授权引用（真实 ProactiveAuthorizer.revoke）。
        revoked = rt.proactive.authorizer.revoke("auth-t01")
        # 5) 就绪 DAG 步骤 + 真实认领门（组合根工厂生成的同一 gate）。
        rt.unified_tasks.set_plan(task_id, [PlanStep(id="a", title="step a")])
        gate = _proactive_claim_gate(rt)
        session_id = str(task.links.primary_session_id or "")
        block = gate(task, session_id)
        round_log = await rt.new_session(title="t01-gate")
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=rt,
            log=round_log,
            agent=agent,
            task=rt.unified_tasks.get(task_id),
            session_id=session_id,
            claim_block=gate,
        )
        # 重复检查仍拒绝：决策已被首查标 STALE，后续一律 decision_inactive:stale。
        block_repeat = gate(task, session_id)
        return (
            outcome,
            produced_source,
            produced_task_status,
            produced_claim_status,
            revoked,
            block,
            block_repeat,
            report,
            agent,
            rt.unified_tasks.get(task_id),
        )

    (
        outcome,
        produced_source,
        produced_task_status,
        produced_claim_status,
        revoked,
        block,
        block_repeat,
        report,
        agent,
        final_task,
    ) = asyncio.run(scenario())
    # 生产链真实证据：入口创建的任务是 SCHEDULE 来源（不是手工 PROACTIVE），
    # 持久化认领 BOUND、任务已激活、归属字段已由程序写入——撤销授权前的生产终态。
    assert produced_source is TaskSource.SCHEDULE
    assert produced_claim_status is DecisionClaimStatus.BOUND
    assert produced_task_status is UnifiedTaskStatus.ACTIVE
    assert "PROCESSED" in str(outcome) or outcome[0].value == "processed"
    # 授权撤销后真实门拒绝；ready DAG 步骤也不得派发。
    assert revoked is True
    # 首次失效原因：verify_decision 首查发现授权撤销，把决策标 STALE（原因串带
    # authorization_revoked）；此后每次检查直接命中 decision_inactive:stale。
    assert block is not None and "authorization_revoked" in block
    assert block_repeat is not None and "decision_inactive:stale" in block_repeat
    assert report.ran is False
    assert "decision_inactive:stale" in report.detail
    assert agent.sent == []  # ready 步骤路径也未派发
    assert final_task.run_state == "blocked"  # 统一裁决暂停可执行态
    assert final_task.status is UnifiedTaskStatus.PAUSED
    assert final_task.links.proactive_claim_id is not None  # 归属随任务持久化


# —— T02：认领提交异常与重启恢复（真实 Runtime 内的 unified_tasks 实例） ——


def test_t02_recovery_commit_exception_leaves_no_executable_task(tmp_path: Path) -> None:
    """重启恢复路径认领提交抛异常 → 统一裁决暂停，不留可执行任务、不重复建会话；
    提交链路修复后同一中断窗口幂等恢复到 BOUND + 激活。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        # 认领恢复读取的是 runtime 自己的统一任务服务（组合根装配的那份）。
        svc = rt.unified_tasks
        svc.create(
            "p9",
            "p9",
            "恢复目标",
            source=TaskSource.PROACTIVE,
            authorization_ref="auth-9",
            workspace=str(tmp_path),
        )
        from universal_agent.proactive.contracts import DecisionClaim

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
        sessions_before = svc.get("p9").links.primary_session_id
        # 修复提交链路（还原真实方法），验证同一中断窗口幂等恢复。
        del rt.commit_decision_claim_binding
        rows2 = await rt.reconcile_triggered_tasks()
        return rows, first_status, sessions_before, rows2, svc.get("p9")

    rows, first_status, sessions_before, rows2, task = asyncio.run(scenario())
    assert rows[0]["checkpoint"] == "recovery_blocked"
    assert first_status is not UnifiedTaskStatus.ACTIVE  # 不得留下可执行任务
    assert sessions_before is None  # 不重复创建主会话
    assert rows2[0]["checkpoint"] == "recovered_bound"
    assert rows2[0]["claim_status"] == DecisionClaimStatus.BOUND.value
    assert task.status is UnifiedTaskStatus.ACTIVE


# —— T03：跨轮次重复调用 ID 不得成为新任务交付证据 ——


def test_t03_cross_turn_cid_reuse_is_not_evidence(tmp_path: Path) -> None:
    """跨轮次复用相同 tool_call_id + 旧轮结果延迟到达（旧式无轮次日志）：
    不得错误产生任务完成证据（顺序校验 + 全轮次唯一性双重拦截）。"""

    async def scenario():
        svc = _svc(tmp_path)
        svc.create("t3", "t3", "写产物", workspace=str(tmp_path))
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
        log.turn_start(1, task_id="t3")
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
        svc.record_session_events("t3", log.events)
        return svc.execution_evidence_for("t3", "artifact.txt")

    evidence = asyncio.run(scenario())
    assert evidence is ExecutionEvidence.UNKNOWN


# —— T04：run_batch 并行写入的执行证据配对 ——


def test_t04_run_batch_parallel_evidence_pairing(tmp_path: Path) -> None:
    """模型单轮发出两个工具调用 → 真实 ToolExecutor.run_batch 并行执行：
    每个结果的 turn/step/call_seq 与对应调用严格对应，结果序号大于调用序号。"""

    async def scenario():
        rt = await _runtime(
            tmp_path,
            [
                tool_stream(
                    [
                        ("b1", "write_file", {"path": "a.txt", "content": "alpha"}),
                        ("b2", "write_file", {"path": "b.txt", "content": "beta"}),
                    ]
                ),
                text_stream("两个文件都写好了。"),
            ],
        )
        log = await rt.new_session(title="t04")
        agent = rt.agent(log)
        agent.send("并行写两个文件")
        result = await agent.run_turn()
        return result, log

    result, log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "beta"
    calls = [e for e in log.events if e.type is SessionEventType.TOOL_CALL]
    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert len(calls) == 2 and len(results) == 2
    call_by_id = {e.data["tool_call_id"]: e for e in calls}
    result_by_id = {e.data["message"]["tool_call_id"]: e for e in results}
    assert set(result_by_id) == {"b1", "b2"}
    for cid in ("b1", "b2"):
        call, backfill = call_by_id[cid], result_by_id[cid]
        # FIX-05 生产端执行关联：turn/step 一致，call_seq 指回调用事件，结果在其后。
        assert backfill.data.get("turn") == call.data["turn"]
        assert backfill.data.get("step") == call.data["step"]
        assert backfill.data.get("call_seq") == call.seq
        assert backfill.seq > call.seq
        assert backfill.data.get("execution") == "executed"


# —— T05：合法管理 API 请求（TestClient lifespan 正常启动 + 预期业务响应） ——


def test_t05_lifespan_started_admin_request_gets_business_response(tmp_path: Path) -> None:
    """TestClient lifespan 正常启动（runtime 生命周期 RUNNING），合法管理请求
    获得真实业务响应（/runtime/info 返回装配视图，非 403/503 兜底）。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        return create_app(_settings(tmp_path), runtime=rt, control_token="secret-token")

    app = asyncio.run(scenario())
    # 回环客户端：管理接口的两道安全门（回环 + 令牌）都在 handler 之前。
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # 进入 with 块即完整跑 app lifespan 启动链。
        info = client.get("/runtime/info")
        assert info.status_code == 200
        body = info.json()
        assert body["backend"] == "ua-2"
        features = body["features"]
        # lifespan 启动后的真实能力视图（不是未启动的兜底）。
        assert features["scheduler"] is True
        assert features["proactive"] is True
        assert body["workspace"] == str(tmp_path)
        # 合法管理请求的业务响应：任务列表接口返回结构化数据（非 403 安全拒绝）。
        tasks = client.get(
            "/tasks",
            headers={"X-UA-Control-Token": "secret-token"},
        )
        assert tasks.status_code == 200
        assert isinstance(tasks.json(), (list, dict))


# —— T06：正常用户任务不被主动认领门禁误伤 ——


def test_t06_normal_user_task_not_blocked_by_claim_gate(tmp_path: Path) -> None:
    """合法普通用户任务（无认领记录、非 PROACTIVE 来源）经真实认领门正常派发。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        svc = rt.unified_tasks
        svc.create("u1", "u1", "用户目标", workspace=str(tmp_path))  # source=USER
        gate = _proactive_claim_gate(rt)  # 真实门（不是测试桩）
        round_log = await rt.new_session(title="t06")
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=rt,
            log=round_log,
            agent=agent,
            task=svc.get("u1"),
            session_id=str(round_log.session_id),
            claim_block=gate,
        )
        return report, agent, svc.get("u1")

    report, agent, task = asyncio.run(scenario())
    assert report.ran is True  # 门禁放行，正常派发
    assert agent.sent  # 首次执行派发发生
    assert task.status is UnifiedTaskStatus.ACTIVE
    assert task.run_state != "blocked"


# —— T07：清理后 Runtime 完整冒烟 ——


def test_t07_full_smoke_after_cleanup(tmp_path: Path) -> None:
    """Settings → Runtime.create → Agent → 确定性模型 → 工具调用 → 结果回填
    → 最终回复：清理（删符号/合并重复/类型治理）后全链一次跑通。"""

    async def scenario():
        rt = await _runtime(
            tmp_path,
            [
                tool_stream([("c7", "write_file", {"path": "smoke.txt", "content": "ok"})]),
                text_stream("冒烟完成。"),
            ],
        )
        log = await rt.new_session(title="t07")
        agent = rt.agent(log)  # 真实装配链：Policy/Authorization/ToolExecutor/Compactor
        agent.send("写冒烟文件")
        result = await agent.run_turn()
        await rt.close()
        return result, log

    result, log = asyncio.run(scenario())
    assert result.reason.value == "completed"
    assert (tmp_path / "smoke.txt").read_text(encoding="utf-8") == "ok"
    calls = [e for e in log.events if e.type is SessionEventType.TOOL_CALL]
    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert len(calls) == 1 and len(results) == 1
    assert results[0].data.get("call_seq") == calls[0].seq
    assert results[0].seq > calls[0].seq
    assert any("冒烟完成" in text for text in _assistant_texts(log))


# —— FINAL-01：主动任务认领归属持久化（合并前修复轮） ——


async def _produce_proactive_task(tmp_path: Path, tag: str):
    """T01 前半段的生产链复用：真实 schedule+trigger+decision+consumer 链
    创建决策任务（SCHEDULE 来源 + 程序写入归属 + BOUND 认领），零模型。"""
    rt = await _runtime(tmp_path, [])
    scheduler = rt.scheduler
    assert scheduler is not None and rt.proactive is not None
    store = scheduler.scheduler_store
    now = rt.clock.now()
    store.add_schedule(
        ScheduleDefinition(
            id=f"sch-{tag}",
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(
                type=ScheduleType.FIXED_INTERVAL,
                first_fire_at=now - timedelta(seconds=5),
                interval_seconds=3600.0,
            ),
            created_at=NOW,
            updated_at=NOW,
            payload={"authorization_ref": "auth-t01", "unified_task": True},
        )
    )
    trigger, _created = store.record_trigger(
        TriggerRecord(
            id=f"trg-{tag}",
            dedupe_key=f"{tag}-dedupe",
            origin=TriggerOrigin.SCHEDULE,
            schedule_id=f"sch-{tag}",
            schedule_version=1,
            schedule_kind=ScheduleKind.TASK,
            trigger_reason=TriggerReason.SCHEDULED,
            scheduled_for=now - timedelta(seconds=5),
            fired_at=now - timedelta(seconds=5),
            fire_count=1,
            scope="local",
            payload={"unified_task": True, "objective": f"{tag} 生产链任务"},
        )
    )
    rt.proactive.store.commit_decision(
        DecisionRecord(
            decision_id=f"dec-{tag}",
            trigger_id=trigger.id,
            decision=DecisionKind.EXECUTE,
            decision_source=DecisionSource.RULE,
            reason=f"{tag} 验收",
            scope="local",
            authorization_ref="auth-t01",
            created_at=NOW,
        )
    )
    consumer = scheduler.get_consumer(ScheduleKind.TASK)
    assert consumer is not None
    await consumer(trigger)
    # 与 T01 一致：用 record_trigger 返回的 dedupe_key 推导任务 id（store 可能
    # 规范化 dedupe_key，硬拼字符串会与生产 task_id 不一致）。
    task_id = _trigger_task_id("sch", trigger.dedupe_key)
    return rt, task_id, rt.unified_tasks.get(task_id)


def test_final01_claim_record_lost_safe_block(tmp_path: Path, monkeypatch) -> None:
    """FINAL-01：认领记录丢失（有界清理淘汰/文件缺失）后，任务自身仍持有
    持久化归属——门禁不得放行、不降级为普通任务，统一裁决保守暂停。"""

    async def scenario():
        rt, task_id, task = await _produce_proactive_task(tmp_path, "t08")
        assert task is not None
        assert task.links.proactive_claim_id is not None  # 决策创建时程序写入
        engine = rt.proactive
        assert engine is not None
        # 前置：丢失前认领记录真实存在，且就是当前任务的有效认领归属。
        claim_before = engine.store.get_claim_by_task(task_id)
        assert claim_before is not None
        assert claim_before.claim_id == task.links.proactive_claim_id
        # 模拟 ProactiveStore 记录丢失（等价于淘汰/存储文件缺失后的空记录视图）：
        # 仅把本测试实例引擎持有的存储引用换成交互隔离的空库；安全门自身判决逻辑
        # 不替换、任务状态不伪造，门禁仍走真实的 engine.store.get_claim_by_task。
        monkeypatch.setattr(engine, "_store", ProactiveStore(tmp_path / "lost-claims"))
        assert engine.store.get_claim_by_task(task_id) is None
        rt.unified_tasks.set_plan(task_id, [PlanStep(id="a", title="step a")])
        gate = _proactive_claim_gate(rt)
        session_id = str(task.links.primary_session_id or "")
        block = gate(task, session_id)
        round_log = await rt.new_session(title="t08-gate")
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=rt,
            log=round_log,
            agent=agent,
            task=rt.unified_tasks.get(task_id),
            session_id=session_id,
            claim_block=gate,
        )
        return block, report, agent, rt.unified_tasks.get(task_id)

    block, report, agent, final_task = asyncio.run(scenario())
    assert block is not None and "no matching claim record" in block
    assert report.ran is False
    assert agent.sent == []  # 无任何工具派发与外部副作用
    assert final_task.status is UnifiedTaskStatus.PAUSED
    assert final_task.run_state == "blocked"
    assert final_task.links.proactive_claim_id is not None  # 归属不随记录丢失


def test_final01_engine_disabled_no_bypass(tmp_path: Path) -> None:
    """FINAL-01：主动引擎关闭（未装配/停用）后，持有归属的主动任务
    不得绕过门禁——保守拒绝并暂停，不降级为普通任务。"""

    async def scenario():
        rt, task_id, task = await _produce_proactive_task(tmp_path, "t09")
        assert task is not None and task.links.proactive_claim_id is not None
        rt.proactive = None  # 引擎关闭：装配缺失后的 runtime 形态
        rt.unified_tasks.set_plan(task_id, [PlanStep(id="a", title="step a")])
        gate = _proactive_claim_gate(rt)
        session_id = str(task.links.primary_session_id or "")
        block = gate(task, session_id)
        round_log = await rt.new_session(title="t09-gate")
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=rt,
            log=round_log,
            agent=agent,
            task=rt.unified_tasks.get(task_id),
            session_id=session_id,
            claim_block=gate,
        )
        return block, report, agent, rt.unified_tasks.get(task_id)

    block, report, agent, final_task = asyncio.run(scenario())
    assert block is not None and "engine is unavailable" in block
    assert report.ran is False
    assert agent.sent == []
    assert final_task.status is UnifiedTaskStatus.PAUSED
    assert final_task.run_state == "blocked"


def test_final01_normal_tasks_not_blocked(tmp_path: Path) -> None:
    """FINAL-01：普通用户任务与心跳型 SCHEDULE 任务（带授权引用但无认领
    归属——与生产 app.py 心跳创建同参）不被归属门误伤，维持既有放行行为。"""

    async def scenario():
        rt = await _runtime(tmp_path, [])
        svc = rt.unified_tasks
        svc.create("u-final01", "u-final01", "用户目标", workspace=str(tmp_path))
        unified, _created = svc.ensure_triggered(
            "u-hb-t10",
            TaskSource.SCHEDULE,
            "heartbeat:hb-t10",
            name="hb-t10",
            objective="长期关注",
            authorization_ref="auth-hb-t10",
            actor=TaskActor.SYSTEM,
        )
        assert unified.links.proactive_claim_id is None  # 心跳入口不写归属
        gate = _proactive_claim_gate(rt)
        block_user = gate(svc.get("u-final01"), "s-user")
        block_hb = gate(svc.get("u-hb-t10"), "s-hb")
        round_log = await rt.new_session(title="t10")
        agent = _StubAgent()
        report = await execute_unified_task_round(
            runtime=rt,
            log=round_log,
            agent=agent,
            task=svc.get("u-final01"),
            session_id=str(round_log.session_id),
            claim_block=gate,
        )
        return block_user, block_hb, report, agent

    block_user, block_hb, report, agent = asyncio.run(scenario())
    assert block_user is None  # 普通用户任务：无归属、无认领 → 放行
    assert block_hb is None  # 心跳型 SCHEDULE 任务：带授权引用但无归属 → 放行
    assert report.ran is True
    assert agent.sent  # 正常派发发生
