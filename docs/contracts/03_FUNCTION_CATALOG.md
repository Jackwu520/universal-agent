# 03 · 函数与方法目录

> AST 快照 2026-12-11。范围 `src/universal_agent/**/*.py`（124 个文件）。
> **顶层函数 400 个 / 类方法 651 个**（合计 1,051）。
> `property` 65、`classmethod` 8、`staticmethod` 4、pydantic 校验器 7。
> 表格中的 `async` 列标记异步函数；参数列为形参名（不含 `self` / `cls`）；
> 返回列为类型注解，空则写 `—`。
> `[工作区未提交]` 见 [INDEX.md](INDEX.md) 快照说明——`agent.py` 新增的
> `inject` / `rebind` / `_run_turn` / `status` 等不在 HEAD。

---

## 0. 关键函数详解（按调用链顺序）

在看全量表之前，先读这 18 个函数——它们串起来就是一次完整任务。
每个都给：位置、输入、输出、主要逻辑、副作用、下一步调用者。

### 0.1 入口层

| 函数 | 位置 | 输入 → 输出 | 主要逻辑 / 下一步 |
|---|---|---|---|
| `main()` | `app/product/cli.py:345` | CLI 参数 → 无 | Typer 入口，构造 `Runtime` → `Agent.send()` → `run_turn()` |
| `create_app()` | `app/product/api.py:254` | `Settings?`, `Runtime?` → FastAPI | 注册全部路由；`lifespan` 里 `Runtime.create()` / `close()` |
| `send_message()` | `app/product/api.py:451` | `session_id`, `SendMessage` → dict | 取锁 → `_resident()` → `commands.parse()` → `agent.send()` → `agent.run_turn()` |
| `stream()` | `app/product/api.py:475` | 同上 → `StreamingResponse` | 同上，但注入 SSE `TypedEventBus` 监听 chunk / assistant / turn-end |

### 0.2 Agent 主循环

| 函数 | 位置 | 输入 → 输出 | 主要逻辑 / 下一步 |
|---|---|---|---|
| `Agent.run_turn()` | `agent/runtime/agent.py:312` | 无 → `TurnResult?` | claim inbox → `log.user_message` → `turn_start` → `_maybe_compact` → `_drive` → `turn_end`。无输入返回 None |
| `Agent._drive()` | `:514` | `turn`, `CallSpec`, `texts` → `TurnResult` | step 循环：`_enter_step` → `_messages` → `stream_with_retry` → `fold_chunks` → 落 assistant → `_run_tools` |
| `Agent._enter_step()` | `:475` | `turn`, `step`, `texts` → `StepGate` | `bus.waterfall("agent/pre-step")`；抛异常 → `_StepBlocked` → BLOCKED 且 steps=0 |
| `Agent._messages()` | `:832` | `CallSpec` → `list[Message]` | `_admit_system` → `fold_surface_nodes` → `ContextBuilder.build` → 有裁剪则 `log.context_trimmed` → 重折 |
| `Agent._admit_system()` | `:878` | `CallSpec` → 无 | `_system_text()` 与 `_admitted_system` 比较，不同才 `log.system_message()` |
| `Agent._tool_specs()` | `:500` | 无 → `list[ToolSchema]` | `registry.schemas()` → 各 `source.filter_tools()` 收窄（只交集，不凭空加名） |
| `Agent._run_tools()` | `:700` | `calls`, `turn`, `step` → 无 | 先 `tool_call` + `tool_start` + flush → `executor.run_batch` → 逐条 `tool_result` / `_persist_state_change` / `drift.record_call` |
| `Agent._raise_drift()` | `:782` | `turn`, `step` → 无 | `drift.detect()` → `_drift_note` + `emit("agent/drift")`；不落盘 |
| `Agent._maybe_compact()` | `:401` | `spec`, `turn`, `force` → bool | `Compactor.plan` → `summarize` → `log.compaction` + `emit`；失败放弃 |

### 0.3 工具执行

| 函数 | 位置 | 输入 → 输出 | 主要逻辑 / 下一步 |
|---|---|---|---|
| `ToolExecutor.run()` | `agent/tools/executor.py:131` | `ToolCallBlock`, `ToolContext` → `ToolRun` | 参数校验 → `_pre_execute` → `Policy.check` → `_ask`（如需）→ `_execute` → `_validate_output` → `_post_execute` → `_maybe_spill` → `_finish` |
| `ToolExecutor.run_batch()` | `:303` | `Sequence[ToolCallBlock]`, `ctx` → `list[ToolRun]` | 全并发安全且全自动放行才 `asyncio.gather`，否则串行（fail-closed） |
| `ToolExecutor._pre_execute()` | `:199` | 调用信息 → `(arguments, parsed)` | `waterfall("tools/pre-execute")`；可改参（改后重校验）/ 拒绝（`_StageFailure`） |
| `ToolExecutor._post_execute()` | `:264` | 调用信息 + `ToolOutcome` → `ToolOutcome` | `waterfall("tools/post-execute")`；钩子崩了按原样返回（副作用已发生，报 error 会诱导重试） |
| `ToolExecutor._guard()` | `:489` | coroutine, definition, cancel → `ToolOutcome` | 执行 + 超时 + 取消三条通道，谁先到按谁处理 |
| `ToolExecutor._ask()` | `:329` | 调用 + decision + 实际参数 → `(outcome, decision)?` | 无 approver → 拒绝；超时 → 拒绝；异常 → 拒绝；批准才返回 None |

### 0.4 事实层

| 函数 | 位置 | 输入 → 输出 | 主要逻辑 / 下一步 |
|---|---|---|---|
| `SessionLog.create()` / `load()` | `core/session/log.py:81` / `:106` | store, clock → `SessionLog` | 新建 meta / 从 JSONL 回放事件，读 `last_system_text` 等缓存 |
| `SessionLog.append()` | `:134` | type, data → `SessionEvent` | 统一写事件并维护 seq；surface 替换会校验区间合法 |
| `SessionLog.flush()` | `:155` | `durable` → 无 | 调 `JsonlStore.flush`；turn 边界/工具执行前会 durable flush |
| `fold_surface_nodes()` | `core/session/surface.py:42` | `Sequence[SessionEvent]` → `[(seq, Message)]` | 算 shadowed → 替换按区间起点输出 → system 单例固定队首且不受遮蔽影响 |
| `ContextBuilder.build()` | `agent/runtime/context.py:148` | nodes → `BuiltContext` | 图收窄 → 预算裁剪整组 → 输出消息 + dropped_seqs |
| `Compactor.plan()` | `agent/runtime/compact.py:134` | nodes, `force` → `CompactionPlan?` | 排除 system → 按组切 → 尾部保留 → 生成 transcript |
| `Compactor.summarize()` | `:206` | plan, llm, spec → `CompactionResult` | 独立 CallSpec（`max_tokens≥3072`）→ `stream_with_retry` → `fold_chunks`；空/截断/错误都抛 |
| `ProjectionRegistry.compute()` | `core/session/projection.py:37` | name, events → Any | 按最后一个 seq 缓存；`default_registry()` 注册 10 个 key |

### 0.5 LLM 与世界

| 函数 | 位置 | 输入 → 输出 | 主要逻辑 |
|---|---|---|---|
| `LlmRegistry.build_request()` | `core/llm/registry.py:91` | spec, messages, tools → `LlmRequest` | 统一构造请求；session_id 必带（网关路由） |
| `stream_with_retry()` | `core/llm/retry.py` | opener, policy → AsyncIterator | 指数退避；`on_retry` 落 `llm/retry` 事件；Cancelled 不吞 |
| `fold_chunks()` | `core/llm/fold.py` | chunks → `Folded` | 7 种 chunk 折叠成消息 + finish + usage；usage 必须先于 finish |
| `HomeStore` 的 `act()` 闭包 | `app/worlds/home/caps.py:192` | 动作 + 期望 → `ToolOutcome` | 先看可达与是否已达成 → 执行 → 校验状态 → `ActionResult` 五态 |
| `AdbMobileStore.observe()` | `app/worlds/mobile/adb.py` | 无 → snapshot | 现场抓 UI 层级 + 可选截图（不读缓存） |

---

## 1. 表格阅读约定

- `async` 列：✓ 表示 `async def`，空表示同步函数。
- 装饰器列：`property` 65 个，是只读视图；`model_validator` / `field_validator` 是 pydantic 校验钩子。
- 返回列为空（`—`）表示源码未写返回类型注解；**不代表返回 None**。
- 参数列只列形参名；默认值与类型注解见源码行。
- 这些是**静态事实**，不等于运行时都会被调用；未使用的工具函数与协议方法也在表内。

---

## 2. 全量顶层函数与类方法（AST 自动生成）


### 顶层函数


#### `src/universal_agent/agent/extensions/connector.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 129 | `_passthrough_model` |  | name | type[Any] |  |
| 135 | `_quote` |  | value | str |  |
| 141 | `_pretty` |  | body | str |  |
| 149 | `load_connector` |  | raw | HttpConnector |  |

#### `src/universal_agent/agent/extensions/mcp.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 461 | `build_tool_definitions` |  | client,tools | list[ToolDefinition] |  |
| 491 | `_tool_for` |  | client,info,namespace | ToolDefinition |  |
| 541 | `_materialize_images` |  | payloads,sink | tuple[list[ToolImage], list[str]] | 把 MCP 的图片块变成能真的发出去的 `ToolImage`，并把失败写成文本。 |
| 618 | `load_mcp_server` | ✓ | spec | tuple[McpStdioClient, list[ToolDefinition]] | 启动一个 server 并把它暴露的工具变成 `ToolDefinition`。 |
| 656 | `_selected` |  | spec,name | bool |  |
| 665 | `_expand_env` |  | value | str | 把 `${NAME}` 换成父进程的同名环境变量；不存在就换成空串。 |
| 674 | `python_server` |  | script | McpStdioClient | 用当前解释器跑一个 Python 写的 MCP server（测试与内置 server 的通用装配方式）。 |

#### `src/universal_agent/agent/extensions/skill.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 59 | `parse_skill_markdown` |  | source | Skill | 解析 SKILL.md。frontmatter 只支持 `key: value` 与逗号分隔列表。 |
| 97 | `_parse_frontmatter` |  | raw,origin | dict[str, str] |  |
| 110 | `_split_list` |  | value | tuple[str, ...] |  |
| 277 | `_explicit_skill` |  | text | str | None |  |

#### `src/universal_agent/agent/extensions/skill_install.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 50 | `_url_error` |  | raw | str | None |  |
| 67 | `_fetch_text` | ✓ | url | str | 下载并解码。错误一律抛 `SkillError`，由调用方转成给模型看的说明。 |
| 89 | `_parse_reason` |  | exc | str | 把解析错误翻译成"下一步该改哪里"。 |
| 123 | `build_skill_tools` |  | registry | list[ToolDefinition] | `fetch` 只为测试而存在：把网络那一步换掉，其余（校验、落盘、热加载）保持真实。 |
| 220 | `_valid_name` |  | name | bool |  |

#### `src/universal_agent/agent/memory/store.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 38 | `tokenize` |  | text | list[str] | 英文按词、中文按字。 |
| 132 | `build_memory_tools` |  | store | list[ToolDefinition] |  |

#### `src/universal_agent/agent/runtime/agent.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 152 | `_compactor_for` |  | config | Compactor | None | 按配置造压缩器。`__init__` 与 `rebind` 共用，避免两处阈值算法各自漂移。 |
| 933 | `new_call_id` |  |  | str |  |
| 937 | `_image_blocks` |  | outcome | list[ImageBlock] | 把工具交上来的附图变成消息里的图片块。 |
| 956 | `_step_blocked` |  | step,exc | dict[str, JsonValue] | 把"谁拒绝了这一步"压成 `turn/end.error`。 |
| 969 | `_failure_detail` |  | exc | str | 把 AgentError 的错误码与详情压成一行，供日志归因。 |

#### `src/universal_agent/agent/runtime/compact.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 85 | `_group` |  | nodes | list[list[tuple[int, Message]]] | 按"assistant(tool_calls) + 它的 tool 结果"分组，规则与 ContextBuilder 一致。 |
| 96 | `_unit_chars` |  | unit | int |  |
| 100 | `_clip` |  | text,limit | str |  |
| 105 | `_line` |  | message | str |  |

#### `src/universal_agent/agent/runtime/context.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 42 | `group_units` |  | messages | list[list[Message]] |  |
| 52 | `group_node_units` |  | nodes | list[list[tuple[int, Message]]] | 同 `group_units`，但保留每个节点在日志里的 seq。 |
| 70 | `is_tool_call_message` |  | message | bool | 带工具调用的 assistant 消息。它与紧随其后的 tool 结果必须同进同退， |
| 76 | `count_images` |  | message | int |  |
| 80 | `keep_last_images` |  | message,keep | Message | 只保留这条消息里**最后** `keep` 张图，其余换成一句文字占位；返回**副本**。 |
| 106 | `estimate_chars` |  | messages | int |  |
| 195 | `_unit_chars` |  | unit | int |  |

#### `src/universal_agent/agent/runtime/drift.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 149 | `_signature` |  | name,arguments | tuple[str, str, str, str] | 把一次失败压成可比较的指纹。 |

#### `src/universal_agent/agent/tools/builtin/__init__.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 16 | `build_default_tools` |  | execution | list[ToolDefinition] | 装配全部内置工具。 |

#### `src/universal_agent/agent/tools/builtin/files.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 67 | `_numbered` |  | text,start | str |  |
| 73 | `build_file_tools` |  | execution | list[ToolDefinition] |  |
| 196 | `_grep_sync` |  | execution,regex,include,max_results | list[str] |  |

#### `src/universal_agent/agent/tools/builtin/goal.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 62 | `_render` |  | goal | str |  |
| 75 | `_service` |  | ctx | GoalService | None | 从服务表里取目标服务。 |
| 85 | `build_goal_tools` |  |  | list[ToolDefinition] |  |
| 164 | `_unavailable` |  |  | ToolOutcome |  |

#### `src/universal_agent/agent/tools/builtin/shell.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 78 | `_blocked_hint` |  | result | list[str] | 识别"子进程根本没被允许启动"，并明确劝止重试。 |
| 117 | `_syntax_hint` |  | result,command | list[str] | 识别"bash 语法撞上 cmd.exe"，并直接给出改法。 |
| 145 | `_render` |  | slice_,stream | list[str] | 把一条流的切片渲染成"给模型看的文本 + 明确的下一页位置"。 |
| 166 | `_idle_hint` |  | out,err,running | list[str] | 进程还在跑但一个字都没产出时，最可能的不是"卡住了"，而是块缓冲。 |
| 182 | `_recommend` |  | handle,out,err | list[str] |  |
| 191 | `_shell_syntax_note` |  |  | str | 告诉模型"这里是哪个 shell"。 |
| 218 | `build_shell_tools` |  | execution,jobs | list[ToolDefinition] | 装配 `shell` / `shell_output` / `shell_kill`。 |

#### `src/universal_agent/agent/tools/builtin/task.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 79 | `_clip` |  | text,limit | str |  |
| 86 | `_render` |  | result | str |  |
| 94 | `build_task_tool` |  |  | ToolDefinition |  |

#### `src/universal_agent/agent/tools/builtin/todo.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 39 | `_render` |  | items | str |  |
| 64 | `build_todo_tool` |  |  | ToolDefinition |  |

#### `src/universal_agent/agent/tools/executor.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 67 | `_failed` |  | code,message | ToolOutcome |  |
| 540 | `_format_validation` |  | exc | str |  |

#### `src/universal_agent/agent/tools/registry.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 27 | `sanitize_tool_name` |  | raw | str | 把任意来源的名字压成网关能接受的形状；空结果会用 `tool` 兜底（不返回空串）。 |

#### `src/universal_agent/agent/tools/spill.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 103 | `_write` |  | target,content | None |  |
| 108 | `_display` |  | target,workspace | str | 统一用 `/`：Windows 的反斜杠进模型上下文后，它拼回路径时会多一次转义。 |

#### `src/universal_agent/agent/tools/types.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 145 | `_drop_root_docstring` |  | schema | dict[str, Any] | 去掉 pydantic 从类 docstring 生成的根 `description`。 |

#### `src/universal_agent/app/product/api.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 254 | `create_app` |  | settings | FastAPI |  |
| 932 | `_mount_ui` |  | api,ui_dir | None | 把前端构建产物挂进来。未构建时静默跳过——API 不该因为缺页面而不可用。 |
| 960 | `_resolve_in_workspace` |  | workspace,path | Path |  |
| 967 | `_open` | ✓ | runtime,session_id | Any |  |
| 974 | `_run_command` | ✓ | log,command | dict[str, Any] | 执行一条斜杠命令：落盘 → （可选）广播 → 返回给调用方的结果。 |

#### `src/universal_agent/app/product/cli.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 119 | `_title` |  | prompt | str | 会话标题。截断时补省略号——否则列表里看着像一句说完了的话。 |
| 125 | `_settings` |  | permission | Settings |  |
| 133 | `_single_turn` | ✓ | settings,prompt | int |  |
| 167 | `_chat` | ✓ | settings | None |  |
| 211 | `_new_bus` |  |  | TypedEventBus |  |
| 216 | `chat` |  | session,permission | None | 进入交互式对话。 |
| 226 | `run` |  | prompt,session,permission,yes | None | 执行一次性任务（默认拒绝所有需要确认的工具）。 |
| 239 | `list_sessions` |  |  | None | 列出历史会话。 |
| 245 | `_print_sessions` | ✓ | settings | None |  |
| 260 | `show` |  | session | None | 打印会话记录与统计。 |
| 266 | `_show` | ✓ | settings,session_id | None |  |
| 287 | `export` |  | session,output,fmt | None | 导出会话（markdown 便于阅读，json 便于归档）。 |
| 297 | `_export` | ✓ | settings,session_id,output,fmt | None |  |
| 317 | `list_tools` |  |  | None | 列出已注册工具。 |
| 323 | `_list_tools` | ✓ | settings | None |  |
| 334 | `list_skills` |  |  | None | 列出可用技能。 |
| 345 | `main` |  |  | None |  |

#### `src/universal_agent/app/product/config.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 28 | `load_dotenv` |  | path | dict[str, str] | 极简 `.env` 解析：`KEY=VALUE`、`#` 注释、忽略引号。 |
| 49 | `update_env_file` |  | path,updates | None | 就地更新 `.env`，**保留注释与未涉及的键**。 |
| 344 | `_home_world` |  | env | str | `UA_HOME_WORLD=mock/mqtt/ha/off`。 |
| 361 | `_mobile_world` |  | env | str | `UA_MOBILE_WORLD=off/adb/fake`。 |
| 378 | `_size` |  | raw | int | `300k` / `0.6m` / `300000` → 整数。 |
| 401 | `_ratio` |  | raw | float |  |
| 414 | `_clamp_budget` |  | budget,window | int | 字符预算不得超过模型窗口的 token 数。 |
| 424 | `_resolve` |  | base,raw | Path |  |
| 429 | `_workspaces` |  | raw | tuple[Path, ...] | 解析 `UA_WORKSPACES`：用 os.pathsep 分隔（Windows 是 `;`，路径里有 `:`）。 |
| 450 | `_default_ui_dir` |  |  | Path | None | 源码运行时指向 `<repo>/frontend/dist`；安装态找不到就返回 None，不报错。 |
| 459 | `_optional_path` |  | base,raw | Path | None |  |
| 463 | `_permission` |  | raw | PermissionMode |  |

#### `src/universal_agent/app/product/desktop.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 53 | `app_home` |  |  | Path | 用户数据根目录。 |
| 67 | `resource_root` |  |  | Path | `frontend/dist` 该去哪儿找。 |
| 79 | `bootstrap_env` |  |  | dict[str, Path] | 在 `Settings.load()` **之前**把绝对路径铺进环境变量。 |
| 105 | `configure_logging` |  | logs_dir | Path | 日志落盘，并把崩溃钩子接到日志上。 |
| 143 | `bind_local` |  | host,port | socket.socket | 先 bind 再交给 uvicorn，而不是让 uvicorn 自己 bind。 |
| 156 | `port_file` |  | home | Path | 端口记录放在 data/ 下：和 worlds.json、mcp.json 同级，卸载时一起走。 |
| 161 | `_alive` |  | url | bool | `/healthz` 能回 `{"status":"ok"}` 才算"我们的后端还活着"。 |
| 177 | `read_port` |  | home | int | None | 读上一次记下的端口；文件不在、内容不是数字、越界，都算"没有"。 |
| 186 | `running_instance` |  | home,host | str | None | 上一次启动的那个后端还在吗？在就返回它的 URL。 |
| 199 | `preferred_port` |  | home,host | int | 能复用上次的端口就复用，否则返回 0 让内核分配。 |
| 215 | `remember_port` |  | home,port | None |  |
| 222 | `forget_port` |  | home,port | None | 只删自己写的那一份：第二个实例退出时不该抹掉第一个的地址。 |
| 232 | `start_server` |  | app,sock | tuple[uvicorn.Server, threading.Thread] | 后台线程里跑 uvicorn。 |
| 257 | `wait_until_ready` |  | server,thread | None | 等 `server.started`。 |
| 275 | `stop_server` |  | server,thread | None | 关窗前必须走这一步。 |
| 289 | `find_browser` |  |  | Path | None | 找一个能开 `--app` 窗口的 Chromium 浏览器。 |
| 309 | `run_edge_app` |  | url | bool | 把 URL 开成一个没有地址栏的窗口，并等它关闭。 |
| 357 | `run_window` |  | url | None |  |
| 374 | `_log_tail` |  | log_file,lines | str | 错误页里只放尾部若干行。 |
| 387 | `render_error_page` |  | home,log_file,detail | str | 启动失败时给用户看的页面——而不是"双击没反应"。 |
| 429 | `_probe_commands` | ✓ | execution,label | None | 跑一组固定命令并记录结果。标签用来区分"在哪个 loop 上跑的"。 |
| 448 | `selftest` |  |  | int | 在**当前进程**里跑几条命令，把结果写进日志。 |
| 479 | `_probe_through_server` |  | workspace | None | 起一个只有 /probe 的应用，从**服务端 loop** 里跑同一组命令。 |
| 526 | `build_parser` |  |  | argparse.ArgumentParser |  |
| 553 | `main` |  | argv | int |  |

#### `src/universal_agent/app/product/export.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 19 | `render_markdown` |  | log | str |  |
| 52 | `render_json` |  | log | str |  |
| 64 | `_tool_line` |  | event,calls | str | 一行工具结果。成功展示"做了什么"，失败展示"为什么不行"。 |
| 82 | `_call_id` |  | event | str |  |
| 91 | `_calls_by_id` |  | events | dict[str, tuple[str, dict[str, JsonValue]]] | tool_call_id → (工具名, 参数)。摘要需要参数补足上下文（路径、命令、模式）。 |
| 107 | `_last_model` |  | events | str | None |  |

#### `src/universal_agent/app/product/profiles.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 66 | `resolve` |  | name | Profile |  |
| 74 | `select` |  | names,patterns | tuple[str, ...] | 按 glob 筛工具名。`patterns` 为 None 时原样返回。 |

#### `src/universal_agent/app/product/runtime.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 1078 | `_require_shell_family` |  | profile,selected | None | `shell` 进了裁剪结果，就必须带上 `shell_output` / `shell_kill`。 |
| 1113 | `_run_child` | ✓ | agent | TurnResult | None | 跑完子代理的一个 turn，并保证它在父被硬取消时仍有收尾的机会。 |
| 1137 | `_error_message` |  | error | str | None |  |
| 1147 | `_build_vision_locator` |  | settings | OpenAiVisionLocator | None | 三项配置齐备才造视觉定位器，缺任何一项就返回 None（`mobile_locate` 随之不注册）。 |
| 1185 | `_load_world_state` |  | data_dir | dict[str, bool] | 读用户点过的开关（`<data_dir>/worlds.json`）。 |
| 1202 | `_load_connectors` |  | path | list[dict[str, Any]] |  |
| 1213 | `_load_mcp_servers` |  | path | list[dict[str, Any]] | 读 `UA_MCP_SERVERS_FILE`（默认 `.ua/mcp.json`）。文件不存在 = 没有 server。 |
| 1249 | `_mcp_image_sink` |  | attachments | ImageSink | MCP 的图片块 → 落盘的 `ToolImage`。 |

#### `src/universal_agent/app/product/summary.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 23 | `tool_summary` |  | name,arguments,value,content | str | 成功的工具调用 → 一句中文摘要。未知工具退化到首行截断，不抛异常。 |
| 123 | `failure_reason` |  | content | str | 失败/阻断时的展示文本：工具给出的原因就在 content 首行。 |
| 129 | `_first_line` |  | content | str |  |
| 136 | `_clip` |  | text,limit | str |  |
| 141 | `_text` |  | raw | str |  |
| 145 | `_int` |  | raw | int | None |  |
| 152 | `_path` |  | raw | str |  |

#### `src/universal_agent/app/visual/charts.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 30 | `_esc` |  | value | str |  |
| 34 | `_tool_outcome` |  | title,markup,summary | ToolOutcome |  |
| 42 | `_error` |  | message | ToolOutcome |  |
| 75 | `_bar_markup` |  | args | str |  |
| 99 | `_line_markup` |  | args | str |  |
| 147 | `_flow_markup` |  | args | str |  |
| 170 | `build_visual_tools` |  |  | list[ToolDefinition] |  |

#### `src/universal_agent/app/visual/contract.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 88 | `validate` |  | markup | str | 检查并返回原 markup；不合格抛 `WidgetError`。 |
| 107 | `svg_doc` |  |  | str | 造一个合规的 SVG 外壳。工具只负责填 body，不碰颜色与属性细节。 |

#### `src/universal_agent/app/worlds/home/caps.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 93 | `_format_state` |  | state | str | 状态压成一行 `key=value`。 |
| 116 | `_describe` |  | snapshot,highlight | str |  |
| 128 | `_success` |  | entity,store,done | ToolOutcome |  |
| 146 | `_failure` |  | target,error | ToolOutcome |  |
| 161 | `_mismatch` |  | target,problem,store | ToolOutcome | 命令被接受、也执行了，但状态没变。 |
| 184 | `build_home_tools` |  | store | list[ToolDefinition] | 造出这个 world 的全部 capability。 |

#### `src/universal_agent/app/worlds/home/ha.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 325 | `_is_on` |  | entity | bool |  |
| 329 | `_is_off` |  | entity | bool |  |
| 333 | `_mark_unavailable` |  | entity | Entity |  |
| 339 | `_differs` |  | before,after | bool |  |
| 347 | `_to_entity` |  | raw | Entity | None | HA 的 state 对象 → 本项目的 Entity。不认识的返回 None。 |

#### `src/universal_agent/app/worlds/home/mock.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 26 | `_device` |  | entity_id,kind,name,room | Entity |  |
| 157 | `build_mock_home_tools` |  |  | list[ToolDefinition] | 装配入口：一组挂在内存设备上的 capability。 |

#### `src/universal_agent/app/worlds/home/mqtt.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 72 | `topic_for` |  | prefix,entity_id,suffix | str | `light.living_room_main` + `set` → `home/light/living_room_main/set`。 |

#### `src/universal_agent/app/worlds/mobile/adb.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 156 | `_clip_arg` |  | value | str |  |
| 161 | `_trace_call` |  | argv | None | adb 调用的原始痕迹：argv、返回码、耗时、输出长度与 stderr 摘要。 |
| 1059 | `_classify` |  | args,stderr | MobileError | 把 adb 的失败映射成**下一步该做什么**，而不是照抄英文原文。 |
| 1085 | `_decode_or_empty` |  | raw | str | gather(return_exceptions=True) 的产物：成功就解码，失败就当空输出。 |
| 1094 | `_tail` |  | text,limit | str |  |
| 1099 | `_parse_component` |  | raw | str | None | 从 `resolve-activity --brief` 的输出里取最后一行 `pkg/act`。 |
| 1114 | `_parse_devices` |  | raw | dict[str, str] |  |
| 1129 | `_parse_size` |  | raw | tuple[int | None, int | None] | `wm size` 的输出可能同时有 Physical 与 Override，**Override 才是实际生效的**。 |
| 1143 | `_parse_density` |  | raw | int | None |  |
| 1152 | `_oriented` |  | panel,rotation | tuple[int | None, int | None] | 面板自然尺寸 → `rotation` 朝向下的 (宽, 高)。横屏（1 / 3）时宽高互换。 |
| 1164 | `_parse_display` |  | raw | tuple[tuple[int, int] | None, int | None] | `dumpsys window displays` → 默认显示屏的 (当前朝向尺寸, 旋转角)。 |
| 1174 | `_parse_screen_state` |  | power_dump | ScreenState | `dumpsys power` → 屏幕状态。 |
| 1215 | `_parse_keyguard` |  | policy_dump | bool | None | `dumpsys window policy` → 锁屏是否正在显示。没有这个字段就返回 None，不猜。 |
| 1224 | `_int_or_none` |  | raw | int | None |  |

#### `src/universal_agent/app/worlds/mobile/apps.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 97 | `resolve` |  | name | str | None | 按应用名找包名；找不到返回 None（**不要猜**）。 |
| 114 | `known_names` |  |  | list[str] | 表里支持的第三方应用名，用于在报错时告诉模型"这些我认识"。 |

#### `src/universal_agent/app/worlds/mobile/attachments.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 150 | `trim_to_png` |  | data | bytes | 定位 PNG 签名并返回从签名开始的数据；找不到就明确失败。 |
| 174 | `png_size` |  | data | tuple[int, int] | 从 PNG 头部读出宽高。 |
| 199 | `_display_path` |  | target,workspace | str |  |
| 229 | `to_model_jpeg` |  | data | bytes | 把截图压成一份"看得清又不贵"的 JPEG。 |
| 241 | `compress_for_model` |  | data | bytes | 任意来源的图片字节 → 一份"看得清又不贵"的 JPEG。 |
| 293 | `_jpeg_size` |  | data | tuple[int, int] | 从 JPEG 的 SOF 段读出宽高；读不到就返回 (0, 0)。 |

#### `src/universal_agent/app/worlds/mobile/attribution.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 54 | `_as_text` |  | value | str | None |  |
| 58 | `_snapshot_fields` |  | outcome | tuple[str | None, str | None] | 取出 `ActionSnapshot` 里的 (verification, evidence)。 |
| 77 | `_locate_failure` |  | outcome | FailureKind | None | 定位器的失败从 `value` 的结构里认，不靠文本。 |
| 93 | `classify` |  | outcome | FailureKind | None | 把一次调用结果归到一类。成功返回 `None`。 |
| 135 | `_clip` |  | text | str |  |
| 139 | `summarize_args` |  | args | dict[str, Any] | 把入参压成可入日志的 dict。不含 None，长文本截断。 |
| 155 | `_context_fields` |  | outcome | dict[str, Any] | 从结构化 `value` 里捞出「当时看到的是什么」。 |
| 179 | `record` |  |  | dict[str, Any] | 产出一条归因记录并落到结构化日志。返回记录本身，便于测试断言。 |
| 217 | `instrument` |  | tool | ToolDefinition | 给工具的 handler 套上计时与归因记录。 |

#### `src/universal_agent/app/worlds/mobile/caps.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 684 | `_px_per_dp` |  | density | float |  |
| 690 | `_pick_scroll_container` |  | nodes | tuple[int, int, int, int] | None | 竖/横滚动手势该走哪条车道：从树里挑承载滚动的容器，返回它的 bounds。 |
| 729 | `_check_point` |  | info,x,y,role | None | 坐标必须落在**这台设备**的屏幕内（起点与终点各查一次）。 |
| 744 | `_field_center` |  | snapshot,args | tuple[int, int, str] | None | `mobile_set_text` 要点哪个输入框：给 (x, y, 描述)；不该点时返回 None。 |
| 792 | `_check_swipe` |  | info,args | None | 滑动的三道门：屏幕内 → 手势够长 → 起点不在系统手势带里。 |
| 844 | `_failure` |  | target,exc | ToolOutcome |  |
| 862 | `_sensitive_refusal` |  | target,header,hit,before | ToolOutcome | 命中敏感特征的拒绝：**动作没有发出**，手机保持原样。 |
| 887 | `_describe_device` |  | info | str |  |
| 917 | `_describe_node` |  | node | str |  |
| 956 | `_describe_snapshot` |  | snapshot | str |  |
| 1023 | `_screen_summary` |  | nodes,limit | str | 一屏的**一行摘要**：前 `limit` 个有文字的节点，顿号相连。 |
| 1040 | `_empty_tree_note` |  | snapshot | str | 空树的解释：只说量到的事实。 |
| 1060 | `visual_trigger` |  | snapshot | str | None | 客观判断这次 observe 是否该自动看图。**纯函数**，便于穷举测试。 |
| 1076 | `augment_with_vision` | ✓ | snapshot | MobileSnapshot | None | 调一次视觉枚举，把结果并进快照。失败返回 None——树仍可用，不能拖垮 observe。 |
| 1163 | `_check_bounds` |  | info,x,y | None | 坐标必须落在**这台设备**的屏幕内。 |
| 1182 | `_describe_frame` |  | snapshot | str |  |
| 1190 | `_unseen_refusal` |  | target,action,before | ToolOutcome | 屏幕看不见界面时拒绝动作：**设备没有被触碰**。 |
| 1211 | `_after_unseen` |  | after,action | SwipeVerdict | None | 动作之后屏幕看不见了：放弃结论，返回一条"无法确认"；看得见返回 None。 |
| 1234 | `_action_outcome` |  | target,header,verdict,after | ToolOutcome | 把判定结论变成 ToolOutcome。 |
| 1282 | `_swipe_outcome` |  | target,args,verdict,delivery,after | ToolOutcome | 滑动的输出：**三轴分行写**，而不是揉成一句"成功/失败"。 |
| 1384 | `_locate_outcome` |  | result,lines | ToolOutcome | 定位结果的统一出口。 |
| 1400 | `_tree_locate` |  | description,node,nodes | ToolOutcome | 控件树命中：不需要截图，也不需要模型。 |
| 1443 | `_vision_miss` |  | description | ToolOutcome |  |
| 1488 | `_bump_vision_generation` |  | tool,generation | ToolDefinition | 写动作执行后递增视觉代次：屏幕可能已经变了，上一代的枚举不能再复用。 |
| 1505 | `build_mobile_tools` |  | store | list[ToolDefinition] | 造出 Mobile World 的 M0 capability。 |

#### `src/universal_agent/app/worlds/mobile/dump.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 44 | `parse_ui_dump` |  | xml | UiDump | 把一份 uiautomator XML 解析成结构化节点列表。 |
| 122 | `_to_node` |  | element | UiNode | None |  |
| 153 | `_is_worth_keeping` |  | element,node | bool |  |
| 166 | `_bounds` |  | raw | tuple[int, int, int, int] | None |  |
| 178 | `_bool` |  | raw | bool |  |
| 184 | `_int_or_none` |  | raw | int | None |  |
| 193 | `_clip` |  | text,limit | str |  |

#### `src/universal_agent/app/worlds/mobile/fake.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 94 | `_scroll_page` |  | start | list[UiNode] | 一页"长列表"：容器 + 6 行文字。 |
| 620 | `_solid_png` |  | width,height | bytes | 生成一张尺寸正确、内容纯色的合法 PNG。 |
| 646 | `build_fake_mobile_tools` |  | attachments | list[ToolDefinition] | 装配入口：一组挂在假手机上的 capability。 |

#### `src/universal_agent/app/worlds/mobile/model.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 375 | `launch_problem` |  | package,activity | str | None | 这个启动目标合不合规？合规返回 None，否则返回原因。 |
| 406 | `uri_problem` |  | uri | str | None | 这条 deep link URI 能不能安全地交给 `am start -d`？能就返回 None。 |
| 432 | `input_text_problem` |  | text | str | None | 这段文本能不能输入？能就返回 None，不能就返回原因。 |

#### `src/universal_agent/app/worlds/mobile/sensitive.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 87 | `_clean` |  | raw | tuple[str, ...] | 把 json 里的列表收成"去空、去重、保序"的元组。 |
| 104 | `_features` |  |  | tuple[tuple[str, ...], tuple[str, ...]] | 返回 (整屏规则, 落点规则)。落点规则恒为整屏规则的超集。 |
| 123 | `_words` |  | node | str | 节点上"人能读到的字"。只取 text 与 desc：resource_id / class_name 是控件身份。 |
| 128 | `_first_match` |  | words,features | str | None |  |
| 135 | `_page_hit` |  | snapshot,page | SensitiveHit | None |  |
| 145 | `assess_action` |  | snapshot,target | SensitiveHit | None | tap 的判定：先看落点，再看整屏。`target` 来自 `verify.hit_test`。 |
| 155 | `assess_typing` |  | snapshot | SensitiveHit | None | input_text 的判定：整屏交易入口 + 密码框。 |

#### `src/universal_agent/app/worlds/mobile/verify.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 61 | `foreground_of` |  | snapshot | str | None |  |
| 65 | `package_of` |  | snapshot | str | None |  |
| 69 | `tree_nodes` |  | snapshot | list[UiNode] | 只留**控件树实测**的节点，把视觉猜出来的候选剔掉。 |
| 79 | `node_fingerprint` |  | snapshot | str | 节点集合的稳定指纹。 |
| 121 | `hit_test` |  | nodes,x,y | UiNode | None | 点 (x, y) 落在哪个**可交互**节点上。 |
| 141 | `_changed` |  | before,after | tuple[bool, bool] | 返回 (前台变了, 节点变了)。两个都算"界面发生了变化"。 |
| 149 | `verify_tap` |  | before,after,x,y | Verdict | 点击的判定。**不能只看"界面变了没有"**——要看这一点上本来有什么。 |
| 247 | `verify_home` |  | before,after,home_package | Verdict | 回桌面：有**可命名的目标状态**，所以判定比 tap/back 强。 |
| 316 | `verify_back` |  | before,after,home_package | Verdict | 返回：期望"离开当前界面"，但没有一个可命名的目标，所以只能靠变化来判断。 |
| 370 | `verify_key` |  | before,after,key | Verdict | back/home 之外的**通用按键**判定：只回答"这个键有没有造成可见变化"。 |
| 422 | `text_occurrences` |  | snapshot,needle | int | 目标串在快照可见文本里出现了几次。 |
| 443 | `verify_text` |  | before,after,text | Verdict | 文本输入的判定：屏幕上必须**多出**这段文字。 |
| 509 | `verify_open_uri` |  | before,after,package | Verdict | deep link 的判定：能解析出目标包就走 `verify_launch`，否则按前台变化判。 |
| 542 | `verify_launch` |  | before,after,package | Verdict | 启动 App 的判定：前台必须变成目标包名。 |
| 603 | `_identity` |  | node | tuple[str, str, str] | 节点的跨快照身份。 |
| 613 | `_median` |  | values | int | 上中位数：结果一定是**真实观测到的**某个位移量，不会凭空造出中间值。 |
| 623 | `_pair_point` |  | node | tuple[int, int] | None | 这个节点能不能参与位移配对；能则返回它的左上角坐标。 |
| 648 | `content_shift` |  | before,after | Shift | 把前后快照里"还是同一个东西"的节点配对，求位移中位数。 |
| 731 | `_value_slot` |  | node | _ValueSlot | None | 这个控件在"值"这个维度上的槽位：跨快照认出"还是它"的最小身份。 |
| 748 | `_value_slots` |  | snapshot | dict[_ValueSlot, list[UiNode]] |  |
| 757 | `value_changes` |  | before,after | list[ValueChange] | 前后两份快照里，**同一个控件**的文字变了的地方。 |
| 793 | `value_change_phrase` |  | changes | str | 把"值变了"说成一句模型能照着做的话。 |
| 819 | `is_wheel` |  | node | bool | 时间盘、日期盘这类 `NumberPicker`：它的文字是**当前值**，滑动才改，点击不变。 |
| 827 | `wheel_value` |  | node | str | 滚轮的**当前值**。文字优先；图标滚轮的值常在无障碍描述里。 |
| 832 | `normalize_wheel_value` |  | text | str | 滚轮值的**可比较**形式：去空白，数字部分去前导零，其余原样。 |
| 846 | `wheel_value_number` |  | text | int | None | 滚轮值里的第一个整数（"03时"→3、"35分"→35）；不是数值型滚轮返回 None。 |
| 857 | `same_node` |  | snapshot,node | UiNode | None | 在一份新快照里找回**同一个**节点：先按（bounds, 类名），退到 resource_id。 |
| 874 | `scrollable_at` |  | nodes,x,y | UiNode | None | 起点落在哪个**可滚动**容器里。 |
| 896 | `_direction` |  | axis,px | Literal['up', 'down', 'left', 'right'] |  |
| 902 | `shift_phrase` |  | axis,px | str | 把"带符号的位移"翻成一句人话。纵向时说"往上/下"，并点出列表往哪翻。 |
| 911 | `_swipe_verdict` |  | status,verification,evidence,detail,movement | SwipeVerdict |  |
| 927 | `_viewport_span` |  | before,axis,x,y | int | 视口在该轴上的长度：优先用起点所在的可滚动容器，退化为整屏。 |
| 941 | `verify_swipe` |  | before,after,start,end | SwipeVerdict | 滑动的判定树（M1 第二阶段）。 |
| 1153 | `field_text` |  | snapshot | str | 这一屏所有输入框里的文字拼起来。 |
| 1168 | `verify_cleared` |  | before,after | Verdict | 清空输入框的判定：输入框里的文字必须**真的变少**。 |
| 1254 | `_field_nodes` |  | snapshot | list[UiNode] | 这一屏的输入框节点（`EditText`）。 |
| 1263 | `verify_set_text` |  | before,after,text | Verdict | 「替换式输入」的判定：输入框里现在是不是**就是**这段文字。 |

#### `src/universal_agent/app/worlds/mobile/vision.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 95 | `parse_coordinates` |  | text | tuple[float, float] | None | 从模型的自由文本里捞出两个数；捞不到返回 None。 |
| 135 | `_enumeration_items` |  | raw | list[tuple[str, float, float]] | 把 `items` 数组过滤成 (label, x‰, y‰)。坐标可以是 int 或 float。 |
| 153 | `parse_enumeration` |  | text | tuple[str, list[tuple[str, float, float]]] | None | 解析枚举输出：返回 (summary, [(label, x‰, y‰), ...])。 |
| 197 | `is_abstention` |  | raw | bool | 模型自己说"图上没有"（约定是 -1）。 |
| 202 | `to_screen_px` |  | raw,screen_size | tuple[int, int] | 千分比 → 屏幕像素。 |
| 222 | `_norm` |  | text | str |  |
| 226 | `label_match` |  | want,label | Literal['exact', 'target_in_label', 'label_in_target'] | None | 目标与标签是怎么对上的；对不上返回 None。 |
| 245 | `labels_agree` |  | want,label | bool | 请求的目标与控件上人眼看到的文字是不是一回事。 |
| 254 | `weak_label_match` |  | want,label | bool | 命中的是"一段更长的文字里出现了目标"，而且那段文字长得多。 |
| 266 | `visible_label` |  | node,nodes | str | 这个节点**人眼看到**的文字。 |
| 295 | `find_in_tree` |  | nodes,description | UiNode | None | 控件树里有没有能对上名字的节点（P3 的"优先"那一半）。 |
| 322 | `find_by_resource_id` |  | nodes,wanted | UiNode | None | 按资源 id 找节点；可以只给后半段（`send_btn` 而不是 `com.x:id/send_btn`）。 |
| 356 | `label_at_point` |  | nodes,x,y | str | None | (x, y) 这个点上人眼看到的文字；这个点上读不出文字时返回 None。 |
| 380 | `_area` |  | bounds | int | 节点面积；`bounds` 缺失按 0 算（`covering` 里的节点都有 bounds，只为类型收敛）。 |

#### `src/universal_agent/app/worlds/music/providers/kugou.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 104 | `_balanced` |  | text | bool | 括号是否配平。窗口比标题窄时切掉的字几乎总是落在末尾，那里常在括号附近。 |
| 109 | `_has_artist` |  | merged | bool | 还原出来的一行里有没有 ` - `。酷狗自己拼的格式永远是 `歌手 - 歌名`。 |
| 114 | `_has_anchor` |  | text | bool | 环上是否含锚点。 |
| 123 | `unmarquee` |  | raw | tuple[str, bool] | 把逐字旋转的标题还原成完整一行。返回 `(还原结果, 是否完整)`。 |
| 164 | `parse_track` |  | merged | Track | None | 从还原后的一行里切出歌手与歌名。 |
| 179 | `window_titles` |  |  | list[str] | 枚举顶层窗口标题，只留像播放器主窗口的那些。 |
| 208 | `_startfile` |  | url | tuple[bool, str] | 交给系统默认浏览器打开。返回 `(是否成功, 失败原因)`。 |

#### `src/universal_agent/app/worlds/music/tools.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 51 | `_now_playing_outcome` |  | state | ToolOutcome |  |
| 94 | `_tracks_outcome` |  | tracks,query | ToolOutcome |  |
| 126 | `_play_outcome` |  | target | ToolOutcome |  |
| 155 | `build_music_tools` |  | seam | list[ToolDefinition] | 没有 provider 的能力**不注册**：模型看不到，就不会声称自己能放歌。 |

#### `src/universal_agent/app/worlds/news/providers/fake.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 20 | `_at` |  | days_ago | datetime |  |

#### `src/universal_agent/app/worlds/news/providers/rss.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 146 | `_clean_text` |  | raw | tuple[str, bool] | 去掉 HTML 标签、源站固定尾巴与多余空白。返回 `(正文, 是否完整)`。 |
| 176 | `_parse_time` |  | raw | datetime | None | RSS 是 RFC 822，Atom 是 ISO 8601，两种都要认。 |
| 197 | `_normalize` |  | title | str |  |
| 201 | `_bigrams` |  | text | set[str] |  |
| 207 | `similarity` |  | a,b | float | 两个标题的 bigram Jaccard 相似度，0~1。 |
| 215 | `_near_enough` |  | a,b,window | bool | 两条报道是否落在同一时间窗内。 |
| 226 | `cluster_items` |  | items | list[NewsItem] | 把同事件的条目合并成一条，`coverage` 记有几家独立来源在报。 |
| 287 | `_rank_key` |  | item | tuple[bool, datetime] | 排序键：多源共同报道的置顶，其余按新鲜度。 |
| 300 | `rank_items` |  | items | list[NewsItem] | 选出最终返回的 `limit` 条：多源同题先出，其余**按源轮转**补满。 |

#### `src/universal_agent/app/worlds/news/tools.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 52 | `_fmt_time` |  | value | str | 时间戳转本地时区的 `月-日 时:分`。 |
| 63 | `_render_item` |  | index,item | str |  |
| 90 | `_digest_outcome` |  | digest,args | ToolOutcome |  |
| 143 | `build_news_tools` |  | seam | list[ToolDefinition] | 没有 provider 就不注册：模型看不到，就不会声称自己知道本周发生了什么。 |

#### `src/universal_agent/app/worlds/web/extract.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 74 | `_normalize_title` |  | raw | str |  |
| 78 | `extract` |  | html | Extracted | 返回标题与正文，正文最多 `max_chars` 字符（截断在调用方也会再做一次）。 |

#### `src/universal_agent/app/worlds/web/providers/http.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 30 | `is_private_url` |  | url | bool | 只挡**字面量**私网地址和 localhost。 |

#### `src/universal_agent/app/worlds/web/tools.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 44 | `_page_outcome` |  | page,args | ToolOutcome |  |
| 80 | `build_web_tools` |  | seam | list[ToolDefinition] | 没有 provider 的能力**不注册**：模型看不到，就不会声称自己能上网。 |

#### `src/universal_agent/core/execution/output.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 14 | `truncate_middle` |  | text,limit | tuple[str, bool] | 保留头尾、切掉中间：报错信息通常在尾部，进度信息通常在中部。 |

#### `src/universal_agent/core/execution/process.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 24 | `spawn` | ✓ | command,workdir | asyncio.subprocess.Process | 起一个非交互式 shell 进程。 |
| 53 | `terminate` | ✓ | proc | None | 终止整个进程树，并等它真的退出。 |

#### `src/universal_agent/core/kernel/clock.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 51 | `sleep` | ✓ | clock,seconds | None | 按注入时钟睡眠；FrozenClock 下不真的等待。 |

#### `src/universal_agent/core/kernel/container.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 145 | `_dispose` | ✓ | instance | None |  |

#### `src/universal_agent/core/kernel/errors.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 132 | `as_agent_error` |  | exc | AgentError | 把任意异常包装成 AgentError，保留原始异常为 `__cause__`。 |

#### `src/universal_agent/core/kernel/goal.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 118 | `_clip` |  | text,limit | str |  |
| 123 | `_require_revision` |  | current,revision | None |  |
| 137 | `_next` |  | current,now | Goal |  |
| 143 | `transition` |  | current,action | Goal | None | 纯函数：给定当前状态与动作，算出下一个状态。 |

#### `src/universal_agent/core/kernel/ids.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 22 | `new_session_id` |  | now | SessionId | 生成可读且可排序的会话 ID：`s_20261203T044512_a1b2c3`。 |

#### `src/universal_agent/core/kernel/todo.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 32 | `summarize` |  | items | dict[str, int] | 按状态计数。空列表也返回三个 0，避免调用方到处写 `or 0`。 |

#### `src/universal_agent/core/llm/fold.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 61 | `fold_chunks` |  | chunks | FoldedStream |  |
| 131 | `_builder_for` |  | builders,index,kind | _Builder | 容错：部分 provider 不发 block-start，直接在 delta 里给内容。缺就补一个。 |
| 146 | `_fold_tool_call` |  | builder,finish | ToolCallBlock | None |  |

#### `src/universal_agent/core/llm/openai_compat.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 64 | `_is_loopback` |  | base_url | bool | 这个 base_url 是不是指向本机——环回地址不该交给代理转发。 |
| 261 | `_iter_sse` | ✓ | response | AsyncIterator[str] | 按 SSE 规范拼装 `data:` 行。 |
| 283 | `map_finish_reason` |  | reason | FinishReason |  |
| 306 | `is_overflow` |  | status,body | bool | 这次 400 是"装不下"还是"写错了"。 |
| 319 | `http_error` |  | status,body | LlmError |  |
| 351 | `to_usage` |  | raw,schema | Usage |  |
| 373 | `to_openai_tools` |  | tools | list[dict[str, Any]] |  |
| 387 | `to_openai_messages` |  | messages | list[dict[str, Any]] |  |
| 464 | `_flush_pictures` |  | converted,pictures,call_names,results | None | 把攒下的图合成一条 user 消息，接在这一串工具结果**之后**；没有图就什么都不发。 |
| 493 | `_image_follow_up` |  | pictures,call_names,results | str |  |
| 513 | `_unreadable_notice` |  | missing | str |  |
| 523 | `_file_url_to_path` |  | url | Path | `file:///E:/a/b.jpg` → `E:/a/b.jpg`（Windows），`file:///a/b.jpg` → `/a/b |
| 535 | `_image_url` |  | block | str | None | 把图片块变成可以放进请求的 URL。 |
| 556 | `_user_content` |  | message | str | list[dict[str, Any]] |  |

#### `src/universal_agent/core/llm/registry.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 164 | `_params_from_env` |  | env | dict[str, Any] |  |

#### `src/universal_agent/core/llm/retry.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 39 | `is_retryable` |  | exc | bool |  |
| 43 | `stream_with_retry` | ✓ | open_stream,policy | AsyncIterator[StreamChunk] |  |

#### `src/universal_agent/core/llm/types.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 284 | `text_message` |  | text | TextBlock |  |
| 288 | `user_text` |  | text | UserMessage |  |
| 292 | `assistant_text` |  | text | AssistantMessage |  |
| 296 | `tool_result` |  | tool_call_id,text | ToolResultMessage |  |
| 302 | `message_text` |  | message | str | 取消息的可读文本，用于日志与 CLI 渲染（不用于请求构造）。 |

#### `src/universal_agent/core/observability/logging.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 42 | `setup_logging` |  | level | None | 配置根 logger。重复调用是幂等的（替换 handler，不叠加）。 |

#### `src/universal_agent/core/observability/metrics.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 71 | `assistant_text` |  | events | str | 按时间拼接所有 assistant 文本，用于导出会话记录。 |

#### `src/universal_agent/core/session/commands.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 49 | `parse` |  | text | Command | None | 识别命令；不是命令、或不是**已知**命令时返回 None。 |
| 78 | `run` |  | command,goal | CommandResult | 执行命令，返回「给人看的一句话」与「执行后的目标」。 |
| 91 | `_run_goal` |  | args,goal | CommandResult |  |
| 107 | `describe` |  | goal | str | 当前目标的一句话描述。面向人，和工具里那份面向模型的渲染刻意不同。 |
| 122 | `_clip` |  | text,limit | str |  |

#### `src/universal_agent/core/session/events.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 148 | `int_field` |  | data,key,default | int | 从 JSON 载荷里取整数。`bool` 是 int 的子类，必须排除，否则 True 会被当成 turn=1。 |
| 156 | `is_message_event` |  | event | bool |  |
| 326 | `message_payload` |  | message | dict[str, Any] | 把消息放进 `data["message"]`，保证 JSON 可序列化。 |
| 331 | `event_to_json` |  | event | str |  |
| 335 | `event_from_json` |  | line | SessionEvent |  |

#### `src/universal_agent/core/session/goal.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 21 | `fold_goal` |  | events | Goal | None | 当前目标 = 最后一条 `goal/change` 之后的快照；`clear` 让它变成 None。 |

#### `src/universal_agent/core/session/projection.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 54 | `default_registry` |  |  | ProjectionRegistry |  |
| 70 | `_title` |  | events | str | None |  |
| 78 | `_status` |  | events | str |  |
| 99 | `_message_count` |  | events | int |  |
| 103 | `_last_turn` |  | events | int |  |
| 107 | `_tool_call_count` |  | events | int |  |
| 111 | `_usage` |  | events | dict[str, int] |  |
| 125 | `_model` |  | events | str | None |  |
| 135 | `_preview` |  | events | str | None |  |
| 147 | `latest_todos` |  | events | list[dict[str, Any]] | 当前计划 = 最后一条 `todo/update` 的列表。 |
| 164 | `goal_of` |  | events | dict[str, Any] | None | 当前目标。返回 JSON 形态而不是 `Goal`：投影是给接口与前端用的， |

#### `src/universal_agent/core/session/repair.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 48 | `plan_repair` |  | events | list[RepairAction] |  |
| 119 | `repair` | ✓ | log | list[SessionEvent] | 就地修复并落盘。幂等：修好的日志再跑一次不会产生任何事件。 |
| 129 | `_synthetic_result_text` |  | code | str |  |
| 141 | `_parse` |  | model,event | Any |  |

#### `src/universal_agent/core/session/store.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 278 | `_atomic_write` |  | path,data | None |  |
| 284 | `new_meta` |  | session_id | SessionMeta | 时间由调用方（注入的 Clock）给出，不用 `datetime.now()`：会话列表排序要可测。 |

#### `src/universal_agent/core/session/surface.py`

| 行 | 函数 | async | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|
| 38 | `fold_surface` |  | events | list[Message] |  |
| 42 | `fold_surface_nodes` |  | events | list[tuple[int, Message]] | 折叠后的节点，保留身份 seq。 |
| 87 | `_system_of` |  | event | Message | None | 这条事件是不是一条 system 消息。不是则返回 None。 |
| 100 | `fold_surface_detailed` |  | events | SurfaceFold |  |
| 107 | `_replacements_by_start` |  | events | dict[int, SessionEvent] |  |
| 115 | `_shadowed` |  | events | set[int] | 算出所有被 `surface.replace` 遮蔽的 seq。校验集中在这里—— |
### execution


#### `src/universal_agent/core/execution/base.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 24 | `ExecResult.ok` |  | property | self | bool |  |
| 29 | `ShellRunner.run` | ✓ | — | self,command | ExecResult |  |
| 40 | `FileSystem.read_text` | ✓ | — | self,path | str |  |
| 42 | `FileSystem.write_text` | ✓ | — | self,path,text | int |  |
| 44 | `FileSystem.list_dir` | ✓ | — | self,path | list[str] |  |

#### `src/universal_agent/core/execution/handles.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 75 | `_Stream.__init__` |  | — | self,cap | None |  |
| 82 | `_Stream.size` |  | property | self | int |  |
| 86 | `_Stream.dropped` |  | property | self | int |  |
| 89 | `_Stream.text` |  | — | self | str |  |
| 92 | `_Stream.append` |  | — | self,chunk | None |  |
| 109 | `_Stream.read` |  | — | self,offset,limit | OutputSlice |  |
| 131 | `ExecHandle.__init__` |  | — | self,command,cwd,proc | None |  |
| 161 | `ExecHandle.running` |  | property | self | bool |  |
| 165 | `ExecHandle.status` |  | property | self | str |  |
| 169 | `ExecHandle.elapsed_s` |  | property | self | float |  |
| 173 | `ExecHandle.stdout_size` |  | property | self | int |  |
| 177 | `ExecHandle.stderr_size` |  | property | self | int |  |
| 182 | `ExecHandle._pump` | ✓ | — | self,stream,sink | None |  |
| 193 | `ExecHandle.read` |  | — | self | tuple[OutputSlice, OutputSlice] | 读 stdout / stderr。两个 offset 分别是上一次返回的 `offset`。 |
| 212 | `ExecHandle._wait_exit` | ✓ | — | self | None |  |
| 222 | `ExecHandle.wait` | ✓ | — | self | bool | 等进程结束。 |
| 256 | `ExecHandle.kill` | ✓ | — | self | None | 终止整个进程树并等它落定。幂等。 |
| 264 | `ExecHandle.close` | ✓ | — | self | None | 释放句柄：还在跑就杀掉，然后收掉读协程。输出缓冲不清空——调用方还要读。 |
| 272 | `ExecHandle.result` |  | — | self | ExecResult | 把当前累积的输出折成一次性结果，口径与旧的 `run()` 完全一致。 |
| 299 | `ExecRegistry.__init__` |  | — | self | None |  |
| 305 | `ExecRegistry.max_jobs` |  | property | self | int |  |
| 308 | `ExecRegistry.add` |  | — | self,handle | bool | 登记一个句柄。满了先挤掉已结束的；仍然满员返回 `False`（不抛异常）。 |
| 322 | `ExecRegistry.get` |  | — | self,job_id | ExecHandle | None |  |
| 325 | `ExecRegistry.list` |  | — | self | builtins.list[ExecHandle] |  |
| 331 | `ExecRegistry.running` |  | — | self | builtins.list[ExecHandle] |  |
| 334 | `ExecRegistry._evict_finished` |  | — | self | None |  |
| 339 | `ExecRegistry.discard` |  | — | self,job_id | None |  |
| 344 | `ExecRegistry.kill` | ✓ | — | self,job_id | bool |  |
| 351 | `ExecRegistry.close_all` | ✓ | — | self | None |  |

#### `src/universal_agent/core/execution/local.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 37 | `Workspace.__init__` |  | — | self,root | None |  |
| 43 | `Workspace.root` |  | property | self | Path |  |
| 46 | `Workspace.switch` |  | — | self,root | Path | 换根，返回换之前的值（失败时调用方据此回滚）。 |
| 61 | `Workspace.resolve` |  | — | self,path | Path |  |
| 74 | `Workspace.display` |  | — | self,path | str | 统一用 `/` 分隔。 |
| 87 | `LocalExecution.__init__` |  | — | self,workspace | None |  |
| 92 | `LocalExecution.workspace` |  | property | self | Workspace |  |
| 96 | `LocalExecution.max_output_chars` |  | property | self | int |  |
| 101 | `LocalExecution.read_text` | ✓ | — | self,path | tuple[str, bool] |  |
| 112 | `LocalExecution.write_text` | ✓ | — | self,path,text | int |  |
| 119 | `LocalExecution.list_dir` | ✓ | — | self,path | list[str] |  |
| 130 | `LocalExecution.glob` | ✓ | — | self,pattern | list[str] |  |
| 137 | `LocalExecution.start` | ✓ | — | self,command | ExecHandle | 起一条命令，立刻返回句柄。 |
| 154 | `LocalExecution.run` | ✓ | — | self,command | ExecResult | 启动并等到结束；超时就把进程树杀掉并如实报告 `timed_out`。 |

#### `src/universal_agent/core/execution/output.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 31 | `StreamDecoder.__init__` |  | — | self,sink | None |  |
| 35 | `StreamDecoder.feed` |  | — | self,chunk | None |  |
| 40 | `StreamDecoder.close` |  | — | self | None |  |

### extensions


#### `src/universal_agent/agent/extensions/connector.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 53 | `HttpConnector.__init__` |  | — | self,spec | None |  |
| 70 | `HttpConnector.spec` |  | property | self | ConnectorSpec |  |
| 73 | `HttpConnector.tools` |  | — | self | list[ToolDefinition] |  |
| 76 | `HttpConnector.aclose` | ✓ | — | self | None |  |
| 80 | `HttpConnector._tool` |  | — | self,spec | ToolDefinition |  |
| 95 | `HttpConnector._call` | ✓ | — | self,spec,arguments | ToolOutcome |  |

#### `src/universal_agent/agent/extensions/mcp.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 141 | `McpStdioClient.__init__` |  | — | self,command | None |  |
| 178 | `McpStdioClient.start` | ✓ | — | self | None |  |
| 212 | `McpStdioClient.close` | ✓ | — | self | None |  |
| 237 | `McpStdioClient.__aenter__` | ✓ | — | self | McpStdioClient |  |
| 241 | `McpStdioClient.__aexit__` | ✓ | — | self | None |  |
| 246 | `McpStdioClient.list_tools` | ✓ | — | self | list[McpToolInfo] | 列出工具，跟随 `nextCursor` 翻完所有页。 |
| 289 | `McpStdioClient.call_tool` | ✓ | — | self,name,arguments | McpCallResult | 调用一个工具，把 `content` 块数组拆成"文本 + 图片"两部分。 |
| 344 | `McpStdioClient._request` | ✓ | — | self,method,params | dict[str, Any] |  |
| 386 | `McpStdioClient._notify` | ✓ | — | self,method,params | None |  |
| 389 | `McpStdioClient._write` | ✓ | — | self,payload | None |  |
| 405 | `McpStdioClient._read_loop` | ✓ | — | self | None |  |
| 429 | `McpStdioClient._drain_stderr` | ✓ | — | self | None |  |
| 441 | `McpStdioClient._fail_pending` |  | — | self,reason | None |  |
| 446 | `McpStdioClient._require_proc` |  | — | self | asyncio.subprocess.Process |  |

#### `src/universal_agent/agent/extensions/skill.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 49 | `Skill.matches` |  | — | self,text | bool |  |
| 133 | `SkillRegistry.__init__` |  | — | self,skills | None |  |
| 145 | `SkillRegistry.load_dir` |  | classmethod | cls,root | SkillRegistry | 加载 `<root>/<skill>/SKILL.md`。 |
| 178 | `SkillRegistry.root` |  | property | self | Path | None | 技能目录。安装工具靠它定位落盘位置，不用再传一份配置。 |
| 183 | `SkillRegistry.errors` |  | property | self | tuple[SkillLoadError, ...] |  |
| 186 | `SkillRegistry.add` |  | — | self,skill | None | 运行时装入一个技能（安装工具用）。同名直接覆盖，因为调用方已确认过。 |
| 190 | `SkillRegistry.remove` |  | — | self,name | bool |  |
| 194 | `SkillRegistry.names` |  | property | self | tuple[str, ...] |  |
| 197 | `SkillRegistry.get` |  | — | self,name | Skill | None |  |
| 200 | `SkillRegistry.all` |  | — | self | list[Skill] |  |
| 203 | `SkillRegistry.match` |  | — | self,text | list[Skill] |  |
| 206 | `SkillRegistry.tool_filter` |  | — | self,names,available | list[str] | 把技能声明的工具名（支持 glob）映射到真实工具名。 |
| 223 | `SkillSource.__init__` |  | — | self,registry | None |  |
| 228 | `SkillSource.active` |  | property | self | Skill | None |  |
| 231 | `SkillSource.activate` |  | — | self,name | Skill |  |
| 240 | `SkillSource.observe` |  | — | self,text | None |  |
| 251 | `SkillSource.contribute` |  | — | self | SourceBlock | None |  |
| 264 | `SkillSource.filter_tools` |  | — | self,available | list[str] | 技能声明了 `tools` 时，把工具集收窄到它。 |

### kernel


#### `src/universal_agent/core/kernel/cancel.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 38 | `Cancelled.__init__` |  | — | self,token,message | None |  |
| 43 | `Cancelled.__str__` |  | — | self | str |  |
| 52 | `CancelToken.__init__` |  | — | self | None |  |
| 74 | `CancelToken.cause` |  | property | self | CancelCause | None |  |
| 78 | `CancelToken.reason` |  | property | self | str | None |  |
| 82 | `CancelToken.cancelled` |  | property | self | bool |  |
| 87 | `CancelToken.cancel` |  | — | self,cause | None | 幂等：重复调用保留第一个 cause。 |
| 101 | `CancelToken.raise_if_cancelled` |  | — | self | None |  |
| 105 | `CancelToken.wait` | ✓ | — | self | None | 挂起到被取消。已取消则立即返回（不抛异常，供清理路径使用）。 |
| 109 | `CancelToken.sleep` | ✓ | — | self,seconds | None | 可被取消的 sleep。取消时抛 `Cancelled` 而不是 `TimeoutError`。 |
| 122 | `CancelToken.child` |  | — | self | Self |  |

#### `src/universal_agent/core/kernel/clock.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 16 | `Clock.now` |  | — | self | datetime | 带时区的当前时间（UTC）。 |
| 20 | `Clock.monotonic` |  | — | self | float | 单调秒数，用于测量耗时。 |
| 26 | `SystemClock.now` |  | — | self | datetime |  |
| 29 | `SystemClock.monotonic` |  | — | self | float |  |
| 36 | `FrozenClock.__init__` |  | — | self,start,monotonic_start | None |  |
| 40 | `FrozenClock.now` |  | — | self | datetime |  |
| 43 | `FrozenClock.monotonic` |  | — | self | float |  |
| 46 | `FrozenClock.advance` |  | — | self,seconds | None |  |

#### `src/universal_agent/core/kernel/container.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 33 | `ServiceResolutionError.__init__` |  | — | self,key | None |  |
| 39 | `ServiceCycleError.__init__` |  | — | self,key | None |  |
| 51 | `ServiceContainer.__init__` |  | — | self,parent | None |  |
| 60 | `ServiceContainer.register` |  | — | self,key,instance | None | 注册现成实例，容器**接管其生命周期**（关闭时调用 `aclose()` / `close()`）。 |
| 71 | `ServiceContainer.register_factory` |  | — | self,key,factory | None | 注册惰性单例。factory 接收**拥有该注册的容器**，因此能解析父容器的服务。 |
| 88 | `ServiceContainer.resolve` |  | — | self,key | Any |  |
| 108 | `ServiceContainer.try_resolve` |  | — | self,key | Any | None |  |
| 114 | `ServiceContainer.__contains__` |  | — | self,key | bool |  |
| 119 | `ServiceContainer.child` |  | — | self,name | ServiceContainer |  |
| 124 | `ServiceContainer.aclose` | ✓ | — | self | None | 逆序释放本容器注册或创建的实例。父容器的实例不归子容器管。 |
| 136 | `ServiceContainer._assert_open` |  | — | self | None |  |
| 141 | `ServiceContainer._label` |  | staticmethod | key | str |  |

#### `src/universal_agent/core/kernel/errors.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 81 | `AgentError.__init__` |  | — | self,message | None |  |
| 100 | `AgentError.to_json` |  | — | self | dict[str, Any] |  |
| 110 | `AgentError.__repr__` |  | — | self | str |  |

#### `src/universal_agent/core/kernel/events.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 39 | `TypedEventBus.__init__` |  | — | self | None |  |
| 52 | `TypedEventBus.on` |  | — | self,event,handler | Callable[[], None] | 订阅单个事件，返回取消订阅函数。 |
| 73 | `TypedEventBus.on_any` |  | — | self,handler | Callable[[], None] |  |
| 86 | `TypedEventBus.emit` | ✓ | — | self,event,payload | None |  |
| 93 | `TypedEventBus.serial` | ✓ | — | self,event,payload | None |  |
| 97 | `TypedEventBus.waterfall` | ✓ | — | self,event,payload | Any | 拦截链：每个 handler 收到当前值，返回非 None 即替换。 |
| 110 | `TypedEventBus._snapshot` |  | — | self,event | list[Handler] |  |
| 114 | `TypedEventBus._record_failure` |  | — | self,event,handler,exc | None |  |
| 122 | `TypedEventBus.failures` |  | property | self | tuple[DispatchFailure, ...] |  |
| 125 | `TypedEventBus.listener_count` |  | — | self,event | int |  |
| 130 | `TypedEventBus.clear` |  | — | self | None |  |

#### `src/universal_agent/core/kernel/goal.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 78 | `Goal.finished` |  | property | self | bool |  |
| 101 | `GoalService.get` |  | — | self | Goal | None |  |
| 103 | `GoalService.apply` |  | — | self,action | Goal | None |  |

### llm


#### `src/universal_agent/core/llm/adapter.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 20 | `LlmAdapter.stream` |  | — | self,request | AsyncIterator[StreamChunk] | 流式请求。实现方负责：HTTP 生命周期、SSE 解析、错误分类、取消检查。 |

#### `src/universal_agent/core/llm/meter.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 24 | `TokenMeter.__init__` |  | — | self | None |  |
| 28 | `TokenMeter.record` |  | — | self,usage | None |  |
| 40 | `TokenMeter._pressure` |  | — | self,usage | float | None |  |
| 46 | `TokenMeter.snapshot` |  | — | self | MeterSnapshot |  |

#### `src/universal_agent/core/llm/openai_compat.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 92 | `OpenAiCompatAdapter.__init__` |  | — | self,config | None |  |
| 110 | `OpenAiCompatAdapter.aclose` | ✓ | — | self | None |  |
| 116 | `OpenAiCompatAdapter._headers` |  | — | self,request | dict[str, str] |  |
| 127 | `OpenAiCompatAdapter._payload` |  | — | self,request | dict[str, Any] |  |
| 148 | `OpenAiCompatAdapter.stream` | ✓ | — | self,request | AsyncIterator[StreamChunk] |  |
| 177 | `OpenAiCompatAdapter._parse` | ✓ | — | self,response,cancel | AsyncIterator[StreamChunk] |  |

#### `src/universal_agent/core/llm/registry.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 38 | `LlmRegistry.__init__` |  | — | self | None |  |
| 45 | `LlmRegistry.register` |  | — | self,adapter | None | `name` 是**部署名**（如 `opencode-go`），默认取协议名（如 `openai_compat`）。 |
| 64 | `LlmRegistry.set_default` |  | — | self,selection | None |  |
| 68 | `LlmRegistry.default_selection` |  | property | self | ModelSelection |  |
| 73 | `LlmRegistry.adapter_for` |  | — | self,provider | LlmAdapter |  |
| 81 | `LlmRegistry.prepare` |  | — | self,selection | CallSpec |  |
| 91 | `LlmRegistry.build_request` |  | — | self,spec,messages,tools | LlmRequest |  |
| 110 | `LlmRegistry.aclose` | ✓ | — | self | None |  |
| 119 | `LlmRegistry.from_env` |  | classmethod | cls,env | LlmRegistry | 从环境变量装配一个 OpenAI-compatible provider。 |

#### `src/universal_agent/core/llm/types.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 102 | `Usage.total` |  | — | self | int |  |
| 107 | `Usage.__add__` |  | — | self,other | Usage |  |
| 121 | `SystemMessage.text` |  | property | self | str |  |
| 130 | `DeveloperMessage.text` |  | property | self | str |  |
| 139 | `UserMessage.text` |  | property | self | str |  |
| 151 | `AssistantMessage.text` |  | property | self | str |  |
| 155 | `AssistantMessage.tool_calls` |  | property | self | list[ToolCallBlock] |  |
| 176 | `ToolResultMessage.text` |  | property | self | str |  |
| 180 | `ToolResultMessage.images` |  | property | self | list[ImageBlock] |  |
| 184 | `ToolResultMessage.widgets` |  | property | self | list[WidgetBlock] |  |

### memory


#### `src/universal_agent/agent/memory/store.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 48 | `MemoryStore.__init__` |  | — | self,path | None |  |
| 54 | `MemoryStore.path` |  | property | self | Path |  |
| 57 | `MemoryStore._load` |  | — | self | None |  |
| 69 | `MemoryStore.remember` |  | — | self,text,tags | MemoryRecord |  |
| 79 | `MemoryStore.all` |  | — | self | list[MemoryRecord] |  |
| 82 | `MemoryStore.recent` |  | — | self,limit | list[MemoryRecord] |  |
| 85 | `MemoryStore.search` |  | — | self,query,limit | list[MemoryRecord] |  |
| 106 | `MemorySource.__init__` |  | — | self,store | None |  |
| 112 | `MemorySource.observe` |  | — | self,text | None |  |
| 115 | `MemorySource.contribute` |  | — | self | SourceBlock | None |  |

### observability


#### `src/universal_agent/core/observability/logging.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 18 | `JsonFormatter.format` |  | — | self,record | str |  |
| 38 | `HumanFormatter.__init__` |  | — | self | None |  |

#### `src/universal_agent/core/observability/metrics.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 33 | `SessionMetrics.from_events` |  | classmethod | cls,events | SessionMetrics |  |

### policy


#### `src/universal_agent/core/policy/permission.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 75 | `Rule.matches` |  | — | self,tool,arguments | bool |  |
| 105 | `Approver.approve` | ✓ | — | self,request | ApprovalOutcome |  |
| 109 | `Policy.__init__` |  | — | self | None |  |
| 119 | `Policy.mode` |  | property | self | PermissionMode |  |
| 123 | `Policy.rules` |  | property | self | tuple[Rule, ...] |  |
| 126 | `Policy.check` |  | — | self,tool,arguments,danger | Decision |  |
| 137 | `Policy._by_mode` |  | — | self,danger | Decision |  |

### product


#### `src/universal_agent/app/product/api.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 206 | `ApprovalBroker.__init__` |  | — | self | None |  |
| 211 | `ApprovalBroker.approve` | ✓ | — | self,request | ApprovalOutcome |  |
| 226 | `ApprovalBroker.pending` |  | — | self,session_id | list[ApprovalRequest] |  |
| 230 | `ApprovalBroker.resolve` |  | — | self,call_id,decision | bool |  |
| 241 | `AppState.__init__` |  | — | self,settings | None |  |
| 250 | `AppState.lock` |  | — | self,session_id | asyncio.Lock |  |

#### `src/universal_agent/app/product/cli.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 44 | `ConsoleRenderer.__init__` |  | — | self | None |  |
| 52 | `ConsoleRenderer.attach` |  | — | self,bus | None |  |
| 57 | `ConsoleRenderer._on_chunk` | ✓ | — | self,payload | None |  |
| 68 | `ConsoleRenderer._on_tool_start` | ✓ | — | self,payload | None |  |
| 77 | `ConsoleRenderer._on_tool_finish` | ✓ | — | self,payload | None |  |
| 93 | `ConsoleRenderer.newline` |  | — | self | None |  |
| 102 | `ConsoleApprover.__init__` |  | — | self | None |  |
| 105 | `ConsoleApprover.approve` | ✓ | — | self,request | ApprovalOutcome |  |

#### `src/universal_agent/app/product/config.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 211 | `Settings.session_dir` |  | property | self | Path |  |
| 215 | `Settings.attachments_dir` |  | property | self | Path | 截图等附件的落盘目录。 |
| 224 | `Settings.skills_root` |  | property | self | Path |  |
| 228 | `Settings.load` |  | classmethod | cls | Settings |  |

#### `src/universal_agent/app/product/profiles.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 90 | `StaticSource.__init__` |  | — | self,title,body | None |  |
| 95 | `StaticSource.contribute` |  | — | self | SourceBlock | None |  |

#### `src/universal_agent/app/product/runtime.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 125 | `WorldGroup.tool_names` |  | — | self | tuple[str, ...] |  |
| 130 | `Runtime.__init__` |  | — | self,settings | None |  |
| 181 | `Runtime.create` | ✓ | classmethod | cls,settings | Runtime |  |
| 521 | `Runtime._llm_env` |  | — | self | dict[str, str] | 文件里的配置 + 进程环境里显式覆盖的 UA_LLM_*。 |
| 531 | `Runtime.settings_view` |  | — | self | dict[str, Any] | 给前端的配置投影。**密钥只回掩码**，完整 key 不进 HTTP 响应与日志。 |
| 552 | `Runtime.reload_llm` |  | — | self,env | None | 按当前 `.env` 重建 provider。Agent 是每条消息新建的，下一轮就用新配置。 |
| 556 | `Runtime.usage_view` | ✓ | — | self | dict[str, Any] | 远端额度 + 本地实际消耗的 token。 |
| 595 | `Runtime._remote_quota` | ✓ | — | self,env | dict[str, Any] | 拉取 provider 的额度。TTL 5 分钟；失败时保留上次成功值并标 stale。 |
| 653 | `Runtime.workspace_options` |  | — | self | list[dict[str, Any]] | UI 的工作区候选：当前工作区 + 配置白名单，去重并标注可用性。 |
| 677 | `Runtime.switch_workspace` |  | — | self,raw | dict[str, Any] | 切换工作区。白名单之外一律拒绝——UI 不是越权读文件的口子。 |
| 709 | `Runtime.world_status` |  | — | self | list[dict[str, Any]] | 给前端的投影：开关状态 + 每组占多少工具。 |
| 726 | `Runtime.set_world_enabled` |  | — | self,name,enabled | dict[str, Any] | 整体开关一组工具。返回该组的新状态。 |
| 756 | `Runtime._save_world_state` |  | — | self | None | 把开关状态写盘。失败只记日志：写不进去不该让一次点击变成 500。 |
| 769 | `Runtime.new_session` | ✓ | — | self | SessionLog |  |
| 785 | `Runtime.open_session` | ✓ | — | self,session_id | SessionLog |  |
| 788 | `Runtime.list_sessions` | ✓ | — | self | list[SessionMeta] |  |
| 792 | `Runtime.build_agent` |  | — | self,log | Agent | 按 profile 名造一个 Agent 实例。 |
| 807 | `Runtime.agent` |  | — | self,log | Agent |  |
| 865 | `Runtime._turn_deps` |  | — | self,log | tuple[ToolExecutor, dict[str, object], AgentConfig] | 造**这一轮**要用的三样东西：执行器、服务袋、Agent 配置。 |
| 958 | `Runtime.rebind_agent` |  | — | self,agent,log | None | 给常驻 Agent 换上**这一次请求**的参数。 |
| 991 | `Runtime._make_spawner` |  | — | self,parent_log,approver,permission | SubagentSpawner | 造一个"开子会话并跑完一个 turn"的闭包，交给 `task` 工具。 |
| 1055 | `Runtime.close` | ✓ | — | self | None |  |
| 1105 | `_RelayApprover.__init__` |  | — | self,inner,parent_session | None |  |
| 1109 | `_RelayApprover.approve` | ✓ | — | self,request | ApprovalOutcome |  |

### runtime


#### `src/universal_agent/agent/runtime/agent.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 124 | `_StepBlocked.__init__` |  | — | self,error | None |  |
| 164 | `Agent.__init__` |  | — | self | None |  |
| 227 | `Agent.session_id` |  | property | self | str |  |
| 231 | `Agent.inbox` |  | property | self | SteeringInbox |  |
| 235 | `Agent.cancel_token` |  | property | self | CancelToken |  |
| 239 | `Agent.status` |  | property | self | AgentStatus | 现在在跑 turn 吗。只读快照，外部用它决定"要不要唤醒"。 |
| 245 | `Agent.send` |  | — | self,text | InboxItem |  |
| 248 | `Agent.steer` |  | — | self,text | InboxItem |  |
| 251 | `Agent.inject` |  | — | self,text | InboxItem | 入 next-step 队列，但**不唤醒**——调用方不因为它启动一个 turn。 |
| 261 | `Agent.cancel` |  | — | self,cause | None |  |
| 264 | `Agent.rebind` |  | — | self | None | 常驻 Agent 在两个 turn 之间换掉**每轮参数**。 |
| 303 | `Agent.run_until_idle` | ✓ | — | self | list[TurnResult] |  |
| 312 | `Agent.run_turn` | ✓ | — | self | TurnResult | None |  |
| 331 | `Agent._run_turn` | ✓ | — | self,items | TurnResult |  |
| 401 | `Agent._maybe_compact` | ✓ | — | self,spec,turn | bool | 超过阈值就把最早的一段换成摘要。返回是否真的压掉了东西。 |
| 475 | `Agent._enter_step` | ✓ | — | self,turn,step,texts | StepGate | 问一次 `agent/pre-step`：这一步能不能进。 |
| 500 | `Agent._tool_specs` |  | — | self | list[ToolSchema] | 这一轮发给模型的工具集。 |
| 514 | `Agent._drive` | ✓ | — | self,turn,spec,texts | TurnResult |  |
| 700 | `Agent._run_tools` | ✓ | — | self,calls,turn,step | None |  |
| 782 | `Agent._raise_drift` | ✓ | — | self | None | 算一次漂移，落进下一步的 prompt，同时广播给 UI。 |
| 796 | `Agent._todos_snapshot` |  | — | self | list[tuple[str, str]] | 当前计划的 (内容, 状态) 快照，喂给漂移检测。 |
| 808 | `Agent._persist_state_change` |  | — | self,run | None | 有些工具的产出是**状态**而不是数据，必须单独落一条事件。 |
| 832 | `Agent._messages` |  | — | self,spec | list[Message] | 这一步实际发给模型的消息。 |
| 857 | `Agent._system_text` |  | — | self,spec | str |  |
| 878 | `Agent._admit_system` |  | — | self,spec | None | 文本变了才写一条 `system/message`。 |
| 894 | `Agent._goal_note` |  | — | self | str | None | 只报"有个目标、它什么状态"，**不报原文**。 |
| 910 | `Agent._on_retry` | ✓ | — | self,record,turn,step | None |  |
| 916 | `Agent._persist_partial` |  | — | self,chunks,turn,step,spec,reason | None | 中断/出错的流也要落盘半截内容，否则模型下一轮重复输出同一段。 |

#### `src/universal_agent/agent/runtime/agents_md.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 42 | `AgentsMdSource.__init__` |  | — | self,root | None |  |
| 61 | `AgentsMdSource.observe` |  | — | self,text | None | 每轮开头让自己失效，下一次 `contribute()` 重新读盘。 |
| 66 | `AgentsMdSource.contribute` |  | — | self | SourceBlock | None |  |
| 74 | `AgentsMdSource._load` |  | — | self | SourceBlock | None |  |
| 108 | `AgentsMdSource._discover` |  | — | self | list[Path] | 从 cwd 往上逐层找，返回 **近 → 远** 的顺序。 |
| 129 | `AgentsMdSource._read` |  | — | self,path | str | None |  |
| 143 | `AgentsMdSource._label` |  | — | self,path | str | 给人看的短路径：`AGENTS.md` / `../AGENTS.md`，而不是一长串绝对路径。 |

#### `src/universal_agent/agent/runtime/compact.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 113 | `Compactor.__init__` |  | — | self | None |  |
| 131 | `Compactor.threshold_chars` |  | property | self | int |  |
| 134 | `Compactor.plan` |  | — | self,nodes | CompactionPlan | None | 返回 None 表示"这次不用压"。判断全在这里，调用方不需要知道阈值。 |
| 187 | `Compactor._render` |  | — | self,units | str |  |
| 206 | `Compactor.summarize` | ✓ | — | self,plan | CompactionResult | 生成摘要。失败抛 `CompactionError`，由调用方决定"放弃这次压缩"。 |

#### `src/universal_agent/agent/runtime/context.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 135 | `BuiltContext.trimmed` |  | property | self | bool |  |
| 140 | `ContextBuilder.__init__` |  | — | self | None |  |
| 145 | `ContextBuilder.max_chars` |  | property | self | int |  |
| 148 | `ContextBuilder.build` |  | — | self,nodes | BuiltContext | 装配一次请求要发的消息。 |

#### `src/universal_agent/agent/runtime/drift.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 66 | `DriftDetector.record_call` |  | — | self,name,arguments | None | 记一次工具调用。成功会**清掉**同签名的计数：修好了就不该再被提醒。 |
| 78 | `DriftDetector.record_plan` |  | — | self,todos | None | 记一次计划快照。内容或状态变了就重置停滞计时——`completed` 从 1 变 2 也算推进。 |
| 87 | `DriftDetector.after_step` |  | — | self,step | str | None | 这一步结束时该对模型说什么？没有就返回 None。 |
| 98 | `DriftDetector.detect` |  | — | self,step | list[Drift] | 和 `after_step` 同一套判断，但保留 `code`——UI 要靠它区分两类漂移。 |
| 111 | `DriftDetector._repeat` |  | — | self,step | Drift | None |  |
| 130 | `DriftDetector._stall` |  | — | self,step | Drift | None |  |

#### `src/universal_agent/agent/runtime/inbox.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 38 | `SteeringInbox.__init__` |  | — | self | None |  |
| 42 | `SteeringInbox.push` |  | — | self,text | InboxItem |  |
| 51 | `SteeringInbox.claim_turn` |  | — | self | list[InboxItem] |  |
| 54 | `SteeringInbox.claim_step` |  | — | self | list[InboxItem] |  |
| 57 | `SteeringInbox.return_items` |  | — | self,items | None | 把未消费的输入放回队首（保持原顺序）。 |
| 67 | `SteeringInbox.pending` |  | — | self,kind | int |  |
| 74 | `SteeringInbox.peek` |  | — | self,kind | str | None |  |
| 78 | `SteeringInbox.empty` |  | — | self | bool |  |
| 82 | `SteeringInbox._drain` |  | staticmethod | queue | list[InboxItem] |  |

#### `src/universal_agent/agent/runtime/jobs.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 40 | `JobState.terminal` |  | property | self | bool |  |
| 57 | `JobManager.__init__` |  | — | self | None |  |
| 63 | `JobManager.submit` |  | — | self,name,body | JobInfo |  |
| 72 | `JobManager._run` | ✓ | — | self,job_id,body,token | None |  |
| 109 | `JobManager.get` |  | — | self,job_id | JobInfo | None |  |
| 112 | `JobManager.list` |  | — | self | list[JobInfo] |  |
| 115 | `JobManager.cancel` |  | — | self,job_id,cause | bool |  |
| 122 | `JobManager.wait` | ✓ | — | self,job_id | JobInfo |  |
| 132 | `JobManager.shutdown` | ✓ | — | self | None |  |

#### `src/universal_agent/agent/runtime/prompt.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 64 | `ContextSource.observe` |  | — | self,text | None | 默认什么都不做：静态来源（如项目约定）不需要观察输入。 |
| 67 | `ContextSource.contribute` |  | — | self | SourceBlock | None |  |
| 70 | `ContextSource.filter_tools` |  | — | self,available | list[str] | 按当前状态收窄这一轮的工具集。默认一个都不动。 |
| 102 | `PromptBuilder.build` |  | — | self,ctx | SystemMessage |  |

### session


#### `src/universal_agent/core/session/commands.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 44 | `Command.text` |  | property | self | str | 命令的规范写法，用于回显与日志。 |

#### `src/universal_agent/core/session/events.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 105 | `SessionEvent._require_tz` |  | field_validator('ts'),classmethod | cls,value | datetime |  |
| 110 | `SessionEvent.message` |  | — | self | Message | 取出消息载荷。只对 5 类消息事件有效——控制面事件调用它是代码错误。 |
| 130 | `SessionEvent.tool_result_code` |  | — | self | str | None | 工具结果的三态里，失败/阻断会带 code；成功为 None。 |
| 137 | `SessionEvent.tool_result_value` |  | — | self | dict[str, JsonValue] | None | 工具结果的结构化载荷。旧日志（本字段引入前）返回 None。 |

#### `src/universal_agent/core/session/goal.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 53 | `SessionGoalService.__init__` |  | — | self,log | None |  |
| 57 | `SessionGoalService.get` |  | — | self | Goal | None |  |
| 60 | `SessionGoalService.apply` |  | — | self,action | Goal | None | 校验 → 落事件 → 返回新状态。校验失败抛 `GoalError`，日志一个字不写。 |

#### `src/universal_agent/core/session/log.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 63 | `SessionLog.__init__` |  | — | self,session_id,store,clock | None |  |
| 81 | `SessionLog.create` | ✓ | classmethod | cls,store,clock | SessionLog |  |
| 106 | `SessionLog.load` | ✓ | classmethod | cls,store,clock,session_id | SessionLog |  |
| 114 | `SessionLog.session_id` |  | property | self | SessionId |  |
| 118 | `SessionLog.meta` |  | property | self | SessionMeta |  |
| 122 | `SessionLog.events` |  | property | self | Sequence[SessionEvent] |  |
| 126 | `SessionLog.next_seq` |  | property | self | int |  |
| 129 | `SessionLog.surface` |  | — | self | list[Message] |  |
| 134 | `SessionLog.append` |  | — | self,event_type,data | SessionEvent |  |
| 155 | `SessionLog.flush` | ✓ | — | self | None |  |
| 160 | `SessionLog.system_message` |  | — | self,text | SessionEvent |  |
| 164 | `SessionLog.last_system_text` |  | — | self | str | None | 已经入院的 system 文本。没入过院返回 None。 |
| 187 | `SessionLog.user_message` |  | — | self,text | SessionEvent |  |
| 191 | `SessionLog.assistant_message` |  | — | self,message | SessionEvent |  |
| 206 | `SessionLog.tool_result` |  | — | self,message | SessionEvent |  |
| 228 | `SessionLog.turn_start` |  | — | self,turn | SessionEvent |  |
| 232 | `SessionLog.turn_end` |  | — | self,turn,reason | SessionEvent |  |
| 245 | `SessionLog.step_start` |  | — | self,turn,step | SessionEvent |  |
| 250 | `SessionLog.step_end` |  | — | self,turn,step | SessionEvent |  |
| 254 | `SessionLog.tool_call` |  | — | self,tool_call_id,name,arguments | SessionEvent |  |
| 262 | `SessionLog.tool_start` |  | — | self,tool_call_id | SessionEvent |  |
| 266 | `SessionLog.llm_retry` |  | — | self,attempt,delay,code,message | SessionEvent |  |
| 274 | `SessionLog.approval_asked` |  | — | self,tool_call_id,tool,danger,reason,arguments | SessionEvent |  |
| 287 | `SessionLog.approval_decided` |  | — | self,tool_call_id | SessionEvent |  |
| 295 | `SessionLog.todo_update` |  | — | self,todos | SessionEvent | 计划变更落盘。由 Agent 在 `todo_write` 返回后立刻调用，而不是工具内部写—— |
| 306 | `SessionLog.goal_change` |  | — | self,goal | SessionEvent | 目标变更落盘。 |
| 322 | `SessionLog.compaction` |  | — | self,summary | SessionEvent | 写入压缩记录：一条摘要消息 + 它遮蔽的区间。 |
| 354 | `SessionLog.context_trimmed` |  | — | self | SessionEvent | 写入预算裁剪：一句"更早的 N 组已省略" + 它遮蔽的区间。 |
| 393 | `SessionLog.last_turn` |  | — | self | int |  |
| 397 | `SessionLog.created_at` |  | — | self | datetime |  |

#### `src/universal_agent/core/session/projection.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 28 | `ProjectionRegistry.__init__` |  | — | self | None |  |
| 32 | `ProjectionRegistry.register` |  | — | self,name,fn | None |  |
| 37 | `ProjectionRegistry.compute` |  | — | self,name,events | Any |  |
| 46 | `ProjectionRegistry.compute_all` |  | — | self,events | dict[str, Any] |  |
| 50 | `ProjectionRegistry.names` |  | property | self | tuple[str, ...] |  |

#### `src/universal_agent/core/session/store.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 58 | `SessionStore.append` |  | — | self,session_id,event | None |  |
| 60 | `SessionStore.flush` | ✓ | — | self,session_id | None |  |
| 62 | `SessionStore.load` | ✓ | — | self,session_id | list[SessionEvent] |  |
| 64 | `SessionStore.create` | ✓ | — | self,meta | None |  |
| 66 | `SessionStore.read_meta` | ✓ | — | self,session_id | SessionMeta |  |
| 68 | `SessionStore.list_meta` | ✓ | — | self | list[SessionMeta] |  |
| 70 | `SessionStore.update_meta` | ✓ | — | self,meta | None |  |
| 72 | `SessionStore.delete` | ✓ | — | self,session_id | None |  |
| 74 | `SessionStore.close` | ✓ | — | self | None |  |
| 78 | `JsonlStore.__init__` |  | — | self,root | None |  |
| 84 | `JsonlStore.session_dir` |  | — | self,session_id | Path |  |
| 87 | `JsonlStore.log_path` |  | — | self,session_id | Path |  |
| 90 | `JsonlStore.blob_store` |  | — | self,session_id | BlobStore |  |
| 95 | `JsonlStore.create` | ✓ | — | self,meta | None |  |
| 98 | `JsonlStore._create_sync` |  | — | self,meta | None |  |
| 110 | `JsonlStore.append` |  | — | self,session_id,event | None | 只入内存缓冲。事件信封里不带 session_id，归属由调用方给出。 |
| 114 | `JsonlStore.flush` | ✓ | — | self,session_id | None |  |
| 122 | `JsonlStore._write_sync` |  | — | self,session_id,payload,durable | None |  |
| 132 | `JsonlStore.load` | ✓ | — | self,session_id | list[SessionEvent] |  |
| 135 | `JsonlStore._load_sync` |  | — | self,session_id | list[SessionEvent] |  |
| 183 | `JsonlStore.read_meta` | ✓ | — | self,session_id | SessionMeta |  |
| 186 | `JsonlStore._read_meta_sync` |  | — | self,session_id | SessionMeta |  |
| 197 | `JsonlStore.list_meta` | ✓ | — | self | list[SessionMeta] |  |
| 200 | `JsonlStore._list_meta_sync` |  | — | self | list[SessionMeta] |  |
| 216 | `JsonlStore.close` | ✓ | — | self | None |  |
| 222 | `JsonlStore.update_meta` | ✓ | — | self,meta | None | 改写 meta.json。只动标题一类的元信息，不碰事件流。 |
| 226 | `JsonlStore._update_meta_sync` |  | — | self,meta | None |  |
| 234 | `JsonlStore.delete` | ✓ | — | self,session_id | None | 删除会话：移进 `_trash/`，不 `rmtree`。 |
| 242 | `JsonlStore._delete_sync` |  | — | self,session_id | None |  |
| 257 | `BlobStore.__init__` |  | — | self,root | None |  |
| 260 | `BlobStore.put` |  | — | self,data | str |  |
| 268 | `BlobStore.get` |  | — | self,digest | bytes |  |
| 274 | `BlobStore.path_for` |  | — | self,digest | Path |  |

### tools


#### `src/universal_agent/agent/tools/executor.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 74 | `_StageFailure.__init__` |  | — | self,outcome,decision | None |  |
| 81 | `ToolExecutor.__init__` |  | — | self,registry,policy | None |  |
| 113 | `ToolExecutor.registry` |  | property | self | ToolRegistry |  |
| 117 | `ToolExecutor.policy` |  | property | self | Policy |  |
| 120 | `ToolExecutor.begin_turn` |  | — | self,turn | None | 新一轮开始：清空上一轮的授权记忆。 |
| 131 | `ToolExecutor.run` | ✓ | — | self,call,ctx | ToolRun |  |
| 199 | `ToolExecutor._pre_execute` | ✓ | — | self,call,definition,ctx,parsed | tuple[dict[str, JsonValue], Any] | 跑一次 `tools/pre-execute`，返回 (作数的参数, 解析后的参数对象)。 |
| 264 | `ToolExecutor._post_execute` | ✓ | — | self,call,definition,ctx,outcome | ToolOutcome | 跑一次 `tools/post-execute`，允许替换/屏蔽结果。 |
| 303 | `ToolExecutor.run_batch` | ✓ | — | self,calls,ctx | list[ToolRun] | 同批次工具：只有**全部** `concurrency_safe` 且**全部**自动放行才并行。 |
| 316 | `ToolExecutor._parallelizable` |  | — | self,call | bool |  |
| 329 | `ToolExecutor._ask` | ✓ | — | self,call,definition,ctx,decision,arguments | tuple[ToolOutcome, Decision] | None | 返回 None 表示已批准，返回 (outcome, decision) 表示被拒/超时。 |
| 402 | `ToolExecutor._maybe_spill` | ✓ | — | self,outcome,definition,call,ctx | ToolOutcome | 超长结果落盘，回给模型的是"预览 + 去哪儿拿"。 |
| 443 | `ToolExecutor._validate_output` |  | — | self,definition,outcome | ToolOutcome | 按 `output_model` 校验结果的结构化载荷。 |
| 462 | `ToolExecutor._notify_decided` | ✓ | — | self,request,outcome | None |  |
| 468 | `ToolExecutor._execute` | ✓ | — | self,definition,args,ctx | ToolOutcome |  |
| 489 | `ToolExecutor._guard` | ✓ | — | self,awaitable,definition,cancel | ToolOutcome | 执行 + 超时 + 取消。三条通道谁是第一个到的，就按谁处理。 |
| 521 | `ToolExecutor._finish` |  | — | self,call,outcome,decision,started | ToolRun |  |

#### `src/universal_agent/agent/tools/registry.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 36 | `ToolRegistry.__init__` |  | — | self | None |  |
| 39 | `ToolRegistry.register` |  | — | self,definition | ToolDefinition |  |
| 50 | `ToolRegistry.extend` |  | — | self,definitions | list[str] |  |
| 53 | `ToolRegistry.unregister` |  | — | self,name | bool | 摘掉一个工具，返回是否真的摘掉了。 |
| 62 | `ToolRegistry.get` |  | — | self,name | ToolDefinition | None |  |
| 65 | `ToolRegistry.require` |  | — | self,name | ToolDefinition |  |
| 72 | `ToolRegistry.names` |  | property | self | tuple[str, ...] |  |
| 75 | `ToolRegistry.__len__` |  | — | self | int |  |
| 78 | `ToolRegistry.schemas` |  | — | self,only | list[ToolSchema] | 导出给模型的工具描述。`only` 用于 Skill 限制可见工具集。 |
| 86 | `ToolRegistry.subset` |  | — | self,names | ToolRegistry |  |

#### `src/universal_agent/agent/tools/spill.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 41 | `SpillStore.__init__` |  | — | self,root | None |  |
| 55 | `SpillStore.max_inline_chars` |  | property | self | int |  |
| 58 | `SpillStore.should_spill` |  | — | self,content | bool |  |
| 61 | `SpillStore.write` | ✓ | — | self,content | SpillRef | None | 写盘并返回引用。返回 None 表示没写成——调用方必须保留原始文本。 |
| 80 | `SpillStore.preview` |  | — | self,content | str |  |
| 88 | `SpillStore.render` |  | — | self,ref,preview | str | 回给模型的文本：先说清去哪儿拿，再给能立刻用的那部分。 |

#### `src/universal_agent/agent/tools/types.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 71 | `ActionResult.ok` |  | property | self | bool |  |
| 131 | `ToolContext.require` |  | — | self,key,typ | T |  |
| 137 | `ToolContext.optional` |  | — | self,key,typ | T | None |  |
| 188 | `ToolDefinition.schema` |  | — | self | ToolSchema |  |
| 209 | `ToolError.__init__` |  | — | self,message | None |  |

### visual


#### `src/universal_agent/app/visual/contract.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 52 | `_Inspector.__init__` |  | — | self | None |  |
| 58 | `_Inspector.handle_starttag` |  | — | self,tag,attrs | None |  |
| 81 | `_Inspector.handle_startendtag` |  | — | self,tag,attrs | None |  |

### worlds


#### `src/universal_agent/app/worlds/home/caps.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 56 | `HomeStore.observe` |  | — | self | HomeSnapshot |  |
| 58 | `HomeStore.turn_on` | ✓ | — | self,target | Entity |  |
| 60 | `HomeStore.turn_off` | ✓ | — | self,target | Entity |  |
| 62 | `HomeStore.set_brightness` | ✓ | — | self,target,level | Entity |  |
| 64 | `HomeStore.lock` | ✓ | — | self,target | Entity |  |
| 66 | `HomeStore.unlock` | ✓ | — | self,target | Entity |  |

#### `src/universal_agent/app/worlds/home/ha.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 63 | `HaRejected.__init__` |  | — | self,status,body | None |  |
| 77 | `HaHomeStore.__init__` |  | — | self,base_url,token | None |  |
| 106 | `HaHomeStore.probe` |  | — | self | int | 启动自检：连不上、或 token 无效，就在这里失败。 |
| 128 | `HaHomeStore.observe` |  | — | self | HomeSnapshot |  |
| 133 | `HaHomeStore.turn_on` | ✓ | — | self,target | Entity |  |
| 136 | `HaHomeStore.turn_off` | ✓ | — | self,target | Entity |  |
| 139 | `HaHomeStore.set_brightness` | ✓ | — | self,target,level | Entity |  |
| 152 | `HaHomeStore.lock` | ✓ | — | self,target | Entity |  |
| 155 | `HaHomeStore.unlock` | ✓ | — | self,target | Entity |  |
| 160 | `HaHomeStore._act` | ✓ | — | self,target,domain,service,data,satisfied | Entity |  |
| 196 | `HaHomeStore._await_state` | ✓ | — | self,target,satisfied | Entity | 等到状态满足期望，或等到超时。 |
| 222 | `HaHomeStore._refresh` |  | — | self | None |  |
| 265 | `HaHomeStore._cached` |  | — | self,target | Entity | None |  |
| 269 | `HaHomeStore._require` |  | — | self,target,domain | Entity |  |
| 291 | `HaHomeStore._request` |  | — | self,method,path,payload | Any |  |
| 299 | `HaHomeStore._http` |  | — | self,method,path,payload | Any |  |

#### `src/universal_agent/app/worlds/home/mock.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 43 | `MockHomeStore.__init__` |  | — | self | None |  |
| 80 | `MockHomeStore.inject` |  | — | self,entity_id,fault | None | 给某个实体注入故障。`None` 表示恢复正常。 |
| 89 | `MockHomeStore.observe` |  | — | self | HomeSnapshot |  |
| 95 | `MockHomeStore.turn_on` | ✓ | — | self,target | Entity |  |
| 101 | `MockHomeStore.turn_off` | ✓ | — | self,target | Entity |  |
| 107 | `MockHomeStore.set_brightness` | ✓ | — | self,target,level | Entity |  |
| 116 | `MockHomeStore.lock` | ✓ | — | self,target | Entity |  |
| 122 | `MockHomeStore.unlock` | ✓ | — | self,target | Entity |  |
| 134 | `MockHomeStore._require` |  | — | self,target,expected,action | Entity | 三道检查：存不存在、离不离线、类型对不对。 |

#### `src/universal_agent/app/worlds/home/model.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 85 | `HomeSnapshot.find` |  | — | self,entity_id | Entity | None |  |
| 88 | `HomeSnapshot.ids` |  | — | self | list[str] |  |
| 100 | `HomeError.__init__` |  | — | self,status,message | None |  |

#### `src/universal_agent/app/worlds/home/mqtt.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 84 | `MqttHomeStore.__init__` |  | — | self,host,port | None |  |
| 116 | `MqttHomeStore.start` |  | — | self | None | 同步连接并订阅。幂等。 |
| 152 | `MqttHomeStore.close` |  | — | self | None |  |
| 161 | `MqttHomeStore._on_connect` |  | — | self,client,userdata,flags,reason_code,properties | None |  |
| 170 | `MqttHomeStore._on_message` |  | — | self,client,userdata,message | None |  |
| 191 | `MqttHomeStore.is_connected` |  | property | self | bool | broker 当前是否处于已连接状态。连接断开时页面必须能和"设备离线"区分开。 |
| 195 | `MqttHomeStore.updated_at` |  | — | self | dict[str, float] | entity_id → 最后一次收到 state 的墙钟时间（Unix 秒）。 |
| 205 | `MqttHomeStore.observe` |  | — | self | HomeSnapshot | 读缓存，不发请求。 |
| 216 | `MqttHomeStore.turn_on` | ✓ | — | self,target | Entity |  |
| 219 | `MqttHomeStore.turn_off` | ✓ | — | self,target | Entity |  |
| 222 | `MqttHomeStore.set_brightness` | ✓ | — | self,target,level | Entity |  |
| 225 | `MqttHomeStore.lock` | ✓ | — | self,target | Entity |  |
| 228 | `MqttHomeStore.unlock` | ✓ | — | self,target | Entity |  |
| 233 | `MqttHomeStore._act` | ✓ | — | self,target,payload,expected,action | Entity |  |
| 238 | `MqttHomeStore._publish_and_wait` |  | — | self,target,payload,expected,action | Entity | publish → 等回话 → 返回最新状态。失败抛 `HomeError`。 |

#### `src/universal_agent/app/worlds/mobile/adb.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 200 | `AdbMobileStore.__init__` |  | — | self,serial | None |  |
| 243 | `AdbMobileStore.device_info` | ✓ | — | self | DeviceInfo |  |
| 290 | `AdbMobileStore.list_devices` | ✓ | — | self | list[ConnectedDevice] | 列出 `adb devices` 里的**全部**设备，并标出当前操作的是哪台。 |
| 318 | `AdbMobileStore.current_app` | ✓ | — | self | ForegroundApp | None | 轻量查前台，不 dump 控件树。 |
| 328 | `AdbMobileStore.observe` | ✓ | — | self | MobileSnapshot |  |
| 365 | `AdbMobileStore.capture_png` | ✓ | — | self | bytes | 抓一张屏，返回**原始字节**（不落盘）。 |
| 380 | `AdbMobileStore.screenshot` | ✓ | — | self | ScreenshotRef |  |
| 383 | `AdbMobileStore.tap` | ✓ | — | self,x,y | None | 点一下 (x, y)。 |
| 393 | `AdbMobileStore.press_key` | ✓ | — | self,key | None | 按系统键。键名是闭集，认不出来的在类型层就被拒绝。 |
| 405 | `AdbMobileStore.unicode_text_supported` | ✓ | — | self | bool | 设备端当前输入法能不能收非 ASCII。 |
| 417 | `AdbMobileStore.input_text` | ✓ | — | self,text | None | 往**当前焦点控件**输入一段文本。 |
| 446 | `AdbMobileStore.clear_text` | ✓ | — | self | None | 清空**当前焦点控件**里的文字。 |
| 466 | `AdbMobileStore.list_packages` | ✓ | — | self,query | list[str] | 设备上已安装的包名（升序、去重），可按子串过滤。 |
| 485 | `AdbMobileStore.swipe` | ✓ | — | self,start_x,start_y,end_x,end_y,duration_ms | SwipeDelivery | 从 (start_x, start_y) 划到 (end_x, end_y)，然后**等内容停住**。 |
| 518 | `AdbMobileStore.home_component` | ✓ | — | self | str | None | 本机的桌面组件（`pkg/.Activity`）。 |
| 547 | `AdbMobileStore.launch_app` | ✓ | — | self,package,activity | None | 启动一个 App，并**等到前台真的切过去**（或等满上限）。 |
| 620 | `AdbMobileStore.open_uri` | ✓ | — | self,uri | str | None | 用 deep link 直达页面：`am start -a VIEW -d <uri>`，返回解析出的目标包名。 |
| 655 | `AdbMobileStore._resolve_launcher` | ✓ | — | self,package | str | None | 问系统这个包的 launcher 组件；问不到（或答案不是这个包）返回 None。 |
| 683 | `AdbMobileStore._wait_foreground` | ✓ | — | self,package | None | 等前台包名变成 `package`；等满就返回，**不抛**。 |
| 699 | `AdbMobileStore._settle` | ✓ | — | self | None | 等界面稳定：连续两次看到同一个前台就算稳了。 |
| 717 | `AdbMobileStore._focused_safely` | ✓ | — | self | str | None | settle 期间读前台失败不算错：动作已经执行了，不该因为它反手报一个错。 |
| 725 | `AdbMobileStore._settle_content` | ✓ | — | self | SwipeDelivery | 等**内容**停住：连续两次 dump 完全一致才算静止。 |
| 769 | `AdbMobileStore._dump_xml_safely` | ✓ | — | self | str | None | settle 期间 dump 失败可以接受：界面在动时 uiautomator 本来就可能拿不到根节点。 |
| 777 | `AdbMobileStore._resolve_auto` | ✓ | — | self | None | 把 `serial="auto"` 解析成实际设备。**只解析一次**，之后固定。 |
| 827 | `AdbMobileStore._probe` | ✓ | — | self | DeviceState | 确认这一台设备**就在列表里且状态是 device**。 |
| 871 | `AdbMobileStore._device_rows` | ✓ | — | self | dict[str, str] |  |
| 875 | `AdbMobileStore._text` | ✓ | — | self,args | str |  |
| 879 | `AdbMobileStore._dump_xml` | ✓ | — | self | str | 导出一次界面。**瞬时失败要重试**——这不是防御性编程，是真机上撞到的： |
| 912 | `AdbMobileStore._foreground` | ✓ | — | self | ForegroundApp | None | 当前前台组件：两个**互不相干**的信息源，第一个拿不到才问第二个。 |
| 930 | `AdbMobileStore._foreground_from_window` | ✓ | — | self | ForegroundApp | None |  |
| 946 | `AdbMobileStore._foreground_from_activity` | ✓ | — | self | ForegroundApp | None |  |
| 958 | `AdbMobileStore._display_geometry` | ✓ | — | self | tuple[tuple[int, int] | None, int | None] | 问 WindowManager 当前朝向下的屏幕尺寸与旋转角；问不到返回 `(None, None)`。 |
| 975 | `AdbMobileStore._screen_state` | ✓ | — | self | tuple[ScreenState, bool | None] | 屏幕亮不亮、是不是锁屏。两者都来自系统状态，与控件树互不相干。 |
| 993 | `AdbMobileStore._run` | ✓ | — | self,args | bytes |  |
| 1049 | `AdbMobileStore.close` |  | — | self | None | 没有需要释放的进程或连接。 |

#### `src/universal_agent/app/worlds/mobile/attachments.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 45 | `AttachmentStore.__init__` |  | — | self,root | None |  |
| 57 | `AttachmentStore.root` |  | property | self | Path |  |
| 60 | `AttachmentStore.save_png` |  | — | self,data | ScreenshotRef |  |
| 96 | `AttachmentStore.absolute` |  | — | self,ref | Path | 引用的**绝对路径**。 |
| 106 | `AttachmentStore.save_model_jpeg` |  | — | self,data | ScreenshotRef | 把截图压成给模型看的 `.jpg` 并落盘，返回引用（供 `ToolImage.path` 用）。 |
| 116 | `AttachmentStore.save_image` |  | — | self,data,media_type | ScreenshotRef | 外部来源（MCP server / 第三方工具）给的图片字节 → 落盘并返回引用。 |
| 129 | `AttachmentStore._store_jpeg` |  | — | self,jpeg | ScreenshotRef |  |

#### `src/universal_agent/app/worlds/mobile/caps.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 144 | `MobileStore.device_info` | ✓ | — | self | DeviceInfo |  |
| 146 | `MobileStore.list_devices` | ✓ | — | self | list[ConnectedDevice] |  |
| 148 | `MobileStore.current_app` | ✓ | — | self | ForegroundApp | None |  |
| 150 | `MobileStore.observe` | ✓ | — | self | MobileSnapshot |  |
| 152 | `MobileStore.screenshot` | ✓ | — | self | ScreenshotRef |  |
| 154 | `MobileStore.capture_png` | ✓ | — | self | bytes |  |
| 156 | `MobileStore.tap` | ✓ | — | self,x,y | None |  |
| 158 | `MobileStore.press_key` | ✓ | — | self,key | None |  |
| 160 | `MobileStore.input_text` | ✓ | — | self,text | None |  |
| 162 | `MobileStore.clear_text` | ✓ | — | self | None |  |
| 164 | `MobileStore.unicode_text_supported` | ✓ | — | self | bool |  |
| 166 | `MobileStore.list_packages` | ✓ | — | self,query | list[str] |  |
| 168 | `MobileStore.launch_app` | ✓ | — | self,package,activity | None |  |
| 170 | `MobileStore.open_uri` | ✓ | — | self,uri | str | None |  |
| 172 | `MobileStore.swipe` | ✓ | — | self,start_x,start_y,end_x,end_y,duration_ms | SwipeDelivery |  |
| 176 | `MobileStore.home_component` | ✓ | — | self | str | None |  |
| 227 | `TapArgs._require_target` |  | model_validator(mode='after') | self | TapArgs |  |
| 356 | `LaunchArgs._require_target` |  | model_validator(mode='after') | self | LaunchArgs |  |
| 551 | `WheelArgs._require_locator` |  | model_validator(mode='after') | self | WheelArgs |  |
| 598 | `ScrollToArgs._require_target` |  | model_validator(mode='after') | self | ScrollToArgs |  |

#### `src/universal_agent/app/worlds/mobile/fake.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 177 | `_FakeWheel.__init__` |  | — | self,node,values,index | None |  |
| 194 | `_FakeWheel.handles` |  | — | self,start_x,start_y,end_x,end_y | bool | 这次滑动打在滚轮上吗：竖直方向、起点落在滚轮的横向范围与纵向邻域内。 |
| 200 | `_FakeWheel.drag` |  | — | self,start_y,end_y | str | None | 按拖动距离移动 index，返回新值；低于 touch slop 视为没动（返回 None）。 |
| 217 | `FakeMobileStore.__init__` |  | — | self | None |  |
| 283 | `FakeMobileStore.set_offline` |  | — | self,value | None |  |
| 286 | `FakeMobileStore.set_timeout` |  | — | self,value | None |  |
| 289 | `FakeMobileStore.set_screen_state` |  | — | self | None | 让接下来的观察"看不见界面"：熄屏 / 变暗 / 息屏显示，或亮着但停在锁屏。 |
| 299 | `FakeMobileStore.set_unstable` |  | — | self,value | None | 模拟"等到上限界面还没停"：swipe 返回 stable=False，判定必须放弃结论。 |
| 303 | `FakeMobileStore.set_scroll_behavior` |  | — | self,mode | None |  |
| 306 | `FakeMobileStore.set_scrollable` |  | — | self,value | None | 关掉容器的 scrollable 标记：模拟自绘列表（能滚但不上报）。 |
| 312 | `FakeMobileStore.set_scroll_pages` |  | — | self,pages | None |  |
| 318 | `FakeMobileStore.use_page` |  | — | self,index | None | 直接跳到某一页（测试用：覆盖"已经滚过一段再反向"这类前置状态）。 |
| 325 | `FakeMobileStore.use_screen` |  | — | self,name | None | 直接切到某一屏（测试/演示用，不经过点击）。 |
| 337 | `FakeMobileStore.install_wheel` |  | — | self | None | 把当前屏换成"带一个滚轮的一屏"，之后的竖直滑动会按格拨动这个轮子。 |
| 375 | `FakeMobileStore.set_screen` |  | — | self | None |  |
| 388 | `FakeMobileStore.device_info` | ✓ | — | self | DeviceInfo |  |
| 393 | `FakeMobileStore.list_devices` | ✓ | — | self | list[ConnectedDevice] |  |
| 405 | `FakeMobileStore.current_app` | ✓ | — | self | ForegroundApp | None |  |
| 410 | `FakeMobileStore.observe` | ✓ | — | self | MobileSnapshot |  |
| 424 | `FakeMobileStore.tap` | ✓ | — | self,x,y | None |  |
| 436 | `FakeMobileStore.press_key` | ✓ | — | self,key | None |  |
| 446 | `FakeMobileStore.home_component` | ✓ | — | self | str | None |  |
| 451 | `FakeMobileStore.unicode_text_supported` | ✓ | — | self | bool |  |
| 455 | `FakeMobileStore.input_text` | ✓ | — | self,text | None |  |
| 469 | `FakeMobileStore.clear_text` | ✓ | — | self | None |  |
| 483 | `FakeMobileStore.list_packages` | ✓ | — | self,query | list[str] |  |
| 492 | `FakeMobileStore.launch_app` | ✓ | — | self,package,activity | None |  |
| 508 | `FakeMobileStore.register_uri` |  | — | self,uri | None | 注册一条 deep link：`open_uri(uri)` 会切到 `screen`，并报出 `package`。 |
| 517 | `FakeMobileStore.open_uri` | ✓ | — | self,uri | str | None |  |
| 535 | `FakeMobileStore.swipe` | ✓ | — | self,start_x,start_y,end_x,end_y,duration_ms | SwipeDelivery | 滑一页。 |
| 567 | `FakeMobileStore.capture_png` | ✓ | — | self | bytes |  |
| 572 | `FakeMobileStore.screenshot` | ✓ | — | self | ScreenshotRef |  |
| 583 | `FakeMobileStore._apply` |  | — | self,name | None |  |
| 592 | `FakeMobileStore._apply_page` |  | — | self | None | 把当前页的节点装到"屏幕"上。容器是否标记 scrollable 由开关决定。 |
| 608 | `FakeMobileStore._guard` |  | — | self | None |  |

#### `src/universal_agent/app/worlds/mobile/model.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 84 | `DeviceInfo._fill_panel_from_current` |  | model_validator(mode='after') | self | Self | 没单独给面板尺寸时，按当前朝向反推：横屏下当前尺寸是面板尺寸转了 90°。 |
| 96 | `DeviceInfo.resolution` |  | property | self | str | None | `宽x高`，当前朝向。 |
| 103 | `DeviceInfo.orientation` |  | property | self | str | None | 「横屏」/「竖屏」；没问到旋转角时为 None，不猜。 |
| 162 | `UiNode.label` |  | — | self | str | 节点的一句话标签。优先可见文本，其次无障碍描述，最后类名。 |
| 179 | `ForegroundApp.component` |  | property | self | str |  |
| 258 | `MobileSnapshot.unseen` |  | property | self | str | None | 这份快照**代表不了用户眼前的界面**时返回原因，否则返回 None。 |
| 303 | `ScreenshotRef.human_size` |  | property | self | str |  |
| 576 | `MobileError.__init__` |  | — | self,status,message | None |  |

#### `src/universal_agent/app/worlds/mobile/verify.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 57 | `Verdict.ok` |  | property | self | bool |  |

#### `src/universal_agent/app/worlds/mobile/vision.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 400 | `VisionLocator.locate` | ✓ | — | self | str | 返回模型的**原始文本**，解析由调用方做（解析规则要能单独测）。 |
| 416 | `VisionEnumerator.enumerate` | ✓ | — | self | str | 返回模型的**原始文本**，格式解析交给调用方。 |
| 446 | `OpenAiVisionLocator.__init__` |  | — | self,adapter,model | None |  |
| 471 | `OpenAiVisionLocator.locate` | ✓ | — | self | str |  |
| 482 | `OpenAiVisionLocator.enumerate` | ✓ | — | self | str |  |
| 494 | `OpenAiVisionLocator._ask` | ✓ | — | self | str |  |
| 573 | `OpenAiVisionLocator.aclose` | ✓ | — | self | None |  |

#### `src/universal_agent/app/worlds/music/model.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 33 | `Track.label` |  | property | self | str | 给人看的一行：`歌手 - 歌名`，缺歌手时只有歌名。 |
| 37 | `Track.query` |  | — | self | str | 拿去搜索的关键词。歌手在前，命中率比只搜歌名高得多。 |

#### `src/universal_agent/app/worlds/music/providers/fake.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 35 | `FakeMusicProvider.__init__` |  | — | self | None |  |
| 39 | `FakeMusicProvider._track` |  | — | self,index | Track |  |
| 50 | `FakeMusicProvider.now_playing` | ✓ | — | self | NowPlaying |  |
| 61 | `FakeMusicProvider.search` | ✓ | — | self,query | list[Track] |  |
| 76 | `FakeMusicProvider.play` | ✓ | — | self,track | PlayTarget |  |

#### `src/universal_agent/app/worlds/music/providers/kugou.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 226 | `KuGouProvider.__init__` |  | — | self | None |  |
| 244 | `KuGouProvider._read_once` |  | — | self | tuple[str, bool, str] | 读一次标题并还原，返回 `(还原结果, 是否完整, 原始标题)`。 |
| 271 | `KuGouProvider.now_playing` | ✓ | — | self | NowPlaying |  |
| 312 | `KuGouProvider.search` | ✓ | — | self,query | list[Track] |  |
| 378 | `KuGouProvider._target_url` |  | — | self,track,query | tuple[str, str] | 返回 `(url, mode)`。有 hash 就直链歌曲页，否则退回搜索结果页。 |
| 393 | `KuGouProvider.play` | ✓ | — | self,track | PlayTarget |  |

#### `src/universal_agent/app/worlds/music/seam.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 39 | `MusicError.__init__` |  | — | self,message | None |  |
| 56 | `MusicProvider.now_playing` | ✓ | — | self | NowPlaying |  |
| 58 | `MusicProvider.search` | ✓ | — | self,query | list[Track] |  |
| 62 | `MusicProvider.play` | ✓ | — | self,track | PlayTarget |  |
| 78 | `MusicSeam.__init__` |  | — | self | None |  |
| 83 | `MusicSeam.register` |  | — | self,provider | MusicProvider |  |
| 89 | `MusicSeam.extend` |  | — | self,providers | list[str] |  |
| 92 | `MusicSeam.has` |  | — | self,capability | bool |  |
| 95 | `MusicSeam.names` |  | — | self | tuple[str, ...] |  |
| 98 | `MusicSeam._pick` |  | — | self,capability | MusicProvider |  |
| 108 | `MusicSeam.clamp_limit` |  | — | self,value | int |  |
| 113 | `MusicSeam.now_playing` | ✓ | — | self | NowPlaying |  |
| 116 | `MusicSeam.search` | ✓ | — | self,query | list[Track] |  |
| 126 | `MusicSeam.play` | ✓ | — | self,track | PlayTarget |  |

#### `src/universal_agent/app/worlds/news/model.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 50 | `NewsItem._summary_must_be_substantial` |  | model_validator(mode='after') | self | NewsItem | 短摘要不许自称完整。 |

#### `src/universal_agent/app/worlds/news/providers/fake.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 28 | `FakeNewsProvider.weekly` | ✓ | — | self | NewsDigest |  |

#### `src/universal_agent/app/worlds/news/providers/rss.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 387 | `RssNewsProvider.__init__` |  | — | self | None |  |
| 406 | `RssNewsProvider.parse_feed` |  | — | self,body | list[NewsItem] | 解析一个 RSS/Atom 文档。用 stdlib，不引入 feedparser—— |
| 450 | `RssNewsProvider._fetch_one` | ✓ | — | self,client,name,url | tuple[str, list[NewsItem] | None, str] | 返回 `(源名, 条目, 失败原因)`。单源失败不抛异常——6 个源挂 1 个是常态。 |
| 466 | `RssNewsProvider.weekly` | ✓ | — | self | NewsDigest |  |

#### `src/universal_agent/app/worlds/news/seam.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 35 | `NewsError.__init__` |  | — | self,message | None |  |
| 46 | `NewsProvider.weekly` | ✓ | — | self | NewsDigest |  |
| 57 | `NewsSeam.__init__` |  | — | self | None |  |
| 62 | `NewsSeam.register` |  | — | self,provider | NewsProvider |  |
| 68 | `NewsSeam.extend` |  | — | self,providers | list[str] |  |
| 71 | `NewsSeam.has` |  | — | self,capability | bool |  |
| 74 | `NewsSeam.names` |  | — | self | tuple[str, ...] |  |
| 77 | `NewsSeam._pick` |  | — | self,capability | NewsProvider |  |
| 87 | `NewsSeam.clamp_days` |  | — | self,value | int |  |
| 92 | `NewsSeam.clamp_limit` |  | — | self,value | int |  |
| 98 | `NewsSeam.clamp_coverage` |  | staticmethod | value | int |  |
| 103 | `NewsSeam.weekly` | ✓ | — | self | NewsDigest |  |

#### `src/universal_agent/app/worlds/web/extract.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 44 | `_TextCollector.__init__` |  | — | self | None |  |
| 49 | `_TextCollector.handle_starttag` |  | — | self,tag,attrs | None |  |
| 55 | `_TextCollector.handle_startendtag` |  | — | self,tag,attrs | None |  |
| 59 | `_TextCollector.handle_endtag` |  | — | self,tag | None |  |
| 65 | `_TextCollector.handle_data` |  | — | self,data | None |  |
| 69 | `_TextCollector.text` |  | — | self | str |  |

#### `src/universal_agent/app/worlds/web/providers/http.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 63 | `HttpFetchProvider.__init__` |  | — | self | None |  |
| 75 | `HttpFetchProvider.search` | ✓ | — | self,query | list[WebHit] | 不声明 `SEARCH`，所以这里**永远不会被执行**；写上只为满足 `WebProvider` 的形状。 |
| 86 | `HttpFetchProvider.validate` |  | — | self,url | None |  |
| 102 | `HttpFetchProvider.decode` |  | staticmethod | content,encoding | str | 中文站点的 Content-Type 经常漏 charset，httpx 就退回 latin-1。 |
| 121 | `HttpFetchProvider.fetch` | ✓ | — | self,url | WebPage |  |

#### `src/universal_agent/app/worlds/web/seam.py`

| 行 | 类.方法 | async | 装饰器 | 参数 | 返回 | 摘要 |
|---:|---|:--:|---|---|---|---|
| 31 | `WebError.__init__` |  | — | self,message | None |  |
| 48 | `WebProvider.fetch` | ✓ | — | self,url | WebPage |  |
| 52 | `WebProvider.search` | ✓ | — | self,query | list[WebHit] |  |
| 64 | `WebSeam.__init__` |  | — | self | None |  |
| 80 | `WebSeam.register` |  | — | self,provider | WebProvider |  |
| 86 | `WebSeam.extend` |  | — | self,providers | list[str] |  |
| 89 | `WebSeam.has` |  | — | self,capability | bool |  |
| 92 | `WebSeam.names` |  | — | self | tuple[str, ...] |  |
| 95 | `WebSeam._pick` |  | — | self,capability | WebProvider |  |
| 105 | `WebSeam.clamp_chars` |  | — | self,value | int |  |
| 110 | `WebSeam.clamp_timeout` |  | — | self,value | float |  |
| 115 | `WebSeam.fetch` | ✓ | — | self,url | WebPage |  |
| 134 | `WebSeam.search` | ✓ | — | self,query | list[WebHit] |  |