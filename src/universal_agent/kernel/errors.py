"""统一错误族。

三条规则，任何新代码都必须遵守：

1. **错误码是闭集。** 新增码要同步改 `DECISIONS.md`，否则下游（UI / 恢复逻辑 / 重试策略）
   无法穷举。这里只登记已经真实产生的码，不预先囤积。
2. **异常必须可序列化。** `to_json()` 的结果要能直接写进 session 日志与 API 响应；
   写不进去的错误等于丢了归因。
3. **取消不是错误。** 取消走 `kernel.cancel.Cancelled`（BaseException 子类），
   这样 `except Exception` 不会把它当普通失败吞掉。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """错误码闭集。命名规则：`领域_具体原因`，全大写。"""

    # —— 配置 ——
    CONFIG_INVALID = "CONFIG_INVALID"

    # —— LLM ——
    LLM_HTTP_ERROR = "LLM_HTTP_ERROR"
    LLM_TIMEOUT = "LLM_TIMEOUT"
    LLM_RATE_LIMITED = "LLM_RATE_LIMITED"
    LLM_AUTH = "LLM_AUTH"
    LLM_BAD_RESPONSE = "LLM_BAD_RESPONSE"
    # 图片/视频工具调用时才发现当前模型没有对应的输入模态：不是参数错，
    # 重试同一调用不会成功，必须换模型或打开档案里的图片输入开关。
    LLM_NO_IMAGE_INPUT = "LLM_NO_IMAGE_INPUT"

    # —— Session ——
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_CORRUPT = "SESSION_CORRUPT"
    SESSION_SEQ_GAP = "SESSION_SEQ_GAP"

    # —— 上下文压缩 ——
    COMPACT_FAILED = "COMPACT_FAILED"
    # 步数/预算耗尽：不是 UNKNOWN，明确告诉调用方"这轮是被闸门挡住而非模型答完"。
    TURN_STEP_BUDGET_EXHAUSTED = "TURN_STEP_BUDGET_EXHAUSTED"
    # 请求本身没写错，只是装不下。与 `LLM_HTTP_ERROR` 分开是因为它的下一步是
    # "压缩后再发一次"而不是"放弃这一轮"；合成一个码，`_drive` 就只能整轮失败。
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"

    # —— 目标 ——
    # `GOAL_STALE` 单独一类：它不是"参数写错了"，而是"你手里的视图过期了"，
    # 两者的下一步不同（一个要改参数，一个要重新读），合成一个码模型就会一直重试。
    GOAL_INVALID = "GOAL_INVALID"
    GOAL_STALE = "GOAL_STALE"

    # —— Tool Runtime ——
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    TOOL_INVALID_ARGUMENTS = "TOOL_INVALID_ARGUMENTS"
    TOOL_DENIED = "TOOL_DENIED"
    TOOL_BLOCKED = "TOOL_BLOCKED"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    TOOL_FAILED = "TOOL_FAILED"

    # —— 执行环境 ——
    EXEC_FAILED = "EXEC_FAILED"
    EXEC_PATH_ESCAPE = "EXEC_PATH_ESCAPE"

    # —— 文件写入守卫（read-before-edit）——
    # 与 TOOL_FAILED 分开：两者下一步都是"先读文件"，但一个是"从没读过"（FS_NOT_OBSERVED），
    # 一个是"读过但文件在阅读后被改过"（FS_STALE_VERSION），归因不同不能混成一个码。
    FS_NOT_OBSERVED = "FS_NOT_OBSERVED"
    FS_STALE_VERSION = "FS_STALE_VERSION"

    # —— 媒体（read_image / read_video）——
    # 文件存在且路径合法，但不是可用的媒体：格式不支持、空文件、超过大小上限，
    # 或视频读不出时长/抽不出任何帧。
    # 与 TOOL_INVALID_ARGUMENTS 分开：参数没写错，重试同一参数也不会变，只能换文件。
    MEDIA_UNSUPPORTED = "MEDIA_UNSUPPORTED"

    # —— 扩展（MCP / Skill / Connector）——
    MCP_ERROR = "MCP_ERROR"
    MCP_TIMEOUT = "MCP_TIMEOUT"
    SKILL_INVALID = "SKILL_INVALID"
    CONNECTOR_ERROR = "CONNECTOR_ERROR"

    # —— Agent Loop ——
    # `turn-stopping` 策略主动结束 turn。它不是"出错了"，也不是"预算用尽"，
    # 而是"有人按规则叫停"——三种归因的下一步动作不同（改策略 / 加预算 / 查故障），
    # 压成 `UNKNOWN` 就只能靠 message 文本猜。
    TURN_STOPPED = "TURN_STOPPED"
    # **只用于整轮总时限**。单次请求慢仍然是 `LLM_TIMEOUT`：两者的下一步不同
    # （一个是"这一轮干的活太多"，一个是"网关卡了"），压成一个码就分不出来。
    TURN_TIMEOUT = "TURN_TIMEOUT"

    # —— 兜底：只用于"未预期的异常"包装，不允许主动 raise ——
    UNKNOWN = "UNKNOWN"


class AgentError(Exception):
    """所有可归因错误的基类。

    `retryable` 是给重试策略看的，不是给用户看的：它表示"同一请求原样重发可能成功"，
    因此参数非法（INVALID_ARGUMENTS）永远是 False，而 429/5xx 是 True。
    """

    code: ErrorCode = ErrorCode.UNKNOWN
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = retryable
        self.details: dict[str, Any] = details or {}
        if cause is not None:
            self.__cause__ = cause

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            payload["details"] = self.details
        return payload

    def __repr__(self) -> str:  # pragma: no cover - 只用于调试输出
        return f"{type(self).__name__}(code={self.code}, message={self.message!r})"


class ConfigError(AgentError):
    code = ErrorCode.CONFIG_INVALID


class LlmError(AgentError):
    """LLM 层错误。

    注意：HTTP 状态码放 `details["status"]`，不放异常属性——异常会被序列化进事件，
    扁平属性容易在重构中改名，details 是显式契约。
    """

    code = ErrorCode.LLM_HTTP_ERROR


class SessionError(AgentError):
    code = ErrorCode.SESSION_CORRUPT


def as_agent_error(exc: BaseException) -> AgentError:
    """把任意异常包装成 AgentError，保留原始异常为 `__cause__`。"""
    if isinstance(exc, AgentError):
        return exc
    return AgentError(f"{type(exc).__name__}: {exc}", cause=exc)
