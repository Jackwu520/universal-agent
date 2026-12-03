"""配置。

三条规则：

1. **没有硬编码的密钥或模型名。** 全部来自环境变量 / `.env` / 配置文件；
   缺失时**启动失败**而不是回落到某个"能跑就行"的默认值——连错网关比启动失败更难查。
2. **路径全部相对工作区解析。** 用户 `cd` 到别处启动时，session 与记忆仍然落在项目里，
   而不是散落在进程 cwd 下。
3. **配置是数据，不是全局单例。** `Settings` 可被测试构造，不需要改环境变量。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from pydantic import Field

from universal_agent.kernel.errors import ConfigError
from universal_agent.llm.types import StrictModel
from universal_agent.policy.permission import PermissionMode

DEFAULT_DATA_DIR = ".ua"


def load_dotenv(path: Path) -> dict[str, str]:
    """极简 `.env` 解析：`KEY=VALUE`、`#` 注释、忽略引号。

    不引入 python-dotenv：只需要"把几行 KEY=VALUE 读进 dict"，
    多一个依赖就多一份"它到底覆盖了哪些变量"的不确定性。
    """
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class Settings(StrictModel):
    workspace: Path
    data_dir: Path
    skills_dir: Path
    memory_file: Path
    connectors_file: Path | None = None
    # 前端构建产物目录。None = 未构建（API 照常可用，只是没有页面）。
    ui_dir: Path | None = None
    permission: PermissionMode = PermissionMode.ASK
    max_steps: int = 24
    max_prompt_chars: int = 160_000
    approval_timeout_s: float = 300.0
    # 挂载 Mock World（内存家居设备）。Phase 0 的验证载体，接上真实 home 之后关掉。
    mock_world: bool = True
    # 同一 turn 内，同名工具批准过一次就不再问（高风险工具用 always_confirm 单独收紧）。
    remember_approvals: bool = True
    # 工具结果超过这个长度就落盘，只把预览与定位符交给模型（见 tools/spill.py）。
    spill_max_inline_chars: int = 6_000
    # 执行层允许的最大输出。它比 spill 阈值大一个量级是刻意的：执行层要**保留**足够多的
    # 内容供落盘使用，呈现层再决定进多少上下文。两个值都设成 6000，落盘的也只有 6000，
    # 等于把"截断"换了个位置。
    shell_max_output_chars: int = 120_000
    log_level: str = "INFO"
    json_logs: bool = False
    llm: dict[str, str] = Field(default_factory=dict)

    @property
    def session_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def skills_root(self) -> Path:
        return self.skills_dir

    @classmethod
    def load(
        cls,
        *,
        workspace: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        dotenv: bool = True,
    ) -> Settings:
        base = Path(workspace or os.getcwd()).expanduser().resolve()
        # 先铺 .env 再盖真实环境变量：已经 export 的值优先级更高，符合直觉。
        merged: dict[str, str] = dict(load_dotenv(base / ".env")) if dotenv else {}
        merged.update(os.environ if env is None else env)

        data_dir = _resolve(base, merged.get("UA_DATA_DIR", DEFAULT_DATA_DIR))
        settings = cls(
            workspace=base,
            data_dir=data_dir,
            skills_dir=_resolve(base, merged.get("UA_SKILLS_DIR", f"{DEFAULT_DATA_DIR}/skills")),
            memory_file=_resolve(base, merged.get("UA_MEMORY_FILE", f"{DEFAULT_DATA_DIR}/memory.jsonl")),
            connectors_file=_optional_path(base, merged.get("UA_CONNECTORS_FILE")),
            ui_dir=_optional_path(base, merged.get("UA_UI_DIR")) or _default_ui_dir(),
            permission=_permission(merged.get("UA_PERMISSION")),
            max_steps=int(merged.get("UA_MAX_STEPS") or 24),
            max_prompt_chars=int(merged.get("UA_MAX_PROMPT_CHARS") or 160_000),
            approval_timeout_s=float(merged.get("UA_APPROVAL_TIMEOUT") or 300),
            mock_world=(merged.get("UA_MOCK_WORLD", "1").lower() not in {"0", "false", "no"}),
            remember_approvals=(merged.get("UA_REMEMBER_APPROVALS", "1").lower() not in {"0", "false", "no"}),
            spill_max_inline_chars=int(merged.get("UA_SPILL_MAX_INLINE_CHARS") or 6_000),
            shell_max_output_chars=int(merged.get("UA_SHELL_MAX_OUTPUT_CHARS") or 120_000),
            log_level=merged.get("UA_LOG_LEVEL", "INFO"),
            json_logs=(merged.get("UA_JSON_LOGS", "").lower() in {"1", "true", "yes"}),
            llm={key: value for key, value in merged.items() if key.startswith("UA_LLM_")},
        )
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        return settings


def _resolve(base: Path, raw: str) -> Path:
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _default_ui_dir() -> Path | None:
    """源码运行时指向 `<repo>/frontend/dist`；安装态找不到就返回 None，不报错。

    前端未构建时 API 必须照常可用——否则"我只想跑个 CLI"会被一个缺目录卡住。
    """
    candidate = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    return candidate if candidate.is_dir() else None


def _optional_path(base: Path, raw: str | None) -> Path | None:
    return _resolve(base, raw) if raw else None


def _permission(raw: str | None) -> PermissionMode:
    if not raw:
        return PermissionMode.ASK
    try:
        return PermissionMode(raw)
    except ValueError as exc:
        raise ConfigError(
            f"invalid UA_PERMISSION={raw!r}; expected one of "
            f"{[mode.value for mode in PermissionMode]}"
        ) from exc
