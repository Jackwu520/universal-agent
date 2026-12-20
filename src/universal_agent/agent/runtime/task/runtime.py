"""统一任务与现有 Agent Loop 的单向接线。

两个小适配器，不新建循环：

- `UnifiedTaskSource` 复用现有 ContextSource 与预算，把当前任务目标、可执行步骤与阻塞
  原因按需注入 prompt，模型不用先查一堆管理接口；
- `UnifiedTaskProgressHook` 订阅既有 `EVENT_TOOL_FINISH`，用工作区里的实际证据推进
  计划步骤。工具成功本身不算完成，只有 `PlanStep.evidence` 通过才算。
"""

from __future__ import annotations

from pathlib import Path

from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock
from universal_agent.agent.runtime.state.events import ToolFinished
from universal_agent.agent.runtime.task.service import UnifiedTaskService

_MAX_TASK_BLOCK = 900


class UnifiedTaskSource(ContextSource):
    """当前任务状态：只在有活动统一任务时贡献一小段文本。"""

    name = "task"

    def __init__(self, service: UnifiedTaskService, session_id: str, workspace: Path) -> None:
        self._service = service
        self._session_id = session_id
        self._workspace = workspace

    def contribute(self) -> SourceBlock | None:
        task = self._service.current_for_session(self._session_id)
        if task is None:
            return None
        lines = [
            f"当前任务 {task.id}（{task.status.value}，进度 {task.progress:.0%}）",
            f"目标：{task.brief.objective}",
        ]
        ready = self._service.ready_steps(task.id)
        if ready:
            steps = "、".join(f"{step.id}: {step.title}" for step in ready)
            lines.append(f"可执行步骤：{steps}")
            # TASK-03/06：程序负责依赖与资源冲突检查，把"可并行批次"作为事实补给模型，
            # 由模型决定执行方式（不擅自把节点转成子代理、不替模型规划）。
            # resource 相同的节点被分到不同批次，同批可安全并行推进。
            if len(ready) > 1:
                batches = self._service.parallel_ready_steps(task.id)
                if len(batches) > 1:
                    batch_text = "；".join(
                        "、".join(step.id for step in batch) for batch in batches
                    )
                    lines.append(f"可并行批次（resource 冲突已分开）：{batch_text}")
        elif task.failures:
            lines.append(f"阻塞原因：{task.failures[-1]}")
        # TASK-06：已获得的关键结果与依赖阻塞原因，避免主/子代理重复调查。
        running = [
            step for step in task.plan.steps if step.status.value == "running" and step.session_id
        ]
        if running:
            detail = "、".join(f"{step.id}(子会话 {step.session_id})" for step in running[:5])
            lines.append(f"正在执行：{detail}")
        if task.stage_results:
            # 下游节点需要拿到前置节点/子代理的结论，不能要求模型为每个依赖反复 list/get。
            recent = "；".join(task.stage_results[-3:])
            lines.append(f"近期步骤结果：{recent}")
        if task.plan.invalidated:
            lines.append(f"计划已失效：{task.plan.invalidated_reason}")
        return SourceBlock(title="当前任务状态", body="\n".join(lines)[:_MAX_TASK_BLOCK])


class UnifiedTaskProgressHook:
    """订阅工具完成事件，用实际证据推进步骤；不改变工具权限与完成核验边界。"""

    def __init__(self, service: UnifiedTaskService, session_id: str, workspace: Path) -> None:
        self._service = service
        self._session_id = session_id
        self._workspace = workspace

    async def handle(self, payload: object) -> None:
        if not isinstance(payload, ToolFinished):
            return
        task = self._service.current_for_session(self._session_id)
        if task is None or task.status.value in ("completed", "cancelled", "archived"):
            return
        self._service.advance_from_evidence(task.id, workspace=self._workspace)
