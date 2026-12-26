"""敏感字段识别与基础脱敏树遍历（R11 归并）。

安全审计、前端展示、LLM 请求追踪三处共用同一份敏感键判定与递归规则；
占位符、深度/长度裁剪与特殊值（如 data: URL）转换保留各自输出策略。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

# 键名包含以下任一子串即视为敏感（豁免键见 `_SENSITIVE_SAFE`）。
_SENSITIVE_HINTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "cookie",
    "private_key",
    "session_header",
    "card_number",
    "iban",
    "payment",
)
_SENSITIVE_EXACT = frozenset(
    {
        "key",
        "access_key",
        "accesskey",
        "secret_key",
        "secretkey",
        "auth",
        "bearer",
        "pass",
        "pwd",
    }
)
# 含 "token" 字样但并非凭据的计数/配置参数：不脱敏。
_SENSITIVE_SAFE = frozenset(
    {
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "input_tokens",
        "output_tokens",
        "tokens",
        "safety_margin_tokens",
        "conservative_window_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "estimated_input_tokens",
        "message_tokens",
        "last_prompt_tokens",
        "tokens_estimate",
    }
)


def is_sensitive_key(key: str) -> bool:
    """敏感键判定：去空白+小写；豁免计数键优先，再匹配精确名与敏感子串。"""
    lowered = key.strip().lower()
    if lowered in _SENSITIVE_SAFE:
        return False
    if lowered in _SENSITIVE_EXACT:
        return True
    return any(hint in lowered for hint in _SENSITIVE_HINTS)


def redact_tree(
    value: Any,
    *,
    placeholder: str,
    max_depth: int | None = None,
    depth_marker: str = "…",
    leaf_transform: Callable[[Any], Any] | None = None,
) -> Any:
    """递归脱敏：命中的键值替换为 `placeholder`，列表/元组转为列表。

    可选 `max_depth` 超限返回 `depth_marker`；非容器叶子交给 `leaf_transform`
    做调用方特有处理（例如截断长字符串或把 data: URL 转成引用）。
    """
    return _redact_node(
        value,
        placeholder=placeholder,
        max_depth=max_depth,
        depth_marker=depth_marker,
        leaf_transform=leaf_transform,
        depth=0,
    )


def _redact_node(
    value: Any,
    *,
    placeholder: str,
    max_depth: int | None,
    depth_marker: str,
    leaf_transform: Callable[[Any], Any] | None,
    depth: int,
) -> Any:
    if max_depth is not None and depth > max_depth:
        return depth_marker
    if isinstance(value, Mapping):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            text_key = str(key)
            if is_sensitive_key(text_key):
                result[text_key] = placeholder
            else:
                result[text_key] = _redact_node(
                    item,
                    placeholder=placeholder,
                    max_depth=max_depth,
                    depth_marker=depth_marker,
                    leaf_transform=leaf_transform,
                    depth=depth + 1,
                )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _redact_node(
                item,
                placeholder=placeholder,
                max_depth=max_depth,
                depth_marker=depth_marker,
                leaf_transform=leaf_transform,
                depth=depth + 1,
            )
            for item in value
        ]
    return leaf_transform(value) if leaf_transform is not None else value


__all__ = ["is_sensitive_key", "redact_tree"]
