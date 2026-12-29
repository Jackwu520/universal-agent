"""内置智能体发现白名单。

这里只是「本机装了哪些编码 CLI」的候选清单与常见配置位置，不包含任何启动参数或
凭据读取逻辑。`detect` 用于界面展示；真正的调用适配器（M1）会按版本再做能力探测。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """一个可被发现的智能体条目。"""

    id: str
    name: str
    vendor: str
    description: str
    # 可执行文件名候选（按顺序用 which 探测）。
    executables: tuple[str, ...]
    # 相对用户主目录的配置位置（只看是否存在，不读取内容）。
    config_paths: tuple[str, ...] = ()
    # 能力标签（界面展示；M1 适配器以实际能力探测为准）。
    capabilities: tuple[str, ...] = ()
    # 期望的交互协议：stream-json / json / pty。
    protocol: str = "pty"


BUILTIN_AGENTS: tuple[AgentSpec, ...] = (
    AgentSpec(
        id="claude-code",
        name="Claude Code",
        vendor="Anthropic",
        description="终端内工作的编码智能体，支持无头流式输出与 MCP。",
        executables=("claude",),
        config_paths=(".claude",),
        capabilities=("headless", "stream-json", "mcp"),
        protocol="stream-json",
    ),
    AgentSpec(
        id="codex",
        name="Codex",
        vendor="OpenAI",
        description="OpenAI 的终端编码智能体，支持非交互执行与 JSON 事件。",
        executables=("codex",),
        config_paths=(".codex",),
        capabilities=("headless", "json"),
        protocol="json",
    ),
    AgentSpec(
        id="gemini-cli",
        name="Gemini CLI",
        vendor="Google",
        description="Gemini 终端编码智能体，支持非交互与流式输出。",
        executables=("gemini",),
        config_paths=(".gemini",),
        capabilities=("headless", "stream-json"),
        protocol="stream-json",
    ),
    AgentSpec(
        id="qwen-code",
        name="Qwen Code",
        vendor="Qwen",
        description="Qwen 终端编码智能体（Qwen Code CLI）。",
        executables=("qwen",),
        config_paths=(".qwen",),
        capabilities=("headless", "stream-json"),
        protocol="stream-json",
    ),
    AgentSpec(
        id="kimi-cli",
        name="Kimi CLI",
        vendor="Moonshot",
        description="Kimi 终端编码智能体。",
        executables=("kimi",),
        config_paths=(".kimi",),
        capabilities=("pty",),
        protocol="pty",
    ),
    AgentSpec(
        id="hermes",
        name="Hermes",
        vendor="Hermes",
        description="Hermes 智能体 CLI（若本机已安装；默认按终端交互接入）。",
        executables=("hermes",),
        config_paths=(".hermes",),
        capabilities=("pty",),
        protocol="pty",
    ),
    AgentSpec(
        id="opencode",
        name="OpenCode",
        vendor="OpenCode",
        description="开源的终端编码智能体，支持无头运行与 JSON 输出。",
        executables=("opencode",),
        config_paths=(".config/opencode", ".opencode"),
        capabilities=("headless", "json"),
        protocol="json",
    ),
    AgentSpec(
        id="aider",
        name="Aider",
        vendor="Aider",
        description="基于终端的结对编程智能体，以交互会话为主。",
        executables=("aider",),
        config_paths=(".aider.conf.yml", ".aider"),
        capabilities=("pty",),
        protocol="pty",
    ),
    AgentSpec(
        id="cursor-cli",
        name="Cursor CLI",
        vendor="Cursor",
        description="Cursor 的终端智能体（cursor-agent）。",
        executables=("cursor-agent",),
        config_paths=(".cursor",),
        capabilities=("headless",),
        protocol="stream-json",
    ),
    AgentSpec(
        id="copilot-cli",
        name="Copilot CLI",
        vendor="GitHub",
        description="GitHub Copilot 的终端智能体。",
        executables=("copilot",),
        config_paths=(".copilot", ".config/github-copilot"),
        capabilities=("headless",),
        protocol="json",
    ),
    AgentSpec(
        id="codebuddy",
        name="CodeBuddy（WorkBuddy）",
        vendor="Tencent",
        description="腾讯 CodeBuddy / WorkBuddy 的终端智能体 CLI（命令 codebuddy，别名 cbc）。",
        executables=("codebuddy", "cbc"),
        config_paths=(".codebuddy", ".workbuddy"),
        capabilities=("pty",),
        protocol="pty",
    ),
)

__all__ = ["BUILTIN_AGENTS", "AgentSpec"]
