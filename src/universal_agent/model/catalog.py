"""多模型档案（`<data_dir>/models.json`）：可切换的模型连接列表。

一条档案 = 一个可切换的模型连接（显示名、类型标签、Base URL、模型名、密钥、
会话头、超时、能力声明）。默认模型与辅助任务模型各记一个 id；`aux_id=None`
表示辅助任务跟随默认模型。

兼容口径：`.env` 里的 `UA_LLM_*` 仍是首次启动的引导配置——文件不存在时，
首次访问 `/models` 按它迁移出一条「默认」档案；纯 `GET /settings` 不落盘，
避免给只读查看制造写副作用。档案里的 `api_key` 只在服务端落盘与装配时读取，
任何接口响应只回掩码前缀。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError

from universal_agent.kernel.errors import ConfigError
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.types import StrictModel

MODELS_FILE = "models.json"
DEFAULT_PROFILE_ID = "default"


def new_model_id() -> str:
    """新档案 id：短、可读、不与既有冲突。"""
    return f"m_{uuid.uuid4().hex[:8]}"


_SIZE_UNIT = {"k": 1_000, "m": 1_000_000}
_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def _parse_size(raw: str | None, *, name: str | None = None) -> int:
    """把 `4k` / `0.5m` / `32768` 解析成整数（迁移与严格校验共用的唯一实现）。

    `name=None`：宽松迁移口径——空值/非法/非正一律返回 0（未声明），不抛出；
    `name=<配置名>`：严格口径——非法值抛
    `ConfigError("invalid <name>=<raw>; expected e.g. 4k / 0.5m / 32768")`，
    非正值抛 `ConfigError("invalid <name>=<raw>; must be positive")`。
    """
    text = (raw or "").strip().lower().replace("_", "").replace(",", "")
    if name is None and not text:
        return 0
    scale = 1
    if text and text[-1] in _SIZE_UNIT:
        scale = _SIZE_UNIT[text[-1]]
        text = text[:-1]
    try:
        value = float(text)
    except ValueError as exc:
        if name is None:
            return 0
        raise ConfigError(
            f"invalid {name}={raw!r}; expected e.g. 4k / 0.5m / 32768"
        ) from exc
    if name is not None and value <= 0:
        raise ConfigError(f"invalid {name}={raw!r}; must be positive")
    size = int(value * scale)
    return max(0, size) if name is None else size


def _env_size(raw: str | None) -> int:
    """迁移用：把 `4k` / `0.5m` / `32768` 解析成整数；空值/非法 = 0（未声明）。"""
    return _parse_size(raw)


def _env_bool(raw: str | None, *, strict: bool, name: str = "value") -> bool | None:
    """解析环境变量布尔值：宽松迁移返回 None，严格校验非法值抛 ConfigError。"""
    text = (raw or "").strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    if strict:
        raise ConfigError(f"invalid {name}={raw!r}; expected true/false")
    return None


class ModelProfile(StrictModel):
    """一条模型档案。

    `provider` 是类型/网关标签（如 `openai_compat`），用于界面展示与远端额度识别；
    真正决定适配器协议的是 `LlmRegistry.from_catalog`——当前只实现 OpenAI 兼容。
    """

    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=80)
    provider: str = Field(default="openai_compat", min_length=1, max_length=64)
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: str = ""
    session_header: str = ""
    usage_schema: Literal["openai", "anthropic"] = "openai"
    timeout: float = Field(default=120.0, gt=0)
    max_tokens: int = Field(default=2048, ge=1)
    images: bool = False
    context_window: int = Field(default=0, ge=0)
    max_output_tokens: int = Field(default=0, ge=0)
    safety_margin_tokens: int = Field(default=0, ge=0)
    reasoning_effort: str = ""
    reasoning_in_output: bool | None = None
    temperature: float | None = None

    @property
    def api_key_masked(self) -> str:
        # 只回前缀：尾部同样敏感，不进任何 HTTP 响应。
        return self.api_key[:8] + "…" if self.api_key else ""

    def public(self, *, is_default: bool = False, is_aux: bool = False) -> dict[str, Any]:
        """对外投影：**不含完整密钥**，只回掩码、是否已设置与长度。"""
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_masked": self.api_key_masked,
            "api_key_set": bool(self.api_key),
            "api_key_len": len(self.api_key),
            "session_header": self.session_header,
            "usage_schema": self.usage_schema,
            "timeout": self.timeout,
            "max_tokens": self.max_tokens,
            "images": self.images,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "safety_margin_tokens": self.safety_margin_tokens,
            "reasoning_effort": self.reasoning_effort,
            "reasoning_in_output": self.reasoning_in_output,
            "temperature": self.temperature,
            "is_default": is_default,
            "is_aux": is_aux,
        }

    def to_env(self) -> dict[str, str]:
        """投影成 `UA_LLM_*` 形状，供预算重算 / 旧设置视图复用同一套解析口径。"""
        return {
            "UA_LLM_BASE_URL": self.base_url,
            "UA_LLM_API_KEY": self.api_key,
            "UA_LLM_MODEL": self.model,
            "UA_LLM_PROVIDER": self.provider,
            "UA_LLM_SESSION_HEADER": self.session_header,
            "UA_LLM_USAGE_SCHEMA": self.usage_schema,
            "UA_LLM_TIMEOUT": str(self.timeout),
            "UA_LLM_MAX_TOKENS": str(self.max_tokens),
            "UA_LLM_IMAGES": "1" if self.images else "0",
            "UA_LLM_CONTEXT_WINDOW": str(self.context_window) if self.context_window > 0 else "",
            "UA_LLM_MAX_OUTPUT_TOKENS": (
                str(self.max_output_tokens) if self.max_output_tokens > 0 else ""
            ),
            "UA_LLM_SAFETY_MARGIN_TOKENS": (
                str(self.safety_margin_tokens) if self.safety_margin_tokens > 0 else ""
            ),
            "UA_LLM_REASONING_EFFORT": self.reasoning_effort,
            "UA_LLM_REASONING_IN_OUTPUT": (
                ""
                if self.reasoning_in_output is None
                else ("1" if self.reasoning_in_output else "0")
            ),
            "UA_LLM_TEMPERATURE": "" if self.temperature is None else str(self.temperature),
        }

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        *,
        profile_id: str = DEFAULT_PROFILE_ID,
        name: str = "默认模型",
    ) -> ModelProfile | None:
        """按 `.env` 的 `UA_LLM_*` 造一条档案；缺必要项返回 None（不伪造）。"""
        base_url = (env.get("UA_LLM_BASE_URL") or "").strip()
        api_key = (env.get("UA_LLM_API_KEY") or "").strip()
        model = (env.get("UA_LLM_MODEL") or "").strip()
        if not (base_url and api_key and model):
            return None
        reasoning = _env_bool(env.get("UA_LLM_REASONING_IN_OUTPUT"), strict=False)
        temp_raw = (env.get("UA_LLM_TEMPERATURE") or "").strip()
        try:
            timeout = float(env.get("UA_LLM_TIMEOUT") or 120)
        except ValueError:
            timeout = 120.0
        try:
            max_tokens = int(env.get("UA_LLM_MAX_TOKENS") or 2048)
        except ValueError:
            max_tokens = 2048
        return cls(
            id=profile_id,
            name=name,
            provider=(env.get("UA_LLM_PROVIDER") or "openai_compat").strip() or "openai_compat",
            base_url=base_url,
            model=model,
            api_key=api_key,
            session_header=(env.get("UA_LLM_SESSION_HEADER") or "").strip(),
            usage_schema="anthropic" if env.get("UA_LLM_USAGE_SCHEMA") == "anthropic" else "openai",
            timeout=timeout if timeout > 0 else 120.0,
            max_tokens=max_tokens if max_tokens >= 1 else 2048,
            images=bool(_env_bool(env.get("UA_LLM_IMAGES", "0"), strict=False)),
            context_window=_env_size(env.get("UA_LLM_CONTEXT_WINDOW")),
            max_output_tokens=_env_size(env.get("UA_LLM_MAX_OUTPUT_TOKENS")),
            safety_margin_tokens=_env_size(env.get("UA_LLM_SAFETY_MARGIN_TOKENS")),
            reasoning_effort=(env.get("UA_LLM_REASONING_EFFORT") or "").strip(),
            reasoning_in_output=reasoning,
            temperature=float(temp_raw) if temp_raw else None,
        )


class ModelCatalog(StrictModel):
    """`models.json` 的完整内容：档案表 + 默认/辅助模型选择。"""

    version: int = 1
    default_id: str | None = None
    aux_id: str | None = None
    models: list[ModelProfile] = Field(default_factory=list)

    def find(self, model_id: str | None) -> ModelProfile | None:
        if not model_id:
            return None
        return next((item for item in self.models if item.id == model_id), None)

    def default_profile(self) -> ModelProfile | None:
        chosen = self.find(self.default_id)
        if chosen is not None:
            return chosen
        return self.models[0] if self.models else None

    def aux_profile(self) -> ModelProfile | None:
        """辅助任务模型；None = 跟随默认模型。"""
        return self.find(self.aux_id)

    def public(self) -> dict[str, Any]:
        default = self.default_profile()
        aux = self.aux_profile()
        default_id = default.id if default is not None else None
        aux_id = aux.id if aux is not None else None
        return {
            "version": self.version,
            "default_id": default_id,
            "aux_id": aux_id,
            "models": [
                item.public(is_default=item.id == default_id, is_aux=item.id == aux_id)
                for item in self.models
            ],
        }

    def save(self, path: Path) -> None:
        """原子落盘（先写临时文件再替换），半截文件不会破坏已保存的档案。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.model_dump(mode="json")
        try:
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            raise ConfigError(f"cannot write model catalog: {exc}") from exc

    @classmethod
    def load(cls, path: Path) -> ModelCatalog | None:
        """读 `models.json`；文件不存在返回 None。损坏/非法直接 ConfigError（不静默重置）。"""
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read model catalog {path.name}: {exc}") from exc
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            # 不把 pydantic 原文拼进错误：那会带上输入值（可能含 api_key）。
            raise ConfigError(
                f"invalid model catalog {path.name}: {exc.error_count()} field error(s)"
            ) from exc

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ModelCatalog:
        profile = ModelProfile.from_env(env)
        if profile is None:
            return cls()
        return cls(default_id=profile.id, models=[profile])
