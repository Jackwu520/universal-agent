"""一次工具调用的执行阶段（副作用是否可能已经发生）。

为什么要把"调用失败"拆成四态，而不是只看错误码：

- 错误码描述**为什么失败**（`TOOL_FAILED` / `TOOL_DENIED` / 钩子自定义码）；
- 执行阶段描述**副作用有没有可能已经发生**——这是重放守卫、完成核验与保守重试
  真正需要的判据。

四态：

- `NOT_EXECUTED`：工具没被 dispatch（无此工具、参数非法、策略/审批拒绝、前置钩子拦下）。
  没有副作用，可以安全重试；但它**不能**证明旧的那次未知调用已经结束。
- `EXECUTED`：工具已 dispatch 并返回了明确结果（成功，或工具自己报告的失败，如 shell 非零退出）。
  结果已知，可以解除同签名的历史未知。
- `PARTIAL`：工具已 dispatch，但在拿到结果前被异常/超时打断。可能已经产生部分副作用，
  保守处理：不视为"可以安全重试"。
- `UNKNOWN`：进程在 dispatch 之后、结果落盘之前退出，由崩溃修复补写。结果未知，必须核实。

放在 kernel：executor（extensions）要写它、session（events/log/repair）要读它，
两边唯一的共同下层就是 kernel。
"""

from __future__ import annotations

from enum import StrEnum


class ToolExecution(StrEnum):
    NOT_EXECUTED = "not_executed"
    EXECUTED = "executed"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


__all__ = ["ToolExecution"]
