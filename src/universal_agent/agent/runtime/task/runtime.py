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
        elif task.failures:
            lines.append(f"阻塞原因：{task.failures[-1]}")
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
