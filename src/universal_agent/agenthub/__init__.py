"""智能体发现层（Agent Hub）：本机外部编码 CLI 的只读探测与启用管理。

只做发现与登记，不启动外部智能体、不读取任何登录凭据；执行适配器留到 M1。
"""

from __future__ import annotations

from universal_agent.agenthub.catalog import BUILTIN_AGENTS, AgentSpec
from universal_agent.agenthub.discovery import (
    EMBEDDED_BIN_DIR_NAME,
    ensure_embedded_cli_shims,
    extra_bin_dirs,
    find_executable,
    find_workbuddy_embedded_cli,
    parse_command,
    probe_custom,
    probe_spec,
    probe_version,
)
from universal_agent.agenthub.store import (
    AGENT_HUB_FILE_NAME,
    AgentHubError,
    AgentHubStore,
    AgentInvalid,
    AgentNotCustom,
    AgentNotFound,
    AgentUnavailable,
)

__all__ = [
    "AGENT_HUB_FILE_NAME",
    "BUILTIN_AGENTS",
    "EMBEDDED_BIN_DIR_NAME",
    "AgentHubError",
    "AgentHubStore",
    "AgentInvalid",
    "AgentNotCustom",
    "AgentNotFound",
    "AgentSpec",
    "AgentUnavailable",
    "ensure_embedded_cli_shims",
    "extra_bin_dirs",
    "find_executable",
    "find_workbuddy_embedded_cli",
    "parse_command",
    "probe_custom",
    "probe_spec",
    "probe_version",
]
