"""动作级归因：每次工具调用产出一条可检索的结构化记录。

## 边界（很重要）

本模块**只记录，不判定**。

- 「这次动作算不算成功」仍由 `verify.py` 给（`Verdict` 的 status/verification/evidence）。
- 「异常属于哪一类」仍由 `adb.py` 在抛出点给（`MobileError.status`）。
- 本模块做的事只有一件：把上面两边**已有的**信号，加上工具名、入参、耗时，
  聚成一条能回答「刚才那步为什么失败」的记录。

因此它不会、也不该改变任何判定结果。删掉本模块，工具行为必须完全不变。

## 失败分类

P6 定义了六类。实测发现六类**覆盖不全**：坐标越界、按键不支持、包不存在、
启动被系统拒绝这些属于「参数或环境校验失败」，硬塞进 `action_no_effect` 会把
「参数给错了」说成「操作没生效」，直接把模型的下一步决策带偏。
所以另加 `unclassified` 兜底，并保留 `detail` 原文供人判断。
这是如实呈现，不是给六类打补丁。
"""

from __future__ import annotations

import dataclasses
import enum
import functools
import logging
import time
from typing import Any

from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolDefinition,
    ToolOutcome,
)

logger = logging.getLogger(__name__)

# 入参里最长的字符串保留多少字符。`mobile_input_text` 的文本最多 200 字，
# 但日志里留全文没有价值，反而会把一行日志撑爆。
_ARG_TEXT_CLIP = 80


class FailureKind(enum.StrEnum):
    """P6 的六类失败 + 一个如实兜底。"""

    DEVICE_UNAVAILABLE = "device_unavailable"
    ACTION_NO_EFFECT = "action_no_effect"
    LOCATE_MISS = "locate_miss"
    MODEL_OUTPUT_INVALID = "model_output_invalid"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    # 不在 P6 六类内，见模块注释。
    UNCLASSIFIED = "unclassified"


def _as_text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _snapshot_fields(outcome: ToolOutcome) -> tuple[str | None, str | None]:
    """取出 `ActionSnapshot` 里的 (verification, evidence)。

    `value` 可能是 pydantic 实例、也可能是已经 dump 成 dict 的形式
    （取决于 `output_model` 校验路径），两种都要兼容。
    """
    value = outcome.value
    if value is None:
        return None, None
    if isinstance(value, dict):
        return _as_text(value.get("verification")), _as_text(value.get("evidence"))
    verification = getattr(value, "verification", None)
    evidence = getattr(value, "evidence", None)
    return (
        str(verification) if verification is not None else None,
        str(evidence) if evidence is not None else None,
    )


def _locate_failure(outcome: ToolOutcome) -> FailureKind | None:
    """定位器的失败从 `value` 的结构里认，不靠文本。

    定位器是只读工具，没有 `ActionResult`，所以上面那套按 status 分类的路走不通；
    但它的结论本身是结构化的（`found` / `parse_error` / `confidence`），照着认即可。
    """
    value = outcome.value
    if not isinstance(value, dict) or "found" not in value:
        return None
    if value.get("parse_error"):
        return FailureKind.MODEL_OUTPUT_INVALID
    if value.get("found") is False or value.get("confidence") == "mismatch":
        return FailureKind.LOCATE_MISS
    return None


def classify(outcome: ToolOutcome) -> FailureKind | None:
    """把一次调用结果归到一类。成功返回 `None`。

    只看结构信号，**不做文本匹配**：文本会随文案调整而失效，
    而 `ActionStatus` / `verification` 是契约的一部分。
    """
    if not outcome.is_error:
        return None

    located = _locate_failure(outcome)
    if located is not None:
        return located

    action = outcome.action
    if action is None:
        # 有错但没有动作结论：只可能是采集/探活阶段就失败了，
        # 但那是哪一类测不出来，不猜。
        return FailureKind.UNCLASSIFIED

    status = action.status
    if status is ActionStatus.SUCCEEDED:
        # is_error 为真但结论是成功，属于实现矛盾。记为未分类，让它显形。
        return FailureKind.UNCLASSIFIED
    verification, _ = _snapshot_fields(outcome)
    if verification == "permission_denied":
        # T2 的拒绝落在 FAILED 上（命令没被接受，重发同样的调用没用），从 status
        # 上推不出"这是被拦下的"。靠这个契约字段认——它与 `no_effect` 一样是枚举。
        return FailureKind.PERMISSION_DENIED
    if status is ActionStatus.UNREACHABLE:
        return FailureKind.DEVICE_UNAVAILABLE
    if status is ActionStatus.TIMEOUT:
        return FailureKind.TIMEOUT
    if status is ActionStatus.MISMATCH:
        # 只有明确测到「控件的确没响」才算 action_no_effect。
        # unexpected_screen 之类是「走到了别的地方」，语义不同，不合并。
        if verification == "no_effect":
            return FailureKind.ACTION_NO_EFFECT
        return FailureKind.UNCLASSIFIED
    # FAILED：参数校验、包不存在、启动被拒等，无法从结构上再细分。
    return FailureKind.UNCLASSIFIED


def _clip(text: str) -> str:
    return text if len(text) <= _ARG_TEXT_CLIP else text[: _ARG_TEXT_CLIP - 1] + "…"


def summarize_args(args: Any) -> dict[str, Any]:
    """把入参压成可入日志的 dict。不含 None，长文本截断。"""
    if args is None:
        return {}
    if isinstance(args, dict):
        raw: dict[str, Any] = dict(args)
    elif hasattr(args, "model_dump"):
        try:
            raw = args.model_dump(mode="json", exclude_none=True)
        except Exception:  # pragma: no cover - 入参模型不该在这里出错
            return {}
    else:
        return {}
    return {k: (_clip(v) if isinstance(v, str) else v) for k, v in raw.items() if v is not None}


def _context_fields(outcome: ToolOutcome) -> dict[str, Any]:
    """从结构化 `value` 里捞出「当时看到的是什么」。

    观察类工具（observe / screenshot）没有动作结论，`action` 是空的，
    但恰恰是它们最需要留下"看到了哪一屏"。这里只记**引用**，不记内容：
    节点数 + 前台组件 + 截图指纹，足够回溯，又不会把整棵树塞进日志。
    """
    value = outcome.value
    if not isinstance(value, dict):
        return {}

    fields: dict[str, Any] = {}
    foreground = value.get("foreground")
    if isinstance(foreground, dict) and foreground.get("component"):
        fields["foreground"] = foreground["component"]
    nodes = value.get("nodes")
    if isinstance(nodes, list):
        fields["nodes"] = len(nodes)
    sha = value.get("sha256")
    if isinstance(sha, str) and sha:
        fields["artifact"] = {"path": value.get("path"), "sha256": sha[:16]}
    return fields


def record(
    *,
    tool: str,
    args: Any,
    outcome: ToolOutcome,
    duration_ms: int,
    failure: FailureKind | None = None,
) -> dict[str, Any]:
    """产出一条归因记录并落到结构化日志。返回记录本身，便于测试断言。

    `failure` 用于**哪个模块知道得更清楚**的情况，显式值优先：
    - T2 的敏感页拦截知道自己是 `permission_denied`；
    - T3 的定位器知道自己没命中（`locate_miss`）；
    - 上游解析失败知道自己是 `model_output_invalid`。
    这三类从 `ActionStatus` 结构上推不出来，只能由产生方直接标注。
    """
    verification, evidence = _snapshot_fields(outcome)
    kind = failure if failure is not None else classify(outcome)
    action = outcome.action

    fields: dict[str, Any] = {
        "kind": "mobile_attribution",
        "target": action.target if action is not None else None,
        "args": summarize_args(args),
        "status": str(action.status) if action is not None else None,
        "verification": verification,
        "evidence": evidence,
        "failure": str(kind) if kind is not None else None,
        "ok": not outcome.is_error,
        "duration_ms": duration_ms,
        "detail": action.detail if action is not None else None,
    }
    fields.update(_context_fields(outcome))
    # `tool` 是 JsonFormatter 的白名单字段，放 extra 顶层就能自动进 payload。
    logger.info("mobile action", extra={"tool": tool, "extra_fields": fields})
    return {"tool": tool, **fields}


def instrument(tool: ToolDefinition) -> ToolDefinition:
    """给工具的 handler 套上计时与归因记录。

    只包一层，**不改 handler 内部任何逻辑**。handler 抛出的未捕获异常
    原样向上抛，只额外留一条痕迹——吞异常会改变调用方的行为。
    """
    raw = tool.handler

    @functools.wraps(raw)
    async def wrapped(ctx: Any, args: Any) -> ToolOutcome:
        started = time.perf_counter()
        try:
            outcome = await raw(ctx, args)
        except Exception:
            elapsed = int((time.perf_counter() - started) * 1000)
            logger.exception(
                "mobile action raised",
                extra={
                    "tool": tool.name,
                    "extra_fields": {
                        "kind": "mobile_attribution",
                        "raised": True,
                        "args": summarize_args(args),
                        "duration_ms": elapsed,
                    },
                },
            )
            raise
        record(
            tool=tool.name,
            args=args,
            outcome=outcome,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        return outcome

    return dataclasses.replace(tool, handler=wrapped)


__all__ = [
    "FailureKind",
    "classify",
    "instrument",
    "record",
    "summarize_args",
]
