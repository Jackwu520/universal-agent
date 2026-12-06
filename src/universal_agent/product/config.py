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
    # 家居世界的实现。一个枚举而不是两个布尔值：
    # `mock_world=False` 与 `home_mqtt=True` 同时存在时，谁也不说清哪个优先。
    home_world: str = "mock"
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    home_topic_prefix: str = "home"
    # 单条 MQTT 命令的等待窗口（发出 → 设备回报状态）。
    mqtt_timeout_s: float = 3.0
    # Home Assistant（`home_world="ha"`）。token 放 .env，不进代码。
    ha_url: str = "http://127.0.0.1:8123"
    ha_token: str = ""
    # 单条 HA 命令的等待窗口（发服务调用 → 状态达到期望）。
    ha_timeout_s: float = 2.5
    # 手机世界。`off`=不装配；`adb`=真机；`fake`=内存假手机（只用于离线验证）。
    # 默认 off 而不是 fake：假手机若被误当成真机，模型会笃定地描述一个不存在的屏幕。
    mobile_world: str = "off"
    # 目标设备的 adb serial（USB 形如 R5CT30XXXXX，无线形如 192.168.1.23:5555）。
    # **必填且不做自动选择**：多台设备时自动挑一台，正是操作打错手机的原因。
    mobile_serial: str = ""
    # adb 可执行文件路径。不硬编码：Platform-Tools 装在哪由用户决定，
    # 二进制也不该进仓库（几十 MB 且平台相关）。
    mobile_adb_path: str = "adb"
    # 单条 adb 命令的超时（dump 与截屏会在此基础上放宽到至少 20s）。
    mobile_adb_timeout_s: float = 10.0
    # 视觉定位器（T3）。三项**齐备**才装配 `mobile_locate`；缺任何一项就不注册这个工具，
    # 而不是注册一个必然失败的工具——模型看不到它，就不会声称自己"能看图找按钮"。
    mobile_vision_base_url: str = ""
    mobile_vision_api_key: str = ""
    mobile_vision_model: str = ""
    # 发给视觉端点的 `reasoning_effort`。默认空 = 不发这个字段：云端网关会 400 拒绝
    # 不认识的字段。Ollama 的 /v1 认 `none`（实测 qwen3.5:9b 不关思考会把 512 token
    # 全花在思维链上、正文为空），本地跑就设成 none。
    mobile_vision_reasoning_effort: str = ""
    # 单次定位允许的输出 token。定位只要一行 JSON，默认给得宽一点以免截断。
    mobile_vision_max_tokens: int = 512
    # 控件树客观不可用时（空树 / 全是没文字的图标）是否在 observe() 里自动看图。
    # 默认关：先靠 mobile_locate 显式兜底，验证有效再打开自动模式。
    mobile_vision_auto: bool = False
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
    def attachments_dir(self) -> Path:
        """截图等附件的落盘目录。

        放在 `data_dir` 下（默认 `.ua/attachments`）而不是临时目录：引用要能被
        人按相对工作区的路径找回来，重启后也还在。
        """
        return self.data_dir / "attachments"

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
            home_world=_home_world(merged),
            mqtt_host=merged.get("UA_MQTT_HOST", "127.0.0.1"),
            mqtt_port=int(merged.get("UA_MQTT_PORT") or 1883),
            home_topic_prefix=merged.get("UA_HOME_TOPIC_PREFIX", "home"),
            mqtt_timeout_s=float(merged.get("UA_MQTT_TIMEOUT") or 3.0),
            ha_url=merged.get("UA_HA_URL", "http://127.0.0.1:8123"),
            ha_token=merged.get("UA_HA_TOKEN", ""),
            ha_timeout_s=float(merged.get("UA_HA_TIMEOUT") or 2.5),
            mobile_world=_mobile_world(merged),
            mobile_serial=(merged.get("UA_MOBILE_SERIAL") or "").strip(),
            mobile_adb_path=(merged.get("UA_MOBILE_ADB_PATH") or "adb").strip(),
            mobile_adb_timeout_s=float(merged.get("UA_MOBILE_TIMEOUT") or 10.0),
            mobile_vision_base_url=(merged.get("UA_MOBILE_VISION_BASE_URL") or "").strip(),
            mobile_vision_api_key=(merged.get("UA_MOBILE_VISION_API_KEY") or "").strip(),
            mobile_vision_model=(merged.get("UA_MOBILE_VISION_MODEL") or "").strip(),
            mobile_vision_reasoning_effort=(
                merged.get("UA_MOBILE_VISION_REASONING_EFFORT") or ""
            ).strip(),
            mobile_vision_max_tokens=int(merged.get("UA_MOBILE_VISION_MAX_TOKENS") or 512),
            mobile_vision_auto=(merged.get("UA_MOBILE_VISION_AUTO", "0").lower() in {"1", "true", "yes"}),
            remember_approvals=(merged.get("UA_REMEMBER_APPROVALS", "1").lower() not in {"0", "false", "no"}),
            spill_max_inline_chars=int(merged.get("UA_SPILL_MAX_INLINE_CHARS") or 6_000),
            shell_max_output_chars=int(merged.get("UA_SHELL_MAX_OUTPUT_CHARS") or 120_000),
            log_level=merged.get("UA_LOG_LEVEL", "INFO"),
            json_logs=(merged.get("UA_JSON_LOGS", "").lower() in {"1", "true", "yes"}),
            llm={key: value for key, value in merged.items() if key.startswith("UA_LLM_")},
        )
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        return settings


def _home_world(env: Mapping[str, str]) -> str:
    """`UA_HOME_WORLD=mock|mqtt|ha|off`。

    兼容旧的 `UA_MOCK_WORLD=0`（等价于 off）：配置名会变，但用户 `.env` 里已经写下的
    那一行不该因为升级而突然失效。
    """
    raw = (env.get("UA_HOME_WORLD") or "").strip().lower()
    if raw in {"mock", "mqtt", "ha", "off"}:
        return raw
    if env.get("UA_HA_TOKEN") and not raw:
        # 只配了 token 没写 UA_HOME_WORLD：意图很明显，不要让它悄悄跑在 mock 上。
        return "ha"
    if env.get("UA_MOCK_WORLD", "1").lower() in {"0", "false", "no"}:
        return "off"
    return "mock"


def _mobile_world(env: Mapping[str, str]) -> str:
    """`UA_MOBILE_WORLD=off|adb|fake`。

    非法值**启动即失败**，不静默降级到 off：写错成 `adb `（带空格）或 `android`
    却得到"一切正常、只是没有手机工具"的结果，比启动失败难查得多。
    """
    raw = (env.get("UA_MOBILE_WORLD") or "off").strip().lower()
    if raw not in {"off", "adb", "fake"}:
        raise ConfigError(
            f"invalid UA_MOBILE_WORLD={raw!r}; expected one of ['off', 'adb', 'fake']"
        )
    return raw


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
