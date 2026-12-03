"""扩展层：Skill / MCP / Connector 都从这里接入，Agent Core 不认识它们。"""

from universal_agent.extensions.connector import ConnectorSpec, HttpConnector, load_connector
from universal_agent.extensions.mcp import (
    McpCallResult,
    McpError,
    McpStdioClient,
    McpTimeout,
    McpToolInfo,
    build_tool_definitions,
)
from universal_agent.extensions.skill import (
    Skill,
    SkillError,
    SkillRegistry,
    SkillSource,
    parse_skill_markdown,
)

__all__ = [
    "ConnectorSpec",
    "HttpConnector",
    "McpCallResult",
    "McpError",
    "McpStdioClient",
    "McpTimeout",
    "McpToolInfo",
    "Skill",
    "SkillError",
    "SkillRegistry",
    "SkillSource",
    "build_tool_definitions",
    "load_connector",
    "parse_skill_markdown",
]
