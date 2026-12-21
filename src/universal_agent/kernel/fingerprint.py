"""标识串的规范化：把"同一个东西"压成"同一个字符串"。

## 为什么落在 kernel

两个互不相识的模块要回答同一个问题——"这是不是同一个调用/同一个坑"：

- `agent/runtime/agent_loop/drift.py`：这一步是不是在原地打转；
- `agent/context/experience/signals.py`：这个坑是不是踩过。

一个在第 6 层、一个在第 5 层，谁也不能 import 谁；把规则放在 kernel 是唯一既能让
两边共用一份实现、又不制造依赖的位置。**两套口径是这里最贵的一种错**：同一次失败
在漂移里算"重复"、在经验里算"没重复"，事后没有人能解释为什么。

kernel 本来"不认识工具"，这里也确实不认识：`call_identity` 只收一个名字和一段任意
JSON，名字是不是工具名它不关心。

## 三条规则

1. **参数用 canonical JSON**。键序不同、空格不同算同一次。否则同一份参数因序列化
   顺序不同就会被当成两次不同的调用。
2. **错误正文抹掉数字**。`line 42` / `line 43` 是同一类错；不抹的话"同一类失败"
   永远凑不满任何阈值。
3. **只保留前 160 字符**。错误尾巴往往是变化的路径与堆栈，留着它只会让同一类错
   分裂成一堆只差几个字符的指纹。

## 两个键，不是一套

- `call_identity`：工具名 + 实际执行参数。回答"这是不是同一个动作"。
- `failure_key`：调用身份 + error code + 归一化错误头。回答"这是不是同一个坑"。

两者不能混用：**成功那一次没有 error code**，拿 `failure_key` 去找它的成功配对
永远找不到；反过来，同名工具参数不同是常态，只有"同一动作 + 同一错误"才配叫
同一个坑。
"""

from __future__ import annotations

import hashlib
import json
import re

# 错误头保留多少字符。160 是 drift 用了很久的值，改了它等于改了"什么算同一类错"，
# 所以它跟着规则一起搬过来，不另设一个。
ERROR_HEAD_CHARS = 160

# 拼接分隔符用不可打印的 US（unit separator）。参数是 JSON，可以含 `|` `:` 这类
# 可打印字符——用它们做分隔符，`{"a":"b|c"}` 与 `{"a":"b","c":""}` 会撞成同一串。
_SEP = "\x1f"

_DIGITS = re.compile(r"\d+")
_SPACES = re.compile(r"\s+")


def canonical_json(value: object) -> str:
    """稳定的 JSON 表示。序列化不了的对象退到 `repr`，而不是抛异常。

    宁可给出一个"不完美但确定"的字符串：调用方是日志与阈值，它们崩溃的代价
    远大于偶尔把两个怪对象判成同一个。
    """
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


def error_head(text: str, *, limit: int = ERROR_HEAD_CHARS) -> str:
    """错误正文的归一化：数字抹平、空白折叠、截断。"""
    collapsed = _SPACES.sub(" ", _DIGITS.sub("#", text)).strip()
    return collapsed[:limit]


def call_identity(name: str, arguments: object) -> str:
    """调用身份：工具名 + 实际执行参数的 canonical JSON。

    "实际执行"是重点——`tools/pre-execute` 可能改写参数，用改写前的那份，
    会把"沙箱把它挪进了 jail"和"模型本来就这么写"判成同一个动作。
    """
    return f"{name}{_SEP}{canonical_json(arguments)}"


def failure_key(name: str, arguments: object, *, code: str | None, message: str) -> str:
    """失败指纹：调用身份 + 错误码 + 归一化错误头。"""
    return f"{call_identity(name, arguments)}{_SEP}{code or ''}{_SEP}{error_head(message)}"


def short_id(fingerprint: str) -> str:
    """12 位稳定短 ID。

    完整指纹里带着整段参数 JSON，塞进日志、事件或集合键都嫌长。短 ID 让
    "这条经验是哪次信号来的"能被写下来，而又不必把参数重复一遍。
    """
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]


__all__ = [
    "ERROR_HEAD_CHARS",
    "call_identity",
    "canonical_json",
    "error_head",
    "failure_key",
    "short_id",
]
