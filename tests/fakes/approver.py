"""测试用审批替身。

`home_lock_unlock` 这类 `always_confirm` 工具没有审批人就执行不了
（`TOOL_DENIED: ... no approver is configured`）。仿真闭环测试关心的是
工具与设备的真实行为，不关心审批 UI，所以给一个永远批准的替身。
"""

from __future__ import annotations

from universal_agent.security.permission import ApprovalOutcome, ApprovalRequest


class AutoApprover:
    """永远批准的 `Approver` 替身；记录收到的请求，供用例按需断言。"""

    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=True)
