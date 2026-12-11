# SPEC：agent/extensions — Skill / MCP / Connector 接入点

> 源码快照 2026-12-11 · 4 个模块文件 · 依赖：kernel/llm/policy/execution/tools/runtime（runtime 仅为 ContextSource 协议）。
> 接入方式：**注册工具 + 注入 prompt**，不通过修改 Agent Loop。

---

## 1. 模块目标
把外部能力（SKILL.md 指令包、MCP stdio server、HTTP Connector）统一变成 `ToolDefinition` 与 ContextSource，供 Agent 使用。

## 2. 职责范围
- `skill.py`：`Skill` / `SkillRegistry` / `SkillSource`（激活的技能进 system + 收窄工具）
- `skill_install.py`：让模型自己下载安装 SKILL.md（只允许 https、大小上限）
- `mcp.py`：`McpStdioClient`（JSON-RPC over stdio）+ `build_tool_definitions`（图片落盘）
- `connector.py`：`HttpConnector` 声明式无状态 HTTP → 工具包

## 3. 非职责范围
- 不修改 Agent Loop（扩展靠注册生效）
- 不判权限（危险等级在 ToolDefinition，判定在 Policy）
- 不依赖 product

## 4. 当前实现（源码核实）
文件：`skill.py`（Skill/Registry/Source + frontmatter 解析）、`skill_install.py`（build_skill_tools + https 校验）、`mcp.py`（677 行，McpStdioClient + 工具转换 + 环境变量展开）、`connector.py`（HttpConnector + load_connector）。

测试：`tests/test_extensions.py`(22)、`test_skill_install.py`、`test_mcp_wiring.py`、`test_agents_md.py`（SkillSource 组合）。

## 5. 目标能力
保持现状；MCP 改参场景需 `tools/pre-execute` 生产 handler（G6/P1）——扩展本身不改。

## 6. 现有类清单
`SkillError`·`Skill`·`_Frontmatter`·`SkillLoadError`·`SkillRegistry`·`SkillSource`·`InstallSkillArgs`·`ConnectorError`·`HttpToolSpec`·`ConnectorSpec`·`HttpConnector`·`McpError`·`McpTimeout`·`McpToolInfo`·`McpImagePayload`·`McpCallResult`·`McpStdioClient`·`McpToolArgs`·`McpServerSpec`。

## 7. 候选新增类
无。

## 8. 需要调整职责的类
全部 **KEEP**。这是成熟的接入层，本轮不调整职责。

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `SkillRegistry.load_dir` | `classmethod(root) -> SkillRegistry` | 加载 `<root>/<skill>/SKILL.md`（frontmatter 只支持 key:value 与逗号列表） | Runtime.create | 加载失败记 SkillLoadError 不致命（D-051） | test_extensions | KEEP |
| `SkillSource.activate` | `(name) -> Skill` | 激活技能，注入 system 并收窄工具 | Skill 工具 / matched | — | test_extensions | KEEP |
| `SkillSource.filter_tools` | `(available) -> list[str]` | 技能声明 tools 时取交集（glob） | Agent._tool_specs 经 sources | — | test_extensions | KEEP |
| `parse_skill_markdown` | `(source, *, origin=None) -> Skill` | 解析 SKILL.md | Registry.load_dir | 解析错误 → SkillLoadError | test_extensions | KEEP |
| `build_skill_tools` | `(registry, *, fetch=None) -> list[ToolDefinition]` | 暴露安装工具；fetch 仅为测试替换网络步 | Runtime.create | 只允许 https、大小上限 | test_skill_install | KEEP |
| `McpStdioClient.start/close` | `async () -> None` | 起/关 MCP 子进程 | Runtime.create / close | 超时 → McpTimeout | test_mcp_wiring | KEEP |
| `McpStdioClient.list_tools` | `async () -> list[McpToolInfo]` | 跟随 nextCursor 翻页 | load_mcp_server | — | test_mcp_wiring | KEEP |
| `build_tool_definitions` | `(client, tools, *, prefix, image_sink, danger, danger_by_tool, world...) -> list[ToolDefinition]` | MCP tool → ToolDefinition；图片落盘；danger 可 per-tool 覆盖 | load_mcp_server | 图片失败写文本说明 | test_mcp_wiring | KEEP |
| `HttpConnector.tools` | `() -> list[ToolDefinition]` | 声明式 HTTP tool spec → 工具 | Runtime.create | — | test_extensions | KEEP |

## 10. 数据结构与 Schema
- `Skill` frontmatter：name / description / tools（逗号列表）；`SkillLoadError` 带路径与原因
- `McpServerSpec`（`UA_MCP_SERVERS_FILE` 默认 `.ua/mcp.json`）；`McpToolArgs(BaseModel)` 参数透传
- `ConnectorSpec` / `HttpToolSpec`（method/url/headers/body 模板）

## 11. 对外接口
`SkillRegistry` / `SkillSource` / `McpStdioClient` / `HttpConnector` / 三个 `build_*_tools` 函数。

## 12. 依赖关系
依赖 kernel/llm/tools/policy/execution + runtime.prompt.ContextSource 协议；被 app/product/runtime.py 装配。禁止 import product。

## 13. 调用链
```
Runtime.create → SkillRegistry.load_dir → SkillSource(sources) → build_skill_tools → registry.extend
              → _load_mcp_servers → load_mcp_server → McpStdioClient.start → build_tool_definitions → registry.extend
              → _load_connectors → HttpConnector → registry.extend
每轮：PromptBuilder.build → SkillSource.contribute（激活技能）+ filter_tools（收窄）
Skill.activate → ToolRegistry.subset → 模型只看到技能工具
```

## 14. 异常处理
- SKILL.md 加载失败不致命，记 `SkillLoadError`（D-051）
- MCP 超时 → McpTimeout；pending 请求失败统一 fail
- 图片落盘失败写文本说明，不影响文本结果
- skill_install：只允许 https、大小上限、名字校验（`_valid_name`）

## 15. 安全要求
- MCP server 声明文件来自配置（`.ua/mcp.json`），环境变量展开 `${NAME}` 不存在→空串
- Connector 只做声明式无状态 HTTP（D-023）
- 技能安装只 https，防本地文件任意读
- 扩展工具危险等级声明式，判定仍在 Policy

## 16. 单元测试
现有：test_extensions(22) / test_skill_install / test_mcp_wiring。

## 17. 集成测试
`test_mcp_echo_server` fixture（tests/fixtures/mcp_echo_server.py）真起一个 MCP server 做连接测试。

## 18. 回归测试
- 技能加载失败不致命（D-051）
- filter_tools 只取交集，不凭空加工具
- MCP 图片落盘与引用一致

## 19. 验收标准
- 三个扩展入口都在 Runtime.create 注册
- 无扩展依赖 runtime 的 Agent Loop（只依赖 ContextSource 协议）
- 既有测试全绿

## 20. 尚未确认的问题
- MCP server 生产环境的真实工具集 UNKNOWN（测试用 echo server）
- Connector 在真实 HTTP 服务的鉴权/限流行为 UNKNOWN
- skill_install 下载内容的供应链安全（签名校验）未做——候选增强
