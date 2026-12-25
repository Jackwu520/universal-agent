"""受限环境变量存储：只保存名称 / 描述 / 值，模型只能看名称、描述与是否已填值。

- 文件落在 `<data_dir>/env_vars.json`，POSIX 上权限收紧为 0600；写入走临时文件 +
  原子替换，避免并发写半截文件。
- 值不进入日志、不进工具结果、不自动注入 shell（模型经 shell 读到值会破坏
  「模型永不见值」约定）；只有本模块的 `get_value` 供宿主内部使用。
- 名称必须匹配 `^[A-Za-z_][A-Za-z0-9_]*$`（≤ 64 字符），描述必填（≤ 200 字符），
  值 ≤ 8192 字符。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.types import JsonValue

ENV_STORE_FILE_NAME = "env_vars.json"
ENV_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"
_NAME_RE = re.compile(ENV_NAME_PATTERN)
MAX_NAME_CHARS = 64
MAX_DESCRIPTION_CHARS = 200
MAX_VALUE_CHARS = 8192
_STORE_VERSION = 1


class EnvVarError(Exception):
    """环境变量存储错误（含可归因错误码）。"""

    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.TOOL_FAILED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class EnvVarInvalid(EnvVarError):
    """名称 / 描述 / 值不合法。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.TOOL_INVALID_ARGUMENTS)


class EnvVarExists(EnvVarError):
    """同名环境变量已存在。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.TOOL_INVALID_ARGUMENTS)


class EnvVarNotFound(EnvVarError):
    """环境变量不存在。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.TOOL_NOT_FOUND)


@dataclass(slots=True)
class EnvVarRecord:
    """一条环境变量登记记录（值仅在存储内部与 `get_value` 可见）。"""

    name: str
    description: str
    value: str = ""
    created_at: str = ""
    updated_at: str = ""

    def public(self) -> dict[str, JsonValue]:
        """模型 / API 列表可见的公开视图：永远不含 value。"""
        return {
            "name": self.name,
            "description": self.description,
            "has_value": bool(self.value),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise EnvVarInvalid("环境变量名必须是字符串。")
    cleaned = name.strip()
    if not cleaned:
        raise EnvVarInvalid("环境变量名不能为空。")
    if len(cleaned) > MAX_NAME_CHARS:
        raise EnvVarInvalid(f"环境变量名过长（最多 {MAX_NAME_CHARS} 字符）。")
    if not _NAME_RE.match(cleaned):
        raise EnvVarInvalid(
            "环境变量名只能由字母、数字、下划线组成，且以字母或下划线开头"
            f"（如 OPENAI_API_KEY）；收到：{cleaned!r}。"
        )
    return cleaned


def _validate_description(description: str) -> str:
    if not isinstance(description, str):
        raise EnvVarInvalid("环境变量描述必须是字符串。")
    cleaned = description.strip()
    if not cleaned:
        raise EnvVarInvalid("环境变量描述不能为空（说明它存什么、怎么用，不要写值）。")
    if len(cleaned) > MAX_DESCRIPTION_CHARS:
        raise EnvVarInvalid(f"环境变量描述过长（最多 {MAX_DESCRIPTION_CHARS} 字符）。")
    return cleaned


def _validate_value(value: str) -> str:
    if not isinstance(value, str):
        raise EnvVarInvalid("环境变量的值必须是字符串。")
    if not value:
        raise EnvVarInvalid("环境变量的值不能为空。")
    if len(value) > MAX_VALUE_CHARS:
        raise EnvVarInvalid(f"环境变量的值过长（最多 {MAX_VALUE_CHARS} 字符）。")
    return value


class EnvVarStore:
    """单文件环境变量登记存储（进程内共享一个实例，由 Runtime 持有）。"""

    def __init__(self, data_dir: str | Path, *, clock: Clock | None = None) -> None:
        self._dir = Path(data_dir)
        self._path = self._dir / ENV_STORE_FILE_NAME
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._lock = threading.RLock()
        self._vars: dict[str, EnvVarRecord] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    # —— 读写 ——

    def list_public(self) -> list[dict[str, JsonValue]]:
        """按名称排序列出公开视图（名称 / 描述 / 是否已填值 / 时间）。"""
        with self._lock:
            return [self._vars[name].public() for name in sorted(self._vars)]

    def create(self, name: str, description: str) -> dict[str, JsonValue]:
        """登记一个新变量（只收名称 + 描述，初始未填值）。"""
        cleaned_name = _validate_name(name)
        cleaned_desc = _validate_description(description)
        with self._lock:
            if cleaned_name in self._vars:
                raise EnvVarExists(f"环境变量 {cleaned_name} 已存在（值可在设置或 API 中修改）。")
            now = self._now()
            record = EnvVarRecord(
                name=cleaned_name,
                description=cleaned_desc,
                value="",
                created_at=now,
                updated_at=now,
            )
            self._vars[cleaned_name] = record
            self._write()
            return record.public()

    def set_value(self, name: str, value: str) -> dict[str, JsonValue]:
        """写入/覆盖值；返回值只含公开视图，绝不回显值本身。"""
        cleaned_name = _validate_name(name)
        cleaned_value = _validate_value(value)
        with self._lock:
            record = self._vars.get(cleaned_name)
            if record is None:
                raise EnvVarNotFound(
                    f"环境变量 {cleaned_name} 不存在；请先用 env_create 或在设置中创建它。"
                )
            record.value = cleaned_value
            record.updated_at = self._now()
            self._write()
            return record.public()

    def delete(self, name: str) -> bool:
        """删除登记（连同值）；不存在返回 False。"""
        cleaned_name = _validate_name(name)
        with self._lock:
            if cleaned_name not in self._vars:
                return False
            del self._vars[cleaned_name]
            self._write()
            return True

    def get_value(self, name: str) -> str | None:
        """读取值（仅供宿主内部使用；不得出现在工具结果、日志或模型上下文里）。"""
        with self._lock:
            record = self._vars.get(name.strip())
            return record.value if record is not None and record.value else None

    # —— 持久化 ——

    def _now(self) -> str:
        return self._clock.now().isoformat(timespec="seconds")

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise EnvVarError(f"环境变量存储文件无法读取或已损坏：{self._path}（{exc}）") from exc
        variables = raw.get("variables") if isinstance(raw, dict) else None
        if not isinstance(variables, dict):
            raise EnvVarError(f"环境变量存储文件格式无效：{self._path}")
        loaded: dict[str, EnvVarRecord] = {}
        for name, entry in variables.items():
            if not isinstance(name, str) or not _NAME_RE.match(name) or len(name) > MAX_NAME_CHARS:
                raise EnvVarError(f"环境变量存储文件含非法名称：{name!r}")
            if not isinstance(entry, dict):
                raise EnvVarError(f"环境变量存储文件条目格式无效：{name}")
            description = entry.get("description", "")
            value = entry.get("value", "")
            if not isinstance(description, str) or not isinstance(value, str):
                raise EnvVarError(f"环境变量存储文件条目字段类型无效：{name}")
            loaded[name] = EnvVarRecord(
                name=name,
                description=description,
                value=value,
                created_at=str(entry.get("created_at", "")),
                updated_at=str(entry.get("updated_at", "")),
            )
        self._vars = loaded

    def _write(self) -> None:
        payload = {
            "version": _STORE_VERSION,
            "variables": {
                name: {
                    "description": record.description,
                    "value": record.value,
                    "created_at": record.created_at,
                    "updated_at": record.updated_at,
                }
                for name, record in self._vars.items()
            },
        }
        self._dir.mkdir(parents=True, exist_ok=True)
        # 私密存储强制 0600：先收紧既有目标权限，再走共享原子写
        # （atomic_write_text 会保留目标既有权限位，且私有 tmp 本身以 0600 创建）。
        if os.name == "posix" and self._path.exists():
            self._path.chmod(0o600)
        atomic_write_text(self._path, json.dumps(payload, ensure_ascii=False, indent=2))


__all__ = [
    "ENV_NAME_PATTERN",
    "ENV_STORE_FILE_NAME",
    "MAX_DESCRIPTION_CHARS",
    "MAX_NAME_CHARS",
    "MAX_VALUE_CHARS",
    "EnvVarError",
    "EnvVarExists",
    "EnvVarInvalid",
    "EnvVarNotFound",
    "EnvVarRecord",
    "EnvVarStore",
]
