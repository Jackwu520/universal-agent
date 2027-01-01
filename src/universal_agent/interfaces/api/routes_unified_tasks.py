"""统一任务 HTTP 读写与核验。仅作协议适配，复用原任务服务和唯一终态结算链。"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from universal_agent.interfaces.api.auth import require_session, task_visible
from universal_agent.interfaces.api.product_support import ApiDeps, error_status
from universal_agent.interfaces.api.requests import (
    AmendUnifiedTaskRequest,
    BriefChangeDecisionRequest,
    CreateUnifiedTaskRequest,
    ExtendTaskBudgetRequest,
    UnifiedTaskAutonomyRequest,
    UnifiedTaskControlRequest,
    UnifiedTaskPlanRequest,
    UnifiedTaskReverifyRequest,
    UnifiedTaskVerifyRequest,
)
from universal_agent.interfaces.api.support import (
    _private_paths,
    _require_loopback_client,
    _resolve_in_workspace,
    bound_workspace_root,
    resource_root_allowed,
)
from universal_agent.kernel.goal import AcceptanceCondition, AcceptanceKind
from universal_agent.kernel.task import TaskActor, TaskCategory, TaskVerification, UnifiedTaskStatus
from universal_agent.session.goal import fold_goal
from universal_agent.task.rounds import cancel_unified_task, finalize_task_terminal
from universal_agent.task.service import TaskManagementError
from universal_agent.tool.execution.local import Workspace


def _check_project_submission(
    rt: Any, log: Any, root: Path, payload: CreateUnifiedTaskRequest
) -> None:
    """项目表单只收窄目录与会话，不给旧调用方指定或覆盖执行根。"""
    meta = log.meta
    if (
        not meta.cwd
        or str(root) != payload.workspace_root
        or meta.personal
        or meta.parent_session
        or getattr(meta, "readonly", False)
        or meta.kind != "chat"
        or meta.agent_id
    ):
        raise error_status(409, "WORKSPACE_MISMATCH", "项目或会话已变化，请重新选择内置项目会话。")
    goal = fold_goal(log.events)
    if rt.unified_tasks.current_for_session(meta.session_id) or (goal and not goal.finished):
        if rt.unified_tasks.get(payload.task_id) is not None:
            raise error_status(409, "TASK_EXISTS", "该任务编号已存在，请核对原任务。")
        raise error_status(
            409, "TASK_CONFLICT", "该会话还有未结束的任务或目标，请先处理或换个会话。"
        )
    if payload.authorization_ref is not None:
        raise error_status(400, "TASK_FORBIDDEN", "创建项目任务不能指定授权引用。")
    if not payload.conditions or any(
        c.kind is AcceptanceKind.COMMAND_EXIT_ZERO
        or (c.kind is not AcceptanceKind.FILE_EXISTS and not c.value)
        for c in payload.conditions
    ):
        raise error_status(400, "TASK_INVALID_CONDITION", "请提供可核验的文件条件，不支持命令。")
    workspace = Workspace(root)
    private = _private_paths(rt, workspace)
    for path in [*payload.deliverables, *(c.path for c in payload.conditions)]:
        relative = PureWindowsPath(path)
        if (
            not relative.parts
            or relative.anchor
            or ".." in relative.parts
            or ":" in path
            or path.strip() != path
            or "\\" in path
        ):
            raise error_status(400, "TASK_INVALID_PATH", "请使用项目内的相对文件路径。")
        try:
            target = _resolve_in_workspace(workspace, path, private)
        except HTTPException as exc:
            if exc.status_code == 403:
                raise error_status(403, "TASK_PATH_FORBIDDEN", "请移除受保护的文件路径。") from exc
            raise
        if target.is_dir():
            raise error_status(400, "TASK_INVALID_PATH", "请指定文件，而不是目录。")


def register_unified_task_routes(
    api: FastAPI, deps: ApiDeps, admin_dependencies: list[Any]
) -> None:
    get_runtime = deps.get_runtime

    def _task_error(exc: TaskManagementError) -> HTTPException:
        conflict = {
            "TASK_EXISTS",
            "TASK_STALE",
            "TASK_CONFLICT",
            "TASK_FORBIDDEN",
            "TASK_ARCHIVED",
            "TASK_CANCELLED",
            # CLOSE-03：提案已被替换/处理/过期——需要用户重新查看最新提案。
            "TASK_PROPOSAL_SUPERSEDED",
            "TASK_NO_PROPOSAL",
        }
        return error_status(409 if exc.code in conflict else 400, exc.code, exc.message)

    @api.get("/tasks")
    async def list_unified_tasks(
        request: Request,
        status: UnifiedTaskStatus | None = None,
        category: TaskCategory | None = None,
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        tasks = get_runtime().unified_tasks.list_tasks(status=status, category=category)
        return {
            "tasks": [task.model_dump(mode="json") for task in tasks if task_visible(request, task)]
        }

    @api.get("/tasks/{task_id}")
    async def get_unified_task(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        task = get_runtime().unified_tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        return {"task": task.model_dump(mode="json")}

    @api.get("/tasks/{task_id}/history")
    async def get_unified_task_history(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            history = get_runtime().unified_tasks.history(task_id)
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"history": [entry.model_dump(mode="json") for entry in history]}

    @api.post("/tasks")
    async def create_unified_task(
        payload: CreateUnifiedTaskRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        rt = get_runtime()
        if not all(s.strip() for s in (payload.task_id, payload.name, payload.objective)):
            raise error_status(400, "TASK_INVALID", "任务编号、名称和目标不能为空。")
        sid = payload.session_id
        if sid is None:
            if payload.workspace_root is not None:
                raise error_status(400, "TASK_INVALID", "项目任务必须选择会话。")
            result = _create(payload, "")
            await rt.authorization.bind_created(task_id=payload.task_id)
            return result
        if not sid.strip():
            raise error_status(400, "TASK_INVALID", "会话编号不能为空。")
        require_session(request, sid)
        lock = deps.state.lock(sid)
        if lock.locked() or sid in deps.state.runners:
            raise error_status(409, "SESSION_BUSY", "会话正忙，请稍后再提交。")
        async with lock:
            log = await deps.open_session(rt, sid)
            if not request.state.ua_live():
                raise error_status(403, "ADMIN_TOKEN_INVALID", "设备授权已失效。")
            require_session(request, sid)
            if log.meta.session_id != sid or str(log.session_id) != sid:
                raise error_status(409, "WORKSPACE_MISMATCH", "会话记录不一致，请重新打开。")
            try:
                root = bound_workspace_root(rt, log)
            except HTTPException as exc:
                if payload.workspace_root is not None and exc.status_code == 403:
                    raise error_status(
                        403, "TASK_ROOT_FORBIDDEN", "项目工作区不可用，请检查会话挂载。"
                    ) from exc
                raise
            if payload.workspace_root is not None:
                _check_project_submission(rt, log, root, payload)
            # USER 创建即 ACTIVE；主会话与基线同次写入，不能再单独激活后才返回。
            return _create(payload, str(root))

    def _create(payload: CreateUnifiedTaskRequest, workspace: str) -> dict[str, Any]:
        try:
            task = get_runtime().unified_tasks.create(
                payload.task_id,
                payload.name,
                payload.objective,
                description=payload.description,
                category=payload.category,
                priority=payload.priority,
                round_limit=payload.round_limit,
                operation_mode=payload.operation_mode,
                requirements=payload.requirements,
                constraints=payload.constraints,
                deliverables=payload.deliverables,
                acceptance=payload.conditions,
                authorization_ref=payload.authorization_ref,
                session_id=payload.session_id,
                workspace=workspace,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        except OSError as exc:
            raise error_status(
                503, "TASK_STORE_UNAVAILABLE", "任务保存异常，请核对原编号。"
            ) from exc
        return {"task": task.model_dump(mode="json")}

    @api.patch("/tasks/{task_id}/brief", dependencies=admin_dependencies)
    async def amend_unified_task(
        task_id: str, payload: AmendUnifiedTaskRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.amend_brief(
                task_id,
                objective=payload.objective,
                requirements=payload.requirements,
                constraints=payload.constraints,
                deliverables=payload.deliverables,
                acceptance=payload.conditions,
                expected_revision=payload.expected_revision,
                reason=payload.reason,
                confirm_token=payload.confirm_token,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/brief-change/confirm", dependencies=admin_dependencies)
    async def confirm_unified_task_brief_change(
        task_id: str, payload: BriefChangeDecisionRequest, request: Request
    ) -> dict[str, Any]:
        """FIX-05：用户在界面上确认模型的任务要求变更提案。

        CLOSE-03：请求必须携带**页面展示时**的提案指纹（proposal_hash）；与当前
        存储提案不一致（后台已生成新提案/提案已被处理/基于过期版本）→ 409
        TASK_PROPOSAL_SUPERSEDED / TASK_NO_PROPOSAL，不修改任务要求，前端提示
        刷新。服务层在 amend_brief 内再次绑定校验（并发确认也只会生效一次，
        不会重复提升版本）。确认令牌不出现在请求里，仍由服务层从已存提案取用。
        """
        _require_loopback_client(request)
        service = get_runtime().unified_tasks
        task = service.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        proposal = task.brief_change_proposal
        if not isinstance(proposal, dict) or not proposal:
            raise HTTPException(
                status_code=409,
                detail={"code": "TASK_NO_PROPOSAL", "message": "no pending brief change proposal"},
            )
        if str(proposal.get("proposal_hash") or "") != payload.proposal_hash:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TASK_PROPOSAL_SUPERSEDED",
                    "message": "proposal changed; refresh and review the latest one",
                },
            )
        patch = proposal.get("patch")
        if not isinstance(patch, dict) or not patch:
            raise HTTPException(
                status_code=409,
                detail={"code": "TASK_PROPOSAL_TAMPERED", "message": "proposal has no patch"},
            )
        conditions = (
            [AcceptanceCondition.model_validate(item) for item in patch["acceptance"]]
            if isinstance(patch.get("acceptance"), list)
            else None
        )
        try:
            updated = service.amend_brief(
                task_id,
                objective=patch.get("objective"),
                requirements=patch.get("requirements"),
                constraints=patch.get("constraints"),
                deliverables=patch.get("deliverables"),
                acceptance=conditions,
                confirm_token=str(proposal.get("confirm_token") or ""),
                source_seq=proposal.get("source_event_seq"),
                expected_proposal_hash=payload.proposal_hash,
                reason=(
                    payload.reason or f"confirmed via task center: {proposal.get('reason', '')}"
                )[:200],
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": updated.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/brief-change/reject", dependencies=admin_dependencies)
    async def reject_unified_task_brief_change(
        task_id: str, payload: BriefChangeDecisionRequest, request: Request
    ) -> dict[str, Any]:
        """FIX-05：用户拒绝提案——保留原任务要求，正确结束提案状态。

        CLOSE-03：与确认遵循同一版本一致性规则——携带页面展示的提案指纹，
        与当前存储不一致时 409，不误拒新提案。
        """
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.reject_brief_change(
                task_id,
                actor=TaskActor.USER,
                reason=payload.reason,
                expected_proposal_hash=payload.proposal_hash,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/plan")
    async def set_unified_task_plan(
        task_id: str, payload: UnifiedTaskPlanRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.set_plan(
                task_id, payload.steps, mode=payload.mode, actor=TaskActor.USER
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.get("/tasks/{task_id}/ready")
    async def ready_unified_task_steps(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            steps = get_runtime().unified_tasks.ready_steps(task_id)
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"steps": [step.model_dump(mode="json") for step in steps]}

    @api.post("/tasks/{task_id}/control/{action}")
    async def control_unified_task(
        task_id: str, action: str, payload: UnifiedTaskControlRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        service = get_runtime().unified_tasks
        try:
            if action == "pause":
                task = service.pause(task_id, actor=TaskActor.USER, reason=payload.reason)
            elif action == "resume":
                task = service.resume(task_id, actor=TaskActor.USER)
            elif action == "cancel":
                cancel_reason = (payload.reason or "user cancelled")[:200]
                # B5：统一任务取消走唯一取消链（业务取消 + 审批/grant/token/子代理结算）。
                task, settlement = await cancel_unified_task(
                    get_runtime(), task_id, actor=TaskActor.USER, reason=cancel_reason
                )
            elif action == "archive":
                task = service.archive(task_id, actor=TaskActor.USER)
            else:
                raise HTTPException(status_code=404, detail="unknown task control action")
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        except OSError as exc:
            raise error_status(
                503, "TASK_STORE_UNAVAILABLE", "任务状态保存异常，请重新核对。"
            ) from exc
        response: dict[str, Any] = {"task": task.model_dump(mode="json")}
        if action == "cancel":
            response["cancellation"] = settlement
        return response

    @api.post("/tasks/{task_id}/round-budget", dependencies=admin_dependencies)
    async def extend_task_budget(
        task_id: str, payload: ExtendTaskBudgetRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        rt = get_runtime()
        current = rt.unified_tasks.get(task_id)
        if not current or not task_visible(request, current):
            raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        sid = current.links.primary_session_id
        if sid and (deps.state.lock(sid).locked() or sid in deps.state.runners):
            raise error_status(409, "SESSION_BUSY", "请等正在运行的轮次结束后再追加。")
        try:
            task = rt.unified_tasks.extend_round_budget(
                task_id,
                actor=TaskActor.USER,
                additional=payload.additional_rounds,
                expected_revision=payload.expected_revision,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        except OSError as exc:
            raise error_status(503, "TASK_STORE_UNAVAILABLE", "追加结果不明，请核对轮数。") from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/autonomy")
    async def set_unified_task_autonomy(
        task_id: str, payload: UnifiedTaskAutonomyRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.set_autonomy(
                task_id,
                enabled=payload.enabled,
                direction=payload.direction,
                max_rounds=payload.max_rounds,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/verify", dependencies=admin_dependencies)
    async def verify_unified_task(
        task_id: str, payload: UnifiedTaskVerifyRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        verification = TaskVerification(
            verified=payload.verified,
            reason=payload.reason,
            evidence=tuple(payload.evidence),
            source=TaskActor.USER,
        )
        rt = get_runtime()
        try:
            # 统一终态链：业务核验落盘 + 同步授权登记 + 权限结算 + 通知回写（幂等）。
            report = await finalize_task_terminal(rt, task_id, verification, actor=TaskActor.USER)
            if not report.ran:
                raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
            task = rt.unified_tasks.get(task_id)
            if task is None:
                raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/reverify", dependencies=admin_dependencies)
    async def reverify_unified_task(
        task_id: str, payload: UnifiedTaskReverifyRequest, request: Request
    ) -> dict[str, Any]:
        """B3/D1：对统一任务重跑权威验收器（SYSTEM 来源），不写人工 verified 结论。

        复用 `evaluate_task_verification`（`allow_commands=False` 保持命令型验收
        权限限制、基线/新鲜度以任务工作区与任务对象为准）：
        - 无有效验收依据 / 条件未满足 → `verified=False`，不得标 COMPLETED；
        - 通过 → 由 SYSTEM 记录核验结论并按既有终态链完成；
        - 已核验完成的重复点击幂等返回，不重复触发终态副作用。
        """
        _require_loopback_client(request)
        rt = get_runtime()
        service = rt.unified_tasks
        try:
            task = service.get(task_id)
            if task is None:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
            status = str(getattr(task.status, "value", task.status))
            if status in ("cancelled", "archived"):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "TASK_CONFLICT",
                        "message": f"task {task_id!r} is {status}; cannot reverify",
                    },
                )
            existing = getattr(task, "verification", None)
            if status == "completed" and bool(getattr(existing, "verified", False)):
                # 重复点击：结论与状态未变，不重复通知/修订号自增。
                return {"task": task.model_dump(mode="json")}
            workspace: Path | None = None
            raw_workspace = getattr(getattr(task, "links", None), "workspace", None)
            if raw_workspace:
                workspace = Path(raw_workspace)
            primary = getattr(getattr(task, "links", None), "primary_session_id", None)
            if workspace is None and primary:
                # R3-1：任务有主会话时，工作区只能来自该会话自身记录。原会话打开失败
                # （或会话没有记录 cwd）意味着任务工作区无法确定——不得退回无关的默认
                # 工作区去做文件验收，否则可能用另一个项目的文件把任务误判为通过。
                try:
                    log = await deps.open_session(rt, primary)
                except Exception as exc:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "TASK_WORKSPACE_UNRESOLVED",
                            "message": (
                                f"cannot determine workspace for task {task_id!r}: "
                                f"session {primary!r} failed to open ({exc}); refusing to "
                                "verify against the default workspace"
                            ),
                        },
                    ) from exc
                cwd = getattr(getattr(log, "meta", None), "cwd", None)
                if not cwd:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "TASK_WORKSPACE_UNRESOLVED",
                            "message": (
                                f"cannot determine workspace for task {task_id!r}: "
                                f"session {primary!r} has no recorded workspace; refusing "
                                "to verify against the default workspace"
                            ),
                        },
                    )
                workspace = Path(cwd)
            if workspace is None:
                # 无工作区绑定且无主会话的兼容任务（旧调用方未绑定会话）：保留既有
                # 默认工作区回退，不影响未关联会话的任务核验语义。
                fallback = getattr(getattr(rt, "settings", None), "workspace", None)
                if fallback:
                    workspace = Path(fallback)
            if workspace is None or not resource_root_allowed(rt, workspace, primary):
                raise HTTPException(
                    409,
                    detail={
                        "code": "TASK_WORKSPACE_UNRESOLVED",
                        "message": "无法确认任务工作区或工作树归属，请检查挂载。",
                    },
                )
            verification = service.evaluate_task_verification(
                task_id, workspace=workspace, actor=TaskActor.SYSTEM
            )
            # 通过/未通过都走统一终态链（未通过只记录核验结论，不标完成）。
            report = await finalize_task_terminal(rt, task_id, verification, actor=TaskActor.SYSTEM)
            if not report.ran:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
            task = service.get(task_id)
            if task is None:
                raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}
