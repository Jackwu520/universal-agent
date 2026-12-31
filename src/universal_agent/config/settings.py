"""配置。

三条规则：

1. **没有硬编码的密钥或模型名。** 全部来自环境变量 / `.env` / 配置文件；
   缺失时**启动失败**而不是回落到某个"能跑就行"的默认值——连错网关比启动失败更难查。
2. **路径全部相对工作区解析。** 用户 `cd` 到别处启动时，session 与记忆仍然落在项目里，
   而不是散落在进程 cwd 下。
3. **配置是数据，不是全局单例。** `Settings` 可被测试构造，不需要改环境变量。
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import Field

from universal_agent.kernel.errors import ConfigError
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.meter import (
    effective_input_budget,
    tokens_to_chars,
)
from universal_agent.model.registry import ModelCapability
from universal_agent.model.types import StrictModel
from universal_agent.security.permission import PermissionMode

DEFAULT_DATA_DIR = ".ua"
_LOGGER = logging.getLogger(__name__)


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


_ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


def update_env_file(path: Path, updates: Mapping[str, str]) -> None:
    """就地更新 `.env`，**保留注释与未涉及的键**。

    不能整份重写：用户的 `.env` 里注释本身就是记录（"2026-12-05 改为本机 qwen"），
    抹掉等于悄悄删除他的决策记录。重复键只保留最后一个有效值的位置，其余删掉。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    original = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(updates)
    seen: set[str] = set()
    lines: list[str] = []
    for line in original:
        match = _ENV_LINE.match(line)
        if match and match.group(1) in remaining:
            key = match.group(1)
            if key not in seen:
                lines.append(f"{key}={remaining[key]}")
                seen.add(key)
            continue
        lines.append(line)
    for key, value in remaining.items():
        if key not in seen:
            lines.append(f"{key}={value}")

    if os.name == "posix" and path.exists():
        # `.env` 可能含密钥：POSIX 上强制 0600（原子写会沿用目标既有权限位）。
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    atomic_write_text(path, "\n".join(lines) + "\n")


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _bool_env(raw: str | None, *, default: bool, name: str) -> bool:
    """统一布尔配置解析：真/假集合闭集，未知串启动即失败。

    安全敏感开关不能把拼错的值解释成"更宽松"：旧代码里 `off` 有时落真、
    未知串有时落真/假，取决于当时用了哪个集合。这里所有开关共用一个口径，
    空串才回落默认值（`.env` 里 `KEY=` 的常见写法），非法值报配置错误。
    """
    text = (raw or "").strip().lower()
    if not text:
        return default
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ConfigError(
        f"invalid {name}={raw!r}; expected one of {sorted(_TRUE_VALUES | _FALSE_VALUES)}"
    )


class Settings(StrictModel):
    workspace: Path
    # 允许在 UI 里切换的工作区白名单。**当前 workspace 总是隐含在名单里**，即使这里为空。
    # 不开放任意路径：工作区同时是文件工具的越界边界，让 UI 随手填一个路径等于把沙箱
    # 的钥匙交给前端。想加新工作区就在这里（或 UA_WORKSPACES）显式声明。
    workspaces: tuple[Path, ...] = ()
    # 实际生效的 .env 路径。Settings.load() 从 workspace/.env 读；桌面版会覆盖成
    # app_home()/.env（机器级配置）。前端要改配置时必须写回**同一份**，否则用户会
    # 改完发现"没生效"——那是配置系统最难查的一类 bug。
    env_file: Path | None = None
    data_dir: Path
    skills_dir: Path
    memory_file: Path
    # 这台机器的标识，写进记忆的 `device:<id>` 作用域。默认 `local` = 未声明。
    # 它不是一个稳定的硬件指纹，也不该伪造一个：重装系统后换成新 id，比让一堆记录
    # 绑在一个假 uuid 上更诚实。跨设备共享记忆要靠文件同步，而不是靠这个字段。
    device_id: str = "local"
    connectors_file: Path | None = None
    # MCP server 的声明文件（JSON）。**文件不存在不是错误**：MCP 是可选配件，
    # 没配就一个进程都不起。配了但起不来才是错误（见 `McpServerSpec.required`）。
    mcp_servers_file: Path | None = None
    # 前端构建产物目录。None = 未构建（API 照常可用，只是没有页面）。
    ui_dir: Path | None = None
    # 用户明确要求：默认全自动。仍可通过 UA_PERMISSION=ask/readonly/deny 收窄；
    # 前台请求只能把档位往更严方向改，不能突破这里设置的上限。
    permission: PermissionMode = PermissionMode.ALLOW
    # —— 经历的后台提炼（E1-4）——
    # `off` = 不启动（连 Watcher 都不建）；`allow` = 自动提炼并把结果写成 candidate；
    # `ask` = 检测到就记一条日志、**不自动提炼**（后台子会话没有可用的审批通道，
    # 自动批准等于 allow，起一个必被拒的审批等于 off，两者都不诚实）。
    #
    # 默认 `off` 而不是 `allow`：这条链路每次命中都要调一次模型、开一个子会话、
    # 往用户记忆里写东西。默认开着，等于让每个用户第一天就收到一堆没人要的候选。
    # 想用就显式打开——那是一次决定，不是一次意外。
    experience_extract: str = "off"
    max_steps: int = 24
    # 实际发给模型的上下文预算，单位是**字符**（`estimate_chars` 按 `len(text)` 累加）。
    # 支持 `300k` 这类档位写法。
    max_prompt_chars: int = 160_000
    # 模型真实窗口（token）。0 = 未声明，此时不做夹取——也就没人挡着你把预算填到
    # 模型装不下。填了它，`max_prompt_chars` 会被夹到不超过这个数。
    context_window: int = 0
    # 输出预留（token，C1-B/M19）。0 = 沿用现有 `max_tokens`（`UA_LLM_MAX_TOKENS`，
    # 缺省 2048）；来源与模型能力声明共用 `UA_LLM_MAX_OUTPUT_TOKENS`。
    max_output_tokens: int = 0
    # 安全余量（token，C1-B/M19）。0 = 自动 `max(256, 5% × context_window)`。
    safety_margin_tokens: int = 0
    # 压缩触发线与压缩后保留量，按预算比例算。默认 0.6/0.35 意味着两次压缩之间
    # 只有 25% 预算的净增长空间：档位调大时这两个值若不跟着走，压缩还会一样频繁。
    compact_at: float = 0.6
    compact_keep: float = 0.35
    # 工具结果累积压力阈值（字符）。0 = 关闭（默认，行为不变）；>0 时，单 turn 内
    # 工具结果累积超过它就在 step 边界集中压一次，避免长任务里历史一路涨到吃满窗口。
    # 建议设在 `max_prompt_chars × compact_at` 的 1/4 ~ 1/3（如 300k 预算设 60k~80k）。
    tool_result_compact_chars: int = 0
    # 第一层结果治理预算（字符，0 = 关闭）：单条结果超过它就有界化并外置全文；
    # 批次预算按调用数摊到每次调用，约束"一批工具结果合计"不超过实际上下文预算。
    tool_result_single_chars: int = 6_000
    tool_result_batch_chars: int = 24_000
    approval_timeout_s: float = 300.0
    # 全自动零弹窗：permission=allow（用户已显式授权全自动）时，把三类守卫
    # （重放守卫 / always_confirm / 后台执行守卫）与授权服务风险门产生的 ASK
    # 就地放行，不再弹窗、不再等超时判失败。默认开启以匹配默认 ALLOW 档位；
    # 设为 0 可恢复"全自动下仍逐次确认"的严格行为。DENY/readonly 不受影响。
    full_auto_no_ask: bool = True
    # 外部工具（MCP / Connector）独立显式授权。默认 0：即使能力组已启用、
    # 即使 ALLOW 全自动，也不会执行外部工具；设为 1 才放行给执行器。
    allow_external_tools: bool = False
    # —— 持续任务驱动（UA-1）——
    # API 服务是否随生命周期启动后台任务驱动：目标仍是 active 的会话会自动续跑。
    # 关闭后驱动不启动（目标仍可被手动操作），用于脚本化测试或不希望自动续跑的部署。
    task_driver: bool = True
    # 扫描间隔（秒）：多久看一次各会话有没有该继续的目标。
    task_driver_poll_s: float = 1.0
    # 同时最多跑几个会话的驱动轮次（同一会话永远只有一个执行者）。
    task_driver_max_concurrent: int = 1
    # OS 级沙盒接入前，后台无人值守轮次即使处于 ALLOW 档位也不得自动执行宿主机命令
    # 或破坏性操作（一律降级为逐次人工确认，无审批人则拒绝）。这是**显式的项目负责人
    # 授权开关**，默认关闭；只有明确设置 `UA_TASK_DRIVER_ALLOW_UNATTENDED_EXEC=1`
    # 才允许后台自动执行 EXEC/DESTRUCTIVE 工具。
    task_driver_allow_unattended_exec: bool = False
    # —— 统一调度器（TASK-03：REMINDER / TASK / HEARTBEAT 共用）——
    # 调度轮询间隔（秒）。与提醒原有 1s 默认保持一致。
    scheduler_poll_s: float = 1.0
    # 触发记录终态历史的全局保留上限（超过后淘汰最旧，避免无限累积）。
    scheduler_max_history: int = 1000
    # 单条调度定义最多保留的 PENDING 触发记录数（超过后最旧的转 SKIPPED）。
    scheduler_max_pending: int = 200
    # —— 外部事件触发（TASK-04）——
    # 事件服务轮询间隔（秒）。
    event_poll_s: float = 1.0
    # 单轮最多处理的事件数（高密度事件的有界处理）。
    event_max_events_per_tick: int = 100
    # 待处理事件背压上限（超过后拒绝新事件，避免无限堆积）。
    event_max_pending: int = 500
    # 事件台账保留上限（含待处理与已处理历史）。
    event_max_events: int = 1000
    # —— 主动认知决策引擎（TASK-05）——
    # 是否把 Proactive Engine 挂到统一调度器上消费 TASK / HEARTBEAT / EVENT 触发。
    # 关闭后触发记录保持 PENDING 不消费（与 TASK-04 接入前一致）。
    proactive_enabled: bool = True
    # 单个触发进入模型认知路径后的资源预算（见 TASK-05 §5.6 初始默认）。
    proactive_max_model_requests: int = 2
    proactive_max_read_queries: int = 2
    proactive_total_timeout_s: float = 30.0
    proactive_input_token_budget: int = 4096
    proactive_max_output_tokens: int = 512
    # 注意力与打扰控制：每日普通建议上限、同类建议冷却、拒绝后再建议窗口、
    # 已解决事项保留窗口；免打扰窗口为本地时区 `HH:MM` 起止（需成对配置）。
    proactive_daily_suggestion_limit: int = 3
    proactive_cooldown_s: float = 86400.0
    proactive_rejection_cooldown_s: float = 604800.0
    proactive_resolved_retention_s: float = 604800.0
    proactive_dnd_start: str | None = None
    proactive_dnd_end: str | None = None
    proactive_timezone: str = "UTC"
    # 决策有效期与触发最大可接受延迟（过期触发直接拒绝，不进模型）。
    proactive_decision_ttl_s: float = 3600.0
    proactive_trigger_max_age_s: float = 300.0
    # 持久化有界保留。
    proactive_max_decisions: int = 500
    proactive_max_budget_entries: int = 200
    # 显式登记的主动执行授权引用（逗号分隔）。未登记的引用不能作为 EXECUTE 依据。
    proactive_authorized_refs: tuple[str, ...] = ()
    # 独立认知模型配置（`UA_PROACTIVE_LLM_*`）；为空时共享主模型。
    proactive_llm: dict[str, str] = Field(default_factory=dict)
    # —— Heartbeat 周期性主动认知检查（TASK-06）——
    # 复用统一调度器（`ScheduleKind.HEARTBEAT`）与既有主会话/记忆/审批；无符合条件
    # 任务时零模型调用。配置值在装配层汇总为 `HeartbeatConfig` 并再次校验。
    heartbeat_enabled: bool = True
    heartbeat_min_interval_s: float = 60.0
    heartbeat_max_interval_s: float = 604_800.0
    heartbeat_default_interval_s: float = 3_600.0
    heartbeat_max_check_duration_s: float = 120.0
    heartbeat_max_tokens_per_check: int = 32_000
    heartbeat_max_tokens_per_day: int = 200_000
    heartbeat_max_checks_per_day: int = 48
    heartbeat_max_concurrent_checks: int = 1
    # `yield`（交互时让位）/ `parallel`（允许并行）/ `dynamic`（按资源与优先级，默认）。
    heartbeat_resource_policy: str = "dynamic"
    heartbeat_max_history_per_task: int = 50
    heartbeat_max_history: int = 2_000
    heartbeat_max_changes_per_task: int = 100
    heartbeat_max_tasks: int = 200
    # 通知意图门禁（与 TASK-05 口径一致：免打扰窗口/冷却/每日上限）。
    heartbeat_notification_daily_limit: int = 3
    heartbeat_notification_cooldown_s: float = 86_400.0
    heartbeat_dnd_start: str | None = None
    heartbeat_dnd_end: str | None = None
    heartbeat_timezone: str = "UTC"
    # —— Context 2.0（UA-2：任务工作记忆 / 任务状态 / 混合回查 / 硬上限）——
    # 主开关：开启后每轮维护任务归属、约束、决策、失败与证据索引，在 system 注入
    # 有界的任务状态事实提示，并注册只读回查工具（task_recall）与模型笔记工具（task_note）。
    # `Settings.load()` 从环境/配置加载时默认开启（产品默认上下文能力）；需要旧行为做
    # 对照时显式设 `UA_CONTEXT_2_0=0`，或直接构造 `AgentConfig(context_2_0=False)`，
    # 不为实验维护产品分支。直接构造 `Settings(...)` 的默认保持关闭：继承既有嵌入
    # 调用与测试的旧行为，要启用就显式传 `context_2_0=True`（或走 `Settings.load`）。
    context_2_0: bool = False
    # 动态任务信息块（当前步骤相关的决策/失败/待确认/产物）开关。关闭时只保留核心块。
    context_dynamic: bool = True
    # 任务回查/笔记工具（task_recall / task_note）开关。关闭时装配层不注册这两个工具。
    context_recall: bool = True
    # 任务状态核心块 / 动态块的字符预算（超出部分不注入，可用 task_recall 展开）。
    task_state_core_chars: int = 800
    task_state_dynamic_chars: int = 1_200
    # —— 上下文成本优化（开关式，均默认保守）——
    # 工具按需发现：注册工具数超过该阈值时才进入"常驻最小集 + tool_search/tool_load"
    # 模式。默认 32（= 既有行为：小工具集全给）。想让 1+1 这类轻任务更省，可调低到 10 左右。
    tool_discovery_threshold: int = 32
    # 段级增量：把只活一步的瞬时节（drift/steps）从 system 移到 user 快照以稳定前缀。
    # 默认关闭——它会改变瞬时节的注入位置与既有测试契约，详见 AgentConfig 注释。
    split_dynamic_sections: bool = False
    # 摘要 warm prefix：逐字重放上一轮 system 使摘要调用命中 KV cache。默认关闭。
    summary_warm_prefix: bool = False
    # 未知模型窗口时的保守 token 窗口（0 = 不启用）。`Settings.load()` 默认 8192：
    # 模型未声明窗口时不能直接跳过预算保护，按保守窗口计算输入预算并在判定里标注
    # `conservative`。直接构造 `Settings(...)` / `AgentConfig` 的默认仍为 0
    # （旧行为逐字不变）。
    conservative_window_tokens: int = 0
    # 无 Goal 静默轻量任务的过期轮数（0 = 不过期）。超过该轮数没有新的用户消息时，
    # 轻量任务按确定性策略过期清理（不释放用户文件与审计日志，重启不复活）。
    lightweight_task_ttl_turns: int = 0
    # —— 超时总账（G10）——
    # 整轮总时长上限（秒）。**None = 关闭**，行为与引入前逐字一致。
    # 它挡的是"网关卡住 / 工具慢 / 步数太多"的**总和**：只靠 `httpx.Timeout` 时，
    # 一个持续吐字节的流可以无限期挂着，turn 于是永远停在 RUNNING，把 resident 槽位占满。
    turn_timeout_s: float | None = None
    # 单次 LLM 流的**总时长**上限（秒）。None = 关闭。与 `UA_LLM_TIMEOUT`（单次读写）
    # 是两个口径：这个管整条流从开到关，那个管"多久没动静"。
    llm_request_timeout_s: float | None = None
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
    # **这是输出上限，不是上下文窗口**：调大它不会让模型"看得更多"，只会放宽它一次能写多长。
    # 真机上"回复被截断"的根因是思维链吃满额度（reasoning_effort 没关），不是这里给少了。
    mobile_vision_max_tokens: int = 512
    # 枚举单独的输出额度。枚举一屏要回十几个元素，输出量是定位的十几倍：两者共用 512 时
    # 回复会断在 JSON 中间，`json.loads` 整体失败、兜底静默失效。
    mobile_vision_enumerate_max_tokens: int = 1536
    # 网关强制要求的会话黏性头名（opencode 缺了直接 400 MissingSessionID）。
    # 空 = 不发这个头；本地 Ollama 不需要。
    mobile_vision_session_header: str = ""
    # 控件树客观不可用时（空树 / 全是没文字的图标）是否在 observe() 里自动看图。
    # 默认关：先靠 mobile_locate 显式兜底，验证有效再打开自动模式。
    mobile_vision_auto: bool = False
    # 主模型是否**直接看截图**。打开后手机世界的 mobile_observe 每次都带一张压缩截图，
    # 动作判定没能确认时再附一张"动作后的屏幕"；坐标仍然只从控件树来。
    # 默认关：它让每次观察多一次截屏、多约 100KB 上下文，还要求装了可选依赖 Pillow。
    # 开关不交给模型自己决定，是因为真机实测过：交给模型，一个会话 31 次工具调用它一次都没开。
    llm_images: bool = False
    # `read_image` 单张图片的大小上限（字节）。超过直接拒绝并提示压缩/缩小——
    # 图片会以 data URL 随请求发送（base64 约 ×1.33），过大既拖慢请求又很吃上下文。
    media_max_image_bytes: int = 5 * 1024 * 1024
    # `read_video` 单文件大小上限（字节）。视频通常比图片大一个量级，默认 100 MiB；
    # ffmpeg 按时间点 seek 抽帧，不会整段读入内存，但更大的文件仍应先裁剪。
    media_max_video_bytes: int = 100 * 1024 * 1024
    # `read_video` 默认抽帧数（实际在工具层夹紧到 1–12）。每帧都会作为图片发给模型，
    # 默认 6 帧兼顾覆盖与 token 成本（每帧约 800–1600 tokens）。
    media_max_video_frames: int = 6
    # 同一 turn 内，同名工具批准过一次就不再问（高风险工具用 always_confirm 单独收紧）。
    remember_approvals: bool = True
    # 工具结果超过这个长度就落盘，只把预览与定位符交给模型（见 tools/spill.py）。
    spill_max_inline_chars: int = 6_000
    # 执行层允许的最大输出。它比 spill 阈值大一个量级是刻意的：执行层要**保留**足够多的
    # 内容供落盘使用，呈现层再决定进多少上下文。两个值都设成 6000，落盘的也只有 6000，
    # 等于把"截断"换了个位置。
    shell_max_output_chars: int = 120_000
    # 同时保留的后台命令数上限。超了就让 `shell` 明确报 TOOL_BLOCKED 并杀掉新命令，
    # 而不是静默地把最老的一条挤出去——挤出去之后模型手里那个 job_id 就成了悬空引用。
    shell_max_jobs: int = 8
    # 子代理命令的进程级沙箱：`off` / `subagent` / `always`（见 shell 工具族的 sandbox_mode）。
    # 仅 Windows 支持（受限令牌 + Low 完整性 + 工作区 ACL）；非 Windows 时命中沙箱的命令
    # 会被 fail-closed 拒绝（命令不执行），不会静默裸跑。主会话默认不受影响（subagent）。
    shell_sandbox: str = "subagent"
    # 只读子代理并行上限。>1 才能让同一批 `task(readonly=true)` 并发；写任务仍串行。
    # 由 spawner 的 Semaphore 在**执行层**强制，模型无法越过；设为 1 即退回完全串行。
    subagent_max_parallel: int = 3
    # TASK-04：工具并发上限。0 = 不额外限制（保持既有并发行为）；>0 时 ToolExecutor
    # 用信号量约束并行批次内的同时在途调用数。默认 0，不盲目扩大也不盲目收紧。
    tool_max_parallel: int = 0
    # TASK-04 声明、C5（D11）接线：模型服务并发上限。0 = 不限制（默认，不引入全局
    # 串行瓶颈）；>0 时由 LlmRegistry 的共享额度约束同时真实在途的 stream() 请求数，
    # 覆盖主/子/摘要/提炼/主动/心跳；等待工具/审批/子代理/重试退避期间不占槽。
    llm_max_parallel: int = 0
    # —— Web 世界（W0 只读抓取）——
    # 用哪个 provider。当前只有 `http`（httpx 匿名抓取）；没有 provider 时 web 工具
    # 根本不注册，模型不会声称自己能上网。
    web_provider: str = "http"
    web_timeout_s: float = 8.0
    web_max_chars: int = 8_000
    web_user_agent: str = "Mozilla/5.0 (compatible; UniversalAgent/0.1)"
    # 默认拒绝私网地址：模型不该能随手抓 127.0.0.1 的本机服务。
    # 打开只影响字面量私网地址与 localhost，不做 DNS rebinding 防护。
    web_allow_private: bool = False
    # —— Web 搜索适配（D6）——
    # `local` = 本地固定响应（默认，零外发，只验证适配器链路）；
    # `http` = 走 UA_WEB_SEARCH_ENDPOINT，且必须显式授权外发、配置完整才生效；
    # `none` = 不注册 web_search。线上服务未指定时一律 local，线上搜索标 NOT_RUN。
    web_search_provider: str = "local"
    web_search_endpoint: str = ""
    # 只存**环境变量名**，不存密钥本身；provider 运行时按这个名字从环境取值。
    web_search_key_env: str = ""
    web_search_timeout_s: float = 8.0
    web_search_max_results: int = 5
    # 零外发授权时不发起任何网络请求；只有显式开启且 provider=http 才允许。
    web_search_allow_outbound: bool = False
    # 本地固定响应（local fixture）的开关 `UA_DEV_TEST_MODE` **不是 Settings 字段**：
    # 它由 `bootstrap/application.py` 与 `world/web/providers/search.py` 直接按环境读取
    # （旧 `Settings.dev_test_mode` 读入后零消费，K-09/F-12 已删，避免"改字段即生效"的错觉）。
    # 键名保留在此：`tests/architecture/test_repo_layout.py` 用本文件源码核对
    # `config/default.yaml` 的键清单；用户 `.env` 里遗留的该键仍由上述两处读取。
    # —— 音乐世界（M0：读当前曲目 / 搜歌 / 送到能播的页面）——
    # `kugou` 走真客户端（读窗口标题 + 搜歌接口）；`fake` 是离线样本，用来验证
    # "配置 → 工具 → 请求"这条链路而不碰任何真实播放器；`off` 则整组不注册。
    #
    # 默认 `off` 而不是 `kugou`：读窗口标题这件事只有在真的开着酷狗时才有意义，
    # 而这台机器上有没有酷狗是部署信息，不该由代码猜。没开就不注册工具，
    # 模型不会声称自己能放歌——这是 fail-closed，与 web 世界同一条规矩。
    music_provider: str = "off"
    # —— 新闻世界（聚合近一周要闻 + 摘要详情）——
    # `rss` 走内置 RSS 源表（零 key、零注册）；`fake` 是离线样本；
    # `off` 整组不注册。
    #
    # 默认给 `rss` 而不是像 music 那样默认 `off`：它不依赖任何本机软件或凭据，
    # 装好就能用。最坏情况是全部源都抓不到，那时 provider 抛 UNREACHABLE，
    # 模型会如实说"拿不到"，不会假装知道本周新闻。music 默认 off 是因为它依赖
    # "酷狗真的开着"，那是部署信息，不该由代码猜——两者的差别在这里。
    news_provider: str = "rss"
    # 用哪几个源（`FEEDS` 里的短名）。空 = 内置默认表。
    news_feeds: tuple[str, ...] = ()
    # 默认回溯天数与条数。工具参数可以覆盖，但接缝会夹到 1..30。
    news_days: int = 7
    news_limit: int = 10
    # 单个源读超时。比 web 的 8 秒宽：RSS 是整包 XML，几家中等规模的源都要 3-6 秒。
    news_timeout_s: float = 12.0
    # —— 语音交互（本地 sherpa-onnx，默认全关）——
    # 总开关。关闭时 /voice/status 返回 enabled=false，/voice/tts 与 /voice/stream 明确拒绝。
    voice_enabled: bool = False
    # 模型根目录。空 = 依次探测 <data_dir>/models/voice 与 <仓库根>/data/models/voice；
    # 目录下放 sherpa-onnx 流式识别目录与 vits-icefall-zh-aishell3。
    voice_model_dir: str = ""
    # 可选覆盖：识别 / 合成模型目录；空 = 在模型根目录下按约定名字探测。
    voice_asr_dir: str = ""
    voice_tts_dir: str = ""
    # 合成音色编号（aishell3 共 174 个）与语速（0.5 ~ 2.0）。
    voice_tts_speaker_id: int = 0
    voice_tts_speed: float = 1.0
    # —— 图像 / 视频生成（可选外部 provider；base_url/api_key/model 三项齐备才可用）——
    # base_url 需包含版本前缀（如 https://api.openai.com/v1），服务在其后追加
    # `/images/generations` 与 `/videos/generations`；api_key 永不回显、不进日志。
    # 未配置时 generate_image / generate_video 明确报「未配置」，不静默假装成功。
    image_gen_base_url: str = ""
    image_gen_api_key: str = ""
    image_gen_model: str = ""
    video_gen_base_url: str = ""
    video_gen_api_key: str = ""
    video_gen_model: str = ""
    log_level: str = "INFO"
    json_logs: bool = False
    # —— LLM 请求追踪（本地诊断，不进模型上下文）——
    # 默认关闭；`UA_DEBUG=1` 的开发环境默认开启，生产可用 UA_LLM_TRACE=0/1 显式覆盖。
    llm_trace_enabled: bool = False
    llm_trace_dir: Path | None = None
    llm_trace_max_records: int = 500
    llm_trace_max_bytes: int = 50_000_000
    llm_trace_retention_days: int = 14
    llm_trace_max_chars_per_field: int = 100_000
    llm: dict[str, str] = Field(default_factory=dict)

    @property
    def session_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def attachments_dir(self) -> Path:
        return self.attachments_for(self.workspace)

    def attachments_for(self, workspace: Path) -> Path:
        """截图等附件的落盘目录。

        附件引用要能被 agent 以**工作区相对路径** `read_file` 读到（ChatAttachmentStore
        对此有硬断言），所以目录必须落在 workspace 之内：

        - dev / 默认形态：`data_dir`（`<workspace>/.ua`）本来就在工作区内，维持
          `data_dir/attachments` 不变，既有布局与测试全部照旧；
        - 桌面形态：`data_dir` 在 AppData、workspace 与它是兄弟目录，`data_dir/attachments`
          落在工作区外——每次上传都会被"附件目录不在工作区内"拒绝（2026-12-22 桌面版
          真实故障）。这种布局回落到 `workspace/attachments`，引用仍是相对路径，重启后
          也还在。

        放在持久目录而不是临时目录：引用要能被人按相对工作区的路径找回来。
        """
        data = self.data_dir
        try:
            inside = data.resolve().is_relative_to(workspace.resolve())
        except OSError:
            inside = False
        if inside:
            return data / "attachments"
        return workspace / "attachments"

    @property
    def media_frames_dir(self) -> Path:
        """`read_video` 抽帧图片的落盘目录（随数据目录持久化）。

        帧图片以 `ToolImage` 路径进入会话事件，后续请求还会按 `file://` 再读，
        所以不能放临时目录；按调用再分子目录（工具层生成唯一目录名）。
        """
        return self.data_dir / "media" / "frames"

    @property
    def skills_root(self) -> Path:
        return self.skills_dir

    def rebind_workspace(self, workspace: Path) -> None:
        """换 workspace，并把**跟着它走**的路径一起重算。

        目前只有 `memory_file` 一项。记忆属于项目：切过去之后读写都必须落到新项目里，
        否则上一个项目的规矩会被注入到这一个项目的 system 里——那是已经在发生的串用，
        不是理论风险。

        判据是"原文件是否在旧 workspace 里面"。默认配置（`<workspace>/.ua/memory.jsonl`）
        正好是这种形态，所以默认行为就是跟着走。反过来的情况也照顾到了：配置里写了
        **在 workspace 之外**的绝对 `UA_MEMORY_FILE`，那是使用者明确要求"所有项目共用
        一份记忆"，替他搬走比不搬更糟。

        为什么从 `memory_file` 反推相对形态，而不是另外记一份"配置里写的原值"：那份原值
        会和 `memory_file` 变成两个真相，而它们迟早会不一致——有人直接改了 `settings`
        之后，谁都说不清哪个才算数。`relative_to` 是纯字符串运算，反推出来的一定就是
        它自己，拼回去也一定还是同一个相对形态（跨盘符也不例外）。

        `data_dir` 刻意不跟着走：`session_dir` / `attachments_dir` 是进程级数据，
        切换时整批换掉会让前端的会话列表在中途变成另一个项目的会话。

        这条判据与记忆的 `global` 作用域是同一件事的两面：`global` 的长期语义是
        "用户级、跨工作区共享"，而它要求文件**放在工作区之外**（通常是 `UA_DATA_DIR`
        之外的固定路径）。那种文件不满足 `relative_to(previous)`，因此不会被搬走——
        "用户级文件不跟随工作区"这件事不需要额外分支，判据本来就成立。
        本阶段 `global` 只有读语义，没有写入路径（见 `providers/scope.py`）。
        """
        previous = self.workspace
        self.workspace = workspace
        try:
            relative = self.memory_file.relative_to(previous)
        except ValueError:
            return
        self.memory_file = workspace / relative

    def diagnostic_view(self) -> dict[str, object]:
        """脱敏的有效配置诊断视图：只给策略与档位，不给路径/密钥/原始环境。

        字段只取自 `Settings` 已有字段或由它们确定性派生；没有对应配置源的项
        明确写 `unknown` / `not-configured`，不编造、不回显原始环境变量。
        """
        mode = getattr(self.permission, "value", str(self.permission))
        background_policy = (
            "disabled"
            if not self.task_driver
            else "unattended-allowed"
            if self.task_driver_allow_unattended_exec
            else "confirm-required"
        )
        if self.mcp_servers_file is None:
            mcp_status = "not-configured"
        else:
            mcp_status = "configured" if self.mcp_servers_file.exists() else "configured-missing"
        return {
            "runtime_version_source": "unknown",
            "effective_permission_mode": mode,
            "full_auto_no_ask": self.full_auto_no_ask,
            "allow_external_tools": self.allow_external_tools,
            "background_execution_policy": background_policy,
            "scope": self.device_id,
            "model_alias": self.llm.get("UA_LLM_MODEL") or "not-configured",
            "gateway_alias": self.llm.get("UA_LLM_PROVIDER") or "not-configured",
            "effective_context_window": self.context_window,
            "effective_context_window_source": (
                "explicit" if self.context_window > 0 else "not-configured"
            ),
            "output_reserve": _output_reserve(self.max_output_tokens, self.llm),
            "compaction_policy": {
                "compact_at": self.compact_at,
                "compact_keep": self.compact_keep,
                "tool_result_compact_chars": self.tool_result_compact_chars,
            },
            "model_concurrency": self.llm_max_parallel,
            "tool_concurrency": self.tool_max_parallel,
            "mcp_status": mcp_status,
            "voice": {
                "enabled": self.voice_enabled,
                "model_dir": "configured" if self.voice_model_dir else "auto",
                "tts_speaker_id": self.voice_tts_speaker_id,
                "tts_speed": self.voice_tts_speed,
            },
            # 搜索适配：脱敏。不回显 endpoint URL 与密钥值，只显示是否配置 /
            # key 的环境变量名 / 外发授权状态；线上搜索一律 NOT_RUN。
            "web_search": {
                "provider": self.web_search_provider,
                "endpoint": "configured" if self.web_search_endpoint else "not-configured",
                "key_env": self.web_search_key_env or "not-configured",
                "outbound": "authorized" if self.web_search_allow_outbound else "not-authorized",
                "live_status": "NOT_RUN",
            },
        }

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
        budget = _size(
            merged.get("UA_MAX_PROMPT_CHARS"),
            fallback=160_000,
            name="UA_MAX_PROMPT_CHARS",
        )
        window = _size(
            merged.get("UA_LLM_CONTEXT_WINDOW"),
            fallback=0,
            name="UA_LLM_CONTEXT_WINDOW",
        )
        max_output_tokens = _size(
            merged.get("UA_LLM_MAX_OUTPUT_TOKENS"),
            fallback=0,
            name="UA_LLM_MAX_OUTPUT_TOKENS",
        )
        safety_margin_tokens = _size(
            merged.get("UA_LLM_SAFETY_MARGIN_TOKENS"),
            fallback=0,
            name="UA_LLM_SAFETY_MARGIN_TOKENS",
        )
        # P1-3：输出预留吃满窗口时 _clamp_budget 会抛 ConfigError；在还没吃满但
        # 比例失衡时提前告警，避免"小窗口模型照抄大窗口配置"直到发请求才 400。
        reserve = _output_reserve(max_output_tokens, merged)
        if window > 0 and reserve > window * 0.5:
            _LOGGER.warning(
                "配置一致性告警：输出预留 %d token 占窗口 UA_LLM_CONTEXT_WINDOW=%d 的 %.0f%%，"
                "留给输入的空间很小；换小窗口模型时请同步调低 UA_LLM_MAX_OUTPUT_TOKENS/"
                "UA_LLM_MAX_TOKENS",
                reserve,
                window,
                100.0 * reserve / window,
            )
        compact_at = _ratio(merged.get("UA_COMPACT_AT"), fallback=0.6, name="UA_COMPACT_AT")
        compact_keep = _ratio(merged.get("UA_COMPACT_KEEP"), fallback=0.35, name="UA_COMPACT_KEEP")
        if compact_keep >= compact_at:
            # keep >= at 的后果不是"压得勤"而是"每轮都压、压完还超"：保留量比触发线
            # 还大，plan() 会一直选不出可折叠的区间，日志里每轮一条 skipped，上下文不降。
            raise ConfigError(
                f"UA_COMPACT_KEEP={compact_keep} must be smaller than UA_COMPACT_AT={compact_at}"
            )
        tool_result_compact_chars = _nonnegative_int(
            merged.get("UA_TOOL_RESULT_COMPACT_CHARS"),
            fallback=0,
            name="UA_TOOL_RESULT_COMPACT_CHARS",
        )
        tool_result_single_chars = _nonnegative_int(
            merged.get("UA_TOOL_RESULT_SINGLE_CHARS"),
            fallback=6_000,
            name="UA_TOOL_RESULT_SINGLE_CHARS",
        )
        tool_result_batch_chars = _nonnegative_int(
            merged.get("UA_TOOL_RESULT_BATCH_CHARS"),
            fallback=24_000,
            name="UA_TOOL_RESULT_BATCH_CHARS",
        )
        settings = cls(
            workspace=base,
            workspaces=_workspaces(merged.get("UA_WORKSPACES"), base=base),
            data_dir=data_dir,
            skills_dir=_resolve(base, merged.get("UA_SKILLS_DIR", f"{DEFAULT_DATA_DIR}/skills")),
            memory_file=_resolve(
                base, merged.get("UA_MEMORY_FILE", f"{DEFAULT_DATA_DIR}/memory.jsonl")
            ),
            connectors_file=_optional_path(base, merged.get("UA_CONNECTORS_FILE")),
            device_id=(merged.get("UA_DEVICE_ID") or "").strip() or "local",
            mcp_servers_file=_optional_path(
                base, merged.get("UA_MCP_SERVERS_FILE") or f"{DEFAULT_DATA_DIR}/mcp.json"
            ),
            ui_dir=_optional_path(base, merged.get("UA_UI_DIR")) or _default_ui_dir(),
            permission=_permission(merged.get("UA_PERMISSION")),
            experience_extract=_experience_extract(merged.get("UA_EXPERIENCE_EXTRACT")),
            max_steps=int(merged.get("UA_MAX_STEPS") or 24),
            max_prompt_chars=_clamp_budget(
                budget,
                window,
                max_output_tokens=_output_reserve(max_output_tokens, merged),
                safety_margin_tokens=safety_margin_tokens,
            ),
            context_window=window,
            max_output_tokens=max_output_tokens,
            safety_margin_tokens=safety_margin_tokens,
            compact_at=compact_at,
            compact_keep=compact_keep,
            tool_result_compact_chars=tool_result_compact_chars,
            tool_result_single_chars=tool_result_single_chars,
            tool_result_batch_chars=tool_result_batch_chars,
            context_2_0=_bool_env(
                merged.get("UA_CONTEXT_2_0"), default=True, name="UA_CONTEXT_2_0"
            ),
            context_dynamic=_bool_env(
                merged.get("UA_CONTEXT_DYNAMIC"), default=True, name="UA_CONTEXT_DYNAMIC"
            ),
            context_recall=_bool_env(
                merged.get("UA_CONTEXT_RECALL"), default=True, name="UA_CONTEXT_RECALL"
            ),
            task_state_core_chars=_positive_int(
                merged.get("UA_CONTEXT_TASK_STATE_CORE_CHARS"),
                fallback=800,
                name="UA_CONTEXT_TASK_STATE_CORE_CHARS",
            ),
            task_state_dynamic_chars=_positive_int(
                merged.get("UA_CONTEXT_TASK_STATE_DYNAMIC_CHARS"),
                fallback=1_200,
                name="UA_CONTEXT_TASK_STATE_DYNAMIC_CHARS",
            ),
            conservative_window_tokens=_nonnegative_int(
                merged.get("UA_CONTEXT_CONSERVATIVE_WINDOW_TOKENS"),
                fallback=8_192,
                name="UA_CONTEXT_CONSERVATIVE_WINDOW_TOKENS",
            ),
            lightweight_task_ttl_turns=_nonnegative_int(
                merged.get("UA_CONTEXT_LIGHTWEIGHT_TTL_TURNS"),
                fallback=0,
                name="UA_CONTEXT_LIGHTWEIGHT_TTL_TURNS",
            ),
            tool_discovery_threshold=_positive_int(
                merged.get("UA_TOOL_DISCOVERY_THRESHOLD"),
                fallback=32,
                name="UA_TOOL_DISCOVERY_THRESHOLD",
            ),
            split_dynamic_sections=_bool_env(
                merged.get("UA_SPLIT_DYNAMIC_SECTIONS"),
                default=False,
                name="UA_SPLIT_DYNAMIC_SECTIONS",
            ),
            summary_warm_prefix=_bool_env(
                merged.get("UA_SUMMARY_WARM_PREFIX"),
                default=False,
                name="UA_SUMMARY_WARM_PREFIX",
            ),
            approval_timeout_s=float(merged.get("UA_APPROVAL_TIMEOUT") or 300),
            full_auto_no_ask=_bool_env(
                merged.get("UA_FULL_AUTO_NO_ASK"), default=True, name="UA_FULL_AUTO_NO_ASK"
            ),
            allow_external_tools=_bool_env(
                merged.get("UA_ALLOW_EXTERNAL_TOOLS"),
                default=False,
                name="UA_ALLOW_EXTERNAL_TOOLS",
            ),
            task_driver=_bool_env(
                merged.get("UA_TASK_DRIVER"), default=True, name="UA_TASK_DRIVER"
            ),
            task_driver_poll_s=float(merged.get("UA_TASK_DRIVER_POLL_S") or 1.0),
            task_driver_max_concurrent=int(merged.get("UA_TASK_DRIVER_MAX_CONCURRENT") or 1),
            task_driver_allow_unattended_exec=_bool_env(
                merged.get("UA_TASK_DRIVER_ALLOW_UNATTENDED_EXEC"),
                default=False,
                name="UA_TASK_DRIVER_ALLOW_UNATTENDED_EXEC",
            ),
            scheduler_poll_s=_positive_float(
                merged.get("UA_SCHEDULER_POLL_S"),
                fallback=1.0,
                name="UA_SCHEDULER_POLL_S",
            ),
            scheduler_max_history=_positive_int(
                merged.get("UA_SCHEDULER_MAX_HISTORY"),
                fallback=1000,
                name="UA_SCHEDULER_MAX_HISTORY",
            ),
            scheduler_max_pending=_positive_int(
                merged.get("UA_SCHEDULER_MAX_PENDING"),
                fallback=200,
                name="UA_SCHEDULER_MAX_PENDING",
            ),
            event_poll_s=_positive_float(
                merged.get("UA_EVENT_POLL_S"),
                fallback=1.0,
                name="UA_EVENT_POLL_S",
            ),
            event_max_events_per_tick=_positive_int(
                merged.get("UA_EVENT_MAX_EVENTS_PER_TICK"),
                fallback=100,
                name="UA_EVENT_MAX_EVENTS_PER_TICK",
            ),
            event_max_pending=_positive_int(
                merged.get("UA_EVENT_MAX_PENDING"),
                fallback=500,
                name="UA_EVENT_MAX_PENDING",
            ),
            event_max_events=_positive_int(
                merged.get("UA_EVENT_MAX_EVENTS"),
                fallback=1000,
                name="UA_EVENT_MAX_EVENTS",
            ),
            proactive_enabled=_bool_env(
                merged.get("UA_PROACTIVE_ENABLED"), default=True, name="UA_PROACTIVE_ENABLED"
            ),
            proactive_max_model_requests=_positive_int(
                merged.get("UA_PROACTIVE_MAX_MODEL_REQUESTS"),
                fallback=2,
                name="UA_PROACTIVE_MAX_MODEL_REQUESTS",
            ),
            proactive_max_read_queries=_nonnegative_int(
                merged.get("UA_PROACTIVE_MAX_READ_QUERIES"),
                fallback=2,
                name="UA_PROACTIVE_MAX_READ_QUERIES",
            ),
            proactive_total_timeout_s=_positive_float(
                merged.get("UA_PROACTIVE_TOTAL_TIMEOUT_S"),
                fallback=30.0,
                name="UA_PROACTIVE_TOTAL_TIMEOUT_S",
            ),
            proactive_input_token_budget=_positive_int(
                merged.get("UA_PROACTIVE_INPUT_TOKEN_BUDGET"),
                fallback=4096,
                name="UA_PROACTIVE_INPUT_TOKEN_BUDGET",
            ),
            proactive_max_output_tokens=_positive_int(
                merged.get("UA_PROACTIVE_MAX_OUTPUT_TOKENS"),
                fallback=512,
                name="UA_PROACTIVE_MAX_OUTPUT_TOKENS",
            ),
            proactive_daily_suggestion_limit=_nonnegative_int(
                merged.get("UA_PROACTIVE_DAILY_SUGGESTION_LIMIT"),
                fallback=3,
                name="UA_PROACTIVE_DAILY_SUGGESTION_LIMIT",
            ),
            proactive_cooldown_s=_nonnegative_float(
                merged.get("UA_PROACTIVE_COOLDOWN_S"),
                fallback=86400.0,
                name="UA_PROACTIVE_COOLDOWN_S",
            ),
            proactive_rejection_cooldown_s=_nonnegative_float(
                merged.get("UA_PROACTIVE_REJECTION_COOLDOWN_S"),
                fallback=604800.0,
                name="UA_PROACTIVE_REJECTION_COOLDOWN_S",
            ),
            proactive_resolved_retention_s=_nonnegative_float(
                merged.get("UA_PROACTIVE_RESOLVED_RETENTION_S"),
                fallback=604800.0,
                name="UA_PROACTIVE_RESOLVED_RETENTION_S",
            ),
            proactive_dnd_start=_optional_hhmm(
                merged.get("UA_PROACTIVE_DND_START"), name="UA_PROACTIVE_DND_START"
            ),
            proactive_dnd_end=_optional_hhmm(
                merged.get("UA_PROACTIVE_DND_END"), name="UA_PROACTIVE_DND_END"
            ),
            proactive_timezone=_timezone_name(
                merged.get("UA_PROACTIVE_TIMEZONE", "UTC"), name="UA_PROACTIVE_TIMEZONE"
            ),
            proactive_decision_ttl_s=_positive_float(
                merged.get("UA_PROACTIVE_DECISION_TTL_S"),
                fallback=3600.0,
                name="UA_PROACTIVE_DECISION_TTL_S",
            ),
            proactive_trigger_max_age_s=_positive_float(
                merged.get("UA_PROACTIVE_TRIGGER_MAX_AGE_S"),
                fallback=300.0,
                name="UA_PROACTIVE_TRIGGER_MAX_AGE_S",
            ),
            proactive_max_decisions=_positive_int(
                merged.get("UA_PROACTIVE_MAX_DECISIONS"),
                fallback=500,
                name="UA_PROACTIVE_MAX_DECISIONS",
            ),
            proactive_max_budget_entries=_positive_int(
                merged.get("UA_PROACTIVE_MAX_BUDGET_ENTRIES"),
                fallback=200,
                name="UA_PROACTIVE_MAX_BUDGET_ENTRIES",
            ),
            proactive_authorized_refs=_authorized_refs(merged.get("UA_PROACTIVE_AUTHORIZED_REFS")),
            proactive_llm={
                key: value for key, value in merged.items() if key.startswith("UA_PROACTIVE_LLM_")
            },
            heartbeat_enabled=_bool_env(
                merged.get("UA_HEARTBEAT_ENABLED"), default=True, name="UA_HEARTBEAT_ENABLED"
            ),
            heartbeat_min_interval_s=_positive_float(
                merged.get("UA_HEARTBEAT_MIN_INTERVAL_S"),
                fallback=60.0,
                name="UA_HEARTBEAT_MIN_INTERVAL_S",
            ),
            heartbeat_max_interval_s=_positive_float(
                merged.get("UA_HEARTBEAT_MAX_INTERVAL_S"),
                fallback=604_800.0,
                name="UA_HEARTBEAT_MAX_INTERVAL_S",
            ),
            heartbeat_default_interval_s=_positive_float(
                merged.get("UA_HEARTBEAT_DEFAULT_INTERVAL_S"),
                fallback=3_600.0,
                name="UA_HEARTBEAT_DEFAULT_INTERVAL_S",
            ),
            heartbeat_max_check_duration_s=_positive_float(
                merged.get("UA_HEARTBEAT_MAX_CHECK_DURATION_S"),
                fallback=120.0,
                name="UA_HEARTBEAT_MAX_CHECK_DURATION_S",
            ),
            heartbeat_max_tokens_per_check=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_TOKENS_PER_CHECK"),
                fallback=32_000,
                name="UA_HEARTBEAT_MAX_TOKENS_PER_CHECK",
            ),
            heartbeat_max_tokens_per_day=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_TOKENS_PER_DAY"),
                fallback=200_000,
                name="UA_HEARTBEAT_MAX_TOKENS_PER_DAY",
            ),
            heartbeat_max_checks_per_day=_nonnegative_int(
                merged.get("UA_HEARTBEAT_MAX_CHECKS_PER_DAY"),
                fallback=48,
                name="UA_HEARTBEAT_MAX_CHECKS_PER_DAY",
            ),
            heartbeat_max_concurrent_checks=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_CONCURRENT_CHECKS"),
                fallback=1,
                name="UA_HEARTBEAT_MAX_CONCURRENT_CHECKS",
            ),
            heartbeat_resource_policy=(merged.get("UA_HEARTBEAT_RESOURCE_POLICY") or "dynamic")
            .strip()
            .lower(),
            heartbeat_max_history_per_task=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_HISTORY_PER_TASK"),
                fallback=50,
                name="UA_HEARTBEAT_MAX_HISTORY_PER_TASK",
            ),
            heartbeat_max_history=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_HISTORY"),
                fallback=2_000,
                name="UA_HEARTBEAT_MAX_HISTORY",
            ),
            heartbeat_max_changes_per_task=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_CHANGES_PER_TASK"),
                fallback=100,
                name="UA_HEARTBEAT_MAX_CHANGES_PER_TASK",
            ),
            heartbeat_max_tasks=_positive_int(
                merged.get("UA_HEARTBEAT_MAX_TASKS"),
                fallback=200,
                name="UA_HEARTBEAT_MAX_TASKS",
            ),
            heartbeat_notification_daily_limit=_nonnegative_int(
                merged.get("UA_HEARTBEAT_NOTIFICATION_DAILY_LIMIT"),
                fallback=3,
                name="UA_HEARTBEAT_NOTIFICATION_DAILY_LIMIT",
            ),
            heartbeat_notification_cooldown_s=_nonnegative_float(
                merged.get("UA_HEARTBEAT_NOTIFICATION_COOLDOWN_S"),
                fallback=86_400.0,
                name="UA_HEARTBEAT_NOTIFICATION_COOLDOWN_S",
            ),
            heartbeat_dnd_start=_optional_hhmm(
                merged.get("UA_HEARTBEAT_DND_START"), name="UA_HEARTBEAT_DND_START"
            ),
            heartbeat_dnd_end=_optional_hhmm(
                merged.get("UA_HEARTBEAT_DND_END"), name="UA_HEARTBEAT_DND_END"
            ),
            heartbeat_timezone=_timezone_name(
                merged.get("UA_HEARTBEAT_TIMEZONE", "UTC"), name="UA_HEARTBEAT_TIMEZONE"
            ),
            turn_timeout_s=_optional_seconds(
                merged.get("UA_TURN_TIMEOUT_S"), name="UA_TURN_TIMEOUT_S"
            ),
            llm_request_timeout_s=_optional_seconds(
                merged.get("UA_LLM_REQUEST_TIMEOUT_S"), name="UA_LLM_REQUEST_TIMEOUT_S"
            ),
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
            mobile_vision_enumerate_max_tokens=int(
                merged.get("UA_MOBILE_VISION_ENUMERATE_MAX_TOKENS")
                or merged.get("UA_MOBILE_VISION_MAX_TOKENS")
                or 1536
            ),
            mobile_vision_session_header=(
                merged.get("UA_MOBILE_VISION_SESSION_HEADER") or ""
            ).strip(),
            mobile_vision_auto=_bool_env(
                merged.get("UA_MOBILE_VISION_AUTO"),
                default=False,
                name="UA_MOBILE_VISION_AUTO",
            ),
            llm_images=_bool_env(merged.get("UA_LLM_IMAGES"), default=False, name="UA_LLM_IMAGES"),
            media_max_image_bytes=max(
                1, int(merged.get("UA_MEDIA_MAX_IMAGE_BYTES") or 5 * 1024 * 1024)
            ),
            media_max_video_bytes=max(
                1, int(merged.get("UA_MEDIA_MAX_VIDEO_BYTES") or 100 * 1024 * 1024)
            ),
            media_max_video_frames=max(1, int(merged.get("UA_MEDIA_MAX_VIDEO_FRAMES") or 6)),
            remember_approvals=_bool_env(
                merged.get("UA_REMEMBER_APPROVALS"), default=True, name="UA_REMEMBER_APPROVALS"
            ),
            spill_max_inline_chars=int(merged.get("UA_SPILL_MAX_INLINE_CHARS") or 6_000),
            shell_max_output_chars=int(merged.get("UA_SHELL_MAX_OUTPUT_CHARS") or 120_000),
            shell_max_jobs=int(merged.get("UA_SHELL_MAX_JOBS") or 8),
            shell_sandbox=_shell_sandbox(merged),
            subagent_max_parallel=max(1, int(merged.get("UA_SUBAGENT_MAX_PARALLEL") or 3)),
            tool_max_parallel=max(0, int(merged.get("UA_TOOL_MAX_PARALLEL") or 0)),
            llm_max_parallel=max(0, int(merged.get("UA_LLM_MAX_PARALLEL") or 0)),
            web_provider=(merged.get("UA_WEB_PROVIDER") or "http").strip(),
            web_timeout_s=float(merged.get("UA_WEB_TIMEOUT") or 8.0),
            web_max_chars=int(merged.get("UA_WEB_MAX_CHARS") or 8_000),
            web_user_agent=(
                merged.get("UA_WEB_USER_AGENT") or "Mozilla/5.0 (compatible; UniversalAgent/0.1)"
            ).strip(),
            web_allow_private=_bool_env(
                merged.get("UA_WEB_ALLOW_PRIVATE"),
                default=False,
                name="UA_WEB_ALLOW_PRIVATE",
            ),
            web_search_provider=(merged.get("UA_WEB_SEARCH_PROVIDER") or "local").strip().lower(),
            web_search_endpoint=(merged.get("UA_WEB_SEARCH_ENDPOINT") or "").strip(),
            web_search_key_env=(merged.get("UA_WEB_SEARCH_KEY_ENV") or "").strip(),
            web_search_timeout_s=_positive_float(
                merged.get("UA_WEB_SEARCH_TIMEOUT"),
                fallback=8.0,
                name="UA_WEB_SEARCH_TIMEOUT",
            ),
            web_search_max_results=max(
                1,
                min(int(merged.get("UA_WEB_SEARCH_MAX_RESULTS") or 5), 10),
            ),
            web_search_allow_outbound=_bool_env(
                merged.get("UA_WEB_SEARCH_ALLOW_OUTBOUND"),
                default=False,
                name="UA_WEB_SEARCH_ALLOW_OUTBOUND",
            ),
            music_provider=(merged.get("UA_MUSIC_PROVIDER") or "off").strip().lower(),
            news_provider=(merged.get("UA_NEWS_PROVIDER") or "rss").strip().lower(),
            news_feeds=tuple(
                part.strip().lower()
                for part in (merged.get("UA_NEWS_FEEDS") or "").split(",")
                if part.strip()
            ),
            news_days=int(merged.get("UA_NEWS_DAYS") or 7),
            news_limit=int(merged.get("UA_NEWS_LIMIT") or 10),
            news_timeout_s=float(merged.get("UA_NEWS_TIMEOUT") or 12.0),
            voice_enabled=_bool_env(
                merged.get("UA_VOICE_ENABLED"), default=False, name="UA_VOICE_ENABLED"
            ),
            voice_model_dir=(merged.get("UA_VOICE_MODEL_DIR") or "").strip(),
            voice_asr_dir=(merged.get("UA_VOICE_ASR_DIR") or "").strip(),
            voice_tts_dir=(merged.get("UA_VOICE_TTS_DIR") or "").strip(),
            voice_tts_speaker_id=_nonnegative_int(
                merged.get("UA_VOICE_TTS_SPEAKER_ID"),
                fallback=0,
                name="UA_VOICE_TTS_SPEAKER_ID",
            ),
            voice_tts_speed=_voice_speed(merged.get("UA_VOICE_TTS_SPEED")),
            image_gen_base_url=(merged.get("UA_IMAGE_GEN_BASE_URL") or "").strip(),
            image_gen_api_key=(merged.get("UA_IMAGE_GEN_API_KEY") or "").strip(),
            image_gen_model=(merged.get("UA_IMAGE_GEN_MODEL") or "").strip(),
            video_gen_base_url=(merged.get("UA_VIDEO_GEN_BASE_URL") or "").strip(),
            video_gen_api_key=(merged.get("UA_VIDEO_GEN_API_KEY") or "").strip(),
            video_gen_model=(merged.get("UA_VIDEO_GEN_MODEL") or "").strip(),
            log_level=merged.get("UA_LOG_LEVEL", "INFO"),
            json_logs=_bool_env(merged.get("UA_JSON_LOGS"), default=False, name="UA_JSON_LOGS"),
            llm_trace_enabled=_bool_env(
                merged.get("UA_LLM_TRACE"),
                default=_bool_env(merged.get("UA_DEBUG"), default=False, name="UA_DEBUG"),
                name="UA_LLM_TRACE",
            ),
            llm_trace_dir=(
                _resolve(base, str(merged["UA_LLM_TRACE_DIR"]))
                if merged.get("UA_LLM_TRACE_DIR")
                else None
            ),
            llm_trace_max_records=max(1, int(merged.get("UA_LLM_TRACE_MAX_RECORDS") or 500)),
            llm_trace_max_bytes=max(
                100_000, int(merged.get("UA_LLM_TRACE_MAX_BYTES") or 50_000_000)
            ),
            llm_trace_retention_days=max(1, int(merged.get("UA_LLM_TRACE_RETENTION_DAYS") or 14)),
            llm_trace_max_chars_per_field=max(
                2_000, int(merged.get("UA_LLM_TRACE_MAX_CHARS") or 100_000)
            ),
            env_file=base / ".env",
            llm={key: value for key, value in merged.items() if key.startswith("UA_LLM_")},
        )
        if settings.event_max_pending > settings.event_max_events:
            raise ConfigError("UA_EVENT_MAX_PENDING must be <= UA_EVENT_MAX_EVENTS")
        if (settings.proactive_dnd_start is None) != (settings.proactive_dnd_end is None):
            raise ConfigError(
                "UA_PROACTIVE_DND_START and UA_PROACTIVE_DND_END must be configured together"
            )
        if settings.heartbeat_min_interval_s > settings.heartbeat_max_interval_s:
            raise ConfigError("UA_HEARTBEAT_MIN_INTERVAL_S must be <= UA_HEARTBEAT_MAX_INTERVAL_S")
        if not (
            settings.heartbeat_min_interval_s
            <= settings.heartbeat_default_interval_s
            <= settings.heartbeat_max_interval_s
        ):
            raise ConfigError(
                "UA_HEARTBEAT_DEFAULT_INTERVAL_S must be within "
                "[UA_HEARTBEAT_MIN_INTERVAL_S, UA_HEARTBEAT_MAX_INTERVAL_S]"
            )
        if (settings.heartbeat_dnd_start is None) != (settings.heartbeat_dnd_end is None):
            raise ConfigError(
                "UA_HEARTBEAT_DND_START and UA_HEARTBEAT_DND_END must be configured together"
            )
        if settings.heartbeat_resource_policy not in {"yield", "parallel", "dynamic"}:
            raise ConfigError(
                "UA_HEARTBEAT_RESOURCE_POLICY must be one of yield, parallel, dynamic"
            )
        if settings.web_search_provider not in {"local", "http", "none"}:
            raise ConfigError(
                f"invalid UA_WEB_SEARCH_PROVIDER={settings.web_search_provider!r}; "
                "expected one of ['local', 'http', 'none']"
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
    if not _bool_env(env.get("UA_MOCK_WORLD"), default=True, name="UA_MOCK_WORLD"):
        return "off"
    return "mock"


def _shell_sandbox(env: Mapping[str, str]) -> str:
    """`UA_SHELL_SANDBOX=off|subagent|always`（默认 `subagent`）。

    非法值**启动即失败**，与 `_mobile_world` 同口径：写错一个字符若静默落回 off，
    子代理命令会在没有任何提示的情况下裸跑——这正是沙箱要防的。
    """
    raw = (env.get("UA_SHELL_SANDBOX") or "subagent").strip().lower()
    if raw not in {"off", "subagent", "always"}:
        raise ConfigError(
            f"invalid UA_SHELL_SANDBOX={raw!r}; expected one of ['always', 'off', 'subagent']"
        )
    return raw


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


_SIZE_UNIT = {"k": 1_000, "m": 1_000_000}


def _size(raw: str | None, *, fallback: int, name: str) -> int:
    """`300k` / `0.6m` / `300000` → 整数。

    支持档位写法的理由不是省几个零：`.env` 里 `300000` 和 `600000` 一眼分不出差多少，
    而这两个值决定每轮请求的费用与延迟。写错单位（把 m 当 k）必须报错，
    不能静默按一个"差不多"的数跑满一个月账单。
    """
    text = (raw or "").strip().lower().replace("_", "").replace(",", "")
    if not text:
        return fallback
    scale = 1
    if text[-1] in _SIZE_UNIT:
        scale = _SIZE_UNIT[text[-1]]
        text = text[:-1]
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected e.g. 300k / 0.6m / 300000") from exc
    if value <= 0:
        raise ConfigError(f"invalid {name}={raw!r}; must be positive")
    return int(value * scale)


def _optional_seconds(raw: str | None, *, name: str) -> float | None:
    """可选的"秒数"配置：缺失 / 空 / `<= 0` 一律 = **关闭**（`None`）。

    为什么不把 0 或负数当"立刻超时"：那会让一次手滑的 `UA_TURN_TIMEOUT_S=0`
    变成"所有请求秒失败"，而写这个值的人几乎一定是想"别管它"。反过来说，
    真想要硬上限的人填的是一个正数，静默变成"关"会让一个他以为打开了的保护
    悄悄失效——所以**写坏了（非数字）启动即失败**，不猜。
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a positive number of seconds") from exc
    return value if value > 0 else None


def _ratio(raw: str | None, *, fallback: float, name: str) -> float:
    text = (raw or "").strip()
    if not text:
        return fallback
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a fraction like 0.6") from exc
    if not 0 < value < 1:
        raise ConfigError(f"invalid {name}={raw!r}; must be strictly between 0 and 1")
    return value


_DEFAULT_OUTPUT_RESERVE = 2_048
_DEFAULT_SAFETY_RATIO = 0.05


def _output_reserve(max_output_tokens: int, env: Mapping[str, str]) -> int:
    """实际用于夹取的输出预留 token 数（D9）。

    显式 `UA_LLM_MAX_OUTPUT_TOKENS` 优先；未配时沿用现有 `max_tokens`
    （`UA_LLM_MAX_TOKENS`，缺省 2048）。解析失败不在配置夹取这一层抛错——
    `LlmRegistry.from_env` 会报出真正的 `UA_LLM_MAX_TOKENS` 错误，这里只需给出
    一个安全的默认预留。
    """
    if max_output_tokens > 0:
        return max_output_tokens
    raw = (env.get("UA_LLM_MAX_TOKENS") or "").strip()
    if not raw:
        return _DEFAULT_OUTPUT_RESERVE
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_OUTPUT_RESERVE
    return value if value > 0 else _DEFAULT_OUTPUT_RESERVE


def _clamp_budget(
    budget: int,
    window: int,
    *,
    max_output_tokens: int = 0,
    safety_margin_tokens: int = 0,
) -> int:
    """把字符预算夹到"token 意义上真正可用"的范围内（M18）。

    旧实现 `min(budget, window)` 拿字符数与 token 数直接比大小，隐含"1 字符 = 1 token"：
    对代码/英文偏紧（1 token 通常装 3~4 字符），声明 32k 窗口时 160k 字符的预算被压到
    32k 字符（≈13k token），只用了四成容量。现在先把窗口换成**输入 token 预算**
    （扣掉输出预留与安全余量，口径完全复用 `effective_input_budget`），再用与 token
    估算同源的 CJK 感知换算折回**保守**字符上限（`tokens_to_chars`，默认按全中文
    1 字/token），最后与用户配置取小——夹取方向只往下、不往上抬用户预算。

    为什么不再乘 `CHARS_PER_TOKEN=2.5`：`TokenMeter` 对汉字按 1 字/token 计，
    配置按 2.5 折算会让全中文场景的字符门限在 token 意义上偏松约 2.5 倍（P2-05），
    字符裁剪与 token 闸门/压缩阈值打架。按最坏情况（全中文）折算则任何混合文本
    都不会超 token 预算。

    未声明窗口（`window <= 0`）时与旧实现逐字一致：直接返回用户配置。
    预留 + 余量吃满窗口（`decision.enabled=False` 或输入预算非正）时**抛
    `ConfigError`**：旧实现静默返回 0，导致 `max_prompt_chars=0` 裁光历史且 token
    闸门 `enabled=False`，用户看不出配置已经不可用（P3-03）。
    """
    if window <= 0:
        return budget
    cap = ModelCapability(
        context_window=window,
        max_output_tokens=max_output_tokens or None,
        source="explicit",
        note="from settings budget clamp",
    )
    requested = max_output_tokens if max_output_tokens > 0 else _DEFAULT_OUTPUT_RESERVE
    ratio = safety_margin_tokens / window if safety_margin_tokens > 0 else _DEFAULT_SAFETY_RATIO
    decision = effective_input_budget(cap, requested_output=requested, safety_ratio=ratio)
    if not decision.enabled or decision.input_budget <= 0:
        raise ConfigError(
            f"UA_LLM_CONTEXT_WINDOW={window} is too small: output reserve "
            f"{decision.output_reserve} + safety margin {decision.safety_margin} leaves no "
            f"room for input ({decision.reason}); lower UA_LLM_MAX_OUTPUT_TOKENS/"
            f"UA_LLM_MAX_TOKENS or raise UA_LLM_CONTEXT_WINDOW"
        )
    return min(budget, tokens_to_chars(decision.input_budget))


def refresh_model_budget(settings: Settings, env: Mapping[str, str]) -> Settings:
    """按新的模型环境重算与窗口/预算相关的 Settings 字段（M20）。

    只重算 `context_window` / `max_prompt_chars` / `max_output_tokens` /
    `safety_margin_tokens` 四项；**不用 `Settings.load()` 全量重建**——那样会把
    workspace、数据目录、权限档位一起换掉，而"改个模型或窗口"不该有换工作区的副作用。
    解析口径与 `Settings.load()` 同源（同一个 `_size` / `_clamp_budget`），
    不存在"启动一套、热更新另一套"的两份账。
    """
    window = _size(
        env.get("UA_LLM_CONTEXT_WINDOW"),
        fallback=0,
        name="UA_LLM_CONTEXT_WINDOW",
    )
    budget = _size(
        env.get("UA_MAX_PROMPT_CHARS"),
        # 缺这个键时保持现有预算，不回落 160_000：旧实现会在只改模型的 PATCH 里
        # 把用户已调过的预算静默重置成默认值（P3-03）。生产 `_llm_env()` 含文件值，
        # 这条主要防 API 局部更新或程序化构造的 Settings 被重置。
        fallback=settings.max_prompt_chars,
        name="UA_MAX_PROMPT_CHARS",
    )
    max_output_tokens = _size(
        env.get("UA_LLM_MAX_OUTPUT_TOKENS"),
        fallback=0,
        name="UA_LLM_MAX_OUTPUT_TOKENS",
    )
    safety_margin_tokens = _size(
        env.get("UA_LLM_SAFETY_MARGIN_TOKENS"),
        fallback=0,
        name="UA_LLM_SAFETY_MARGIN_TOKENS",
    )
    return settings.model_copy(
        update={
            "context_window": window,
            "max_prompt_chars": _clamp_budget(
                budget,
                window,
                max_output_tokens=_output_reserve(max_output_tokens, env),
                safety_margin_tokens=safety_margin_tokens,
            ),
            "max_output_tokens": max_output_tokens,
            "safety_margin_tokens": safety_margin_tokens,
        }
    )


def _positive_float(raw: str | None, *, fallback: float, name: str) -> float:
    """解析正浮点配置；空值回落默认，非法值启动即失败（不静默降级）。"""
    if raw is None or not raw.strip():
        return fallback
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"invalid {name}={raw!r}; expected a positive number")
    return value


def _positive_int(raw: str | None, *, fallback: int, name: str) -> int:
    """解析正整数配置；空值回落默认，非法值启动即失败（不静默降级）。"""
    if raw is None or not raw.strip():
        return fallback
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a positive integer") from exc
    if value < 1:
        raise ConfigError(f"invalid {name}={raw!r}; expected a positive integer")
    return value


def _voice_speed(raw: str | None) -> float:
    """`UA_VOICE_TTS_SPEED`：默认 1.0，必须落在 [0.5, 2.0]，非法值启动即失败。"""
    value = _positive_float(raw, fallback=1.0, name="UA_VOICE_TTS_SPEED")
    if not 0.5 <= value <= 2.0:
        raise ConfigError("UA_VOICE_TTS_SPEED must be within [0.5, 2.0]")
    return value


def _nonnegative_int(raw: str | None, *, fallback: int, name: str) -> int:
    """解析非负整数配置（0 有语义，例如关闭只读查询或每日建议上限）。"""
    if raw is None or not raw.strip():
        return fallback
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a non-negative integer") from exc
    if value < 0:
        raise ConfigError(f"invalid {name}={raw!r}; expected a non-negative integer")
    return value


def _nonnegative_float(raw: str | None, *, fallback: float, name: str) -> float:
    """解析非负浮点配置（0 表示关闭该窗口/冷却，不允许 NaN/Inf）。"""
    if raw is None or not raw.strip():
        return fallback
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected a non-negative number") from exc
    if not math.isfinite(value) or value < 0:
        raise ConfigError(f"invalid {name}={raw!r}; expected a non-negative number")
    return value


_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _optional_hhmm(raw: str | None, *, name: str) -> str | None:
    """解析可选的本地时间 `HH:MM`；非法格式启动即失败，不静默忽略免打扰。"""
    text = (raw or "").strip()
    if not text:
        return None
    if not _HHMM_RE.match(text):
        raise ConfigError(f"invalid {name}={raw!r}; expected HH:MM (00:00-23:59)")
    return text


def _timezone_name(raw: str | None, *, name: str) -> str:
    """校验 IANA 时区名；未知时区启动即失败（否则免打扰窗口会按错误时间生效）。"""
    from universal_agent.kernel.clock import resolve_timezone

    text = (raw or "").strip() or "UTC"
    try:
        resolve_timezone(text)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; unknown timezone") from exc
    return text


def _authorized_refs(raw: str | None) -> tuple[str, ...]:
    """解析逗号分隔的主动执行授权引用（去空白、去重、限长）。"""
    refs: list[str] = []
    for part in (raw or "").split(","):
        ref = part.strip()
        if not ref:
            continue
        if len(ref) > 128:
            raise ConfigError(
                "invalid UA_PROACTIVE_AUTHORIZED_REFS entry: ref too long (max 128 chars)"
            )
        if ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _resolve(base: Path, raw: str) -> Path:
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _workspaces(raw: str | None, *, base: Path) -> tuple[Path, ...]:
    """解析 `UA_WORKSPACES`：用 os.pathsep 分隔（Windows 是 `;`，路径里有 `:`）。

    只做解析和去重，不在这里过滤不存在的目录：配置里列一个暂时不可用的盘符是常事，
    切换时再明确报错，比启动时静默丢掉用户配置好。
    """
    if not raw:
        return ()
    seen: set[Path] = set()
    result: list[Path] = []
    for part in raw.split(os.pathsep):
        text = part.strip()
        if not text:
            continue
        path = _resolve(base, text).resolve()
        if path not in seen:
            seen.add(path)
            result.append(path)
    return tuple(result)


def _default_ui_dir() -> Path | None:
    """源码运行时指向 `<repo>/frontend/dist`；安装态找不到就返回 None，不报错。

    前端未构建时 API 必须照常可用——否则"我只想跑个 CLI"会被一个缺目录卡住。
    """
    # 本文件在 <repo>/src/universal_agent/config/ 下：
    # parents[2] 是 <repo>/src，parents[3] 才是仓库根。
    candidate = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    return candidate if candidate.is_dir() else None


def _optional_path(base: Path, raw: str | None) -> Path | None:
    return _resolve(base, raw) if raw else None


def _permission(raw: str | None) -> PermissionMode:
    if not raw:
        return PermissionMode.ALLOW
    try:
        return PermissionMode(raw)
    except ValueError as exc:
        raise ConfigError(
            f"invalid UA_PERMISSION={raw!r}; expected one of "
            f"{[mode.value for mode in PermissionMode]}"
        ) from exc


def _experience_extract(raw: str | None) -> str:
    """`UA_EXPERIENCE_EXTRACT=off|allow|ask`，只做归一化，**不校验成员资格**。

    认识的三个值定义在 `agent.context.experience.watch.MODES`（那里是唯一真相），
    而这里够不到它：`config` 的分层坐标在 `context` 之下，
    import 过来就是一条逆流边。校验放在装配层（`Runtime.create`）——那里本来就在
    最高坐标上，看得见两边，而且**启动时**就炸，比等到第一次请求才炸好得多。

    拼错不静默退回 `off`：用户把 `allow` 写成 `alow` 之后，现象是"开了但好像没生效"，
    而这条链路每一条路径都只在后台留一行日志——这种错能埋很久。
    """
    return (raw or "off").strip().lower() or "off"
