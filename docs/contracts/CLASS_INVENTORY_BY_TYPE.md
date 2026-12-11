# 代码清单：按 Java 类型心智重排（源码核实）

> 生成于 2026-12-11 · 只读 AST 扫描 `src/universal_agent/` 全部 124 个 `.py` · 共 **326 个类**。
> Java 按类型分目录（model/service/…），本项目按职责分目录（core/agent/app）。本文件只**换一种排列方式**，不改代码、不改架构。

## 为什么看起来散，但类一个不少

| Java 习惯 | 本项目做法 | 类数 |
|---|---|---:|
| 实体类放 model/，类名带 Entity/Dto 后缀 | pydantic Model 就近定义在使用的模块旁，无后缀 | 161 |
| interface 单独目录，类名带 I 前缀 | `Protocol` 就近定义在能力边界处 | 14 |
| Service/Manager 显式分层 | Registry/Store/Executor/Builder/Source 按职责命名 | 57 |
| 自定义 Exception 独立包 | 随所属模块定义，统一继承 AgentError | 27 |
| Util 静态类 | 模块级函数（另有约 400 个顶层函数） | 67 个其它类 |

**关键**：Java 的清晰来自目录 + 命名后缀；Python 的就近定义让类跟着逻辑走，所以按目录数不出来。这份清单补上「按类型看」的视角。

> 统计口径：按直接基类分类，`Protocol` 优先于 Model，`StrictModel/BaseModel/NamedTuple` 算实体类；服务类按类名关键字识别，可能有少量边界归类差异，不影响判断。

## 实体类 / VO / DTO（pydantic Model）（161 个）

| 类名 | 所在文件 | 职责（源码 docstring） |
|---|---|---|
| `ConnectorSpec` | `agent/extensions/connector.py` |  |
| `HttpToolSpec` | `agent/extensions/connector.py` |  |
| `McpCallResult` | `agent/extensions/mcp.py` |  |
| `McpImagePayload` | `agent/extensions/mcp.py` | `content` 数组里的一个 `image` 块。 |
| `McpServerSpec` | `agent/extensions/mcp.py` | 一个 MCP server 的声明式配置（`UA_MCP_SERVERS_FILE` 的每一项）。 |
| `McpToolArgs` | `agent/extensions/mcp.py` | MCP 工具的参数由 server 自己校验，这里只做透传。 |
| `McpToolInfo` | `agent/extensions/mcp.py` |  |
| `InstallSkillArgs` | `agent/extensions/skill_install.py` |  |
| `MemoryRecord` | `agent/memory/store.py` |  |
| `TurnResult` | `agent/runtime/agent.py` | 一个 turn 的结果快照。可序列化，直接给 API / CLI 用。 |
| `AssistantEmitted` | `agent/runtime/events.py` |  |
| `ChunkEmitted` | `agent/runtime/events.py` |  |
| `Compacted` | `agent/runtime/events.py` | 一次压缩完成。只广播，事实在 `compaction` 事件里。 |
| `DriftNoticed` | `agent/runtime/events.py` | 检测到"在原地打转"，并已经把提醒塞进了下一步的 prompt。 |
| `NoticeRaised` | `agent/runtime/events.py` | 一条命令的执行结果，或任何"不属于对话、但用户该看到"的一句话。 |
| `StepStarted` | `agent/runtime/events.py` |  |
| `ToolFinished` | `agent/runtime/events.py` |  |
| `ToolStarted` | `agent/runtime/events.py` |  |
| `TurnFinished` | `agent/runtime/events.py` |  |
| `TurnStarted` | `agent/runtime/events.py` |  |
| `JobInfo` | `agent/runtime/jobs.py` |  |
| `EditFileArgs` | `agent/tools/builtin/files.py` |  |
| `GlobArgs` | `agent/tools/builtin/files.py` |  |
| `GrepArgs` | `agent/tools/builtin/files.py` |  |
| `ListDirArgs` | `agent/tools/builtin/files.py` |  |
| `ReadFileArgs` | `agent/tools/builtin/files.py` |  |
| `WriteFileArgs` | `agent/tools/builtin/files.py` |  |
| `UpdateGoalArgs` | `agent/tools/builtin/goal.py` |  |
| `_NoArgs` | `agent/tools/builtin/goal.py` | `get_goal` 不需要参数；但 `args_model` 不能为空，否则 schema 里没有 type。 |
| `ShellArgs` | `agent/tools/builtin/shell.py` |  |
| `ShellKillArgs` | `agent/tools/builtin/shell.py` |  |
| `ShellOutputArgs` | `agent/tools/builtin/shell.py` |  |
| `TaskArgs` | `agent/tools/builtin/task.py` |  |
| `TodoWriteArgs` | `agent/tools/builtin/todo.py` |  |
| `ToolRun` | `agent/tools/executor.py` |  |
| `ActionResult` | `agent/tools/types.py` | 动作结果的结构化形态。 |
| `ToolImage` | `agent/tools/types.py` | 工具要**给模型看**的一张图。 |
| `ToolOutcome` | `agent/tools/types.py` | 工具执行结果。 |
| `ApprovalDecision` | `app/product/api.py` |  |
| `HomeAction` | `app/product/api.py` | 页面控制请求。动作名与世界层方法一一对应，不在 HTTP 层发明新动作。 |
| `InboxText` | `app/product/api.py` | `/steer` 与 `/inject` 的请求体。 |
| `NewSession` | `app/product/api.py` |  |
| `RenameSession` | `app/product/api.py` |  |
| `SendMessage` | `app/product/api.py` |  |
| `SettingsPatch` | `app/product/api.py` | 前端设置页可改的字段。`api_key` 留空表示不改——掩码回显不能当新值写回去。 |
| `WorkspaceSwitchRequest` | `app/product/api.py` |  |
| `WorldToggle` | `app/product/api.py` | 切换一组能力的开关（手机 / 家居 / 某个 MCP server）。 |
| `Settings` | `app/product/config.py` |  |
| `BarArgs` | `app/visual/charts.py` |  |
| `BarItem` | `app/visual/charts.py` |  |
| `FlowArgs` | `app/visual/charts.py` |  |
| `LineArgs` | `app/visual/charts.py` |  |
| `SeriesArgs` | `app/visual/charts.py` |  |
| `EmptyArgs` | `app/worlds/home/caps.py` | 观察不需要参数。用空的 pydantic 模型而不是 `BaseModel` 本身： |
| `SceneArgs` | `app/worlds/home/caps.py` |  |
| `TargetArgs` | `app/worlds/home/caps.py` |  |
| `Entity` | `app/worlds/home/model.py` | World 里的一个具体对象。 |
| `EntityState` | `app/worlds/home/model.py` | 实体的当前状态。 |
| `HomeSnapshot` | `app/worlds/home/model.py` | 一次完整观察。 |
| `BatchArgs` | `app/worlds/mobile/caps.py` | v1 批量：最多 5 步，只允许 tap/type/key/wait。 |
| `KeyArgs` | `app/worlds/mobile/caps.py` | 系统按键。是枚举而不是 keycode：模型没有「输入任意键值」的通道。 |
| `LaunchArgs` | `app/worlds/mobile/caps.py` | 启动一个 App。 |
| `ListAppsArgs` | `app/worlds/mobile/caps.py` | 列出设备上已安装的包名。 |
| `LocateArgs` | `app/worlds/mobile/caps.py` | 按文字描述找一个控件的坐标（**只定位，不点击**）。 |
| `MobileOpenArgs` | `app/worlds/mobile/caps.py` | deep link 直达。模型只说「门牌号」，跳转和校验由代码做。 |
| `NoArgs` | `app/worlds/mobile/caps.py` | 只读工具不需要参数。空模型而不是 `BaseModel` 本身：后者生成的 schema 不能用。 |
| `ObserveArgs` | `app/worlds/mobile/caps.py` | 观察这一屏。 |
| `ScreenshotArgs` | `app/worlds/mobile/caps.py` | 截图。`attach=True` 时图会跟着这次结果一起给模型看。 |
| `ScrollToArgs` | `app/worlds/mobile/caps.py` | 滚动直到找到目标。模型只说「找什么」，滑几屏、滑多远由代码现场执行。 |
| `SetTextArgs` | `app/worlds/mobile/caps.py` | 把输入框的内容**替换**成指定文字（一步到位，不是追加）。 |
| `SwipeArgs` | `app/worlds/mobile/caps.py` | 滑动手势。 |
| `SwipePageArgs` | `app/worlds/mobile/caps.py` | 按「页」滑动，坐标由代码算。 |
| `TapArgs` | `app/worlds/mobile/caps.py` | 点击目标：四路定位，**语义优先、坐标兜底**。 |
| `TextArgs` | `app/worlds/mobile/caps.py` | 往当前焦点控件输入文本。 |
| `WaitArgs` | `app/worlds/mobile/caps.py` | 等待界面就绪。**这是省预算的工具，不是兜底工具。** |
| `WheelArgs` | `app/worlds/mobile/caps.py` | 把一个滚轮拨到目标值。模型只说「哪个滚轮、拨成什么」，怎么滑由代码现场标定。 |
| `_BatchStepBase` | `app/worlds/mobile/caps.py` | 批次里的一步。`intent` 会原样出现在审批卡和结果里，便于一次看清整批。 |
| `ActionSnapshot` | `app/worlds/mobile/model.py` | 写操作的输出：动作后的真实快照 + 验证结论。 |
| `ConnectedDevice` | `app/worlds/mobile/model.py` | `adb devices` 里的一台设备。 |
| `ContentMovement` | `app/worlds/mobile/model.py` | 内容位移的**测量结果**，只陈述事实，不判断成败。 |
| `DeviceInfo` | `app/worlds/mobile/model.py` | 一台手机的身份证 + 当前连接状况。 |
| `ForegroundApp` | `app/worlds/mobile/model.py` | 前台是谁。Android 的"前台"永远是一个 Activity，不是一个 App 名。 |
| `LocateResult` | `app/worlds/mobile/model.py` | 一次定位的结论：坐标 + 凭什么信它。 |
| `MobileSnapshot` | `app/worlds/mobile/model.py` | 一次完整的现场观察：设备 + 屏幕 + 前台 + 屏幕上的节点。 |
| `ScreenshotRef` | `app/worlds/mobile/model.py` | 截图的**引用**，不是截图本身。 |
| `SwipeDelivery` | `app/worlds/mobile/model.py` | `store.swipe()` 的返回：只说"送达到没到、内容停没停"，不说成败。 |
| `UiDump` | `app/worlds/mobile/model.py` | 一次 UI dump 的解析结果。 |
| `UiNode` | `app/worlds/mobile/model.py` | UI 树里的一个节点——只保留"模型看了有用"的部分。 |
| `VisualObservation` | `app/worlds/mobile/model.py` | 视觉兜底补出来的界面描述。 |
| `Shift` | `app/worlds/mobile/verify.py` | 两次快照之间"同一批节点"的位移统计。`matched` 是可信度的唯一来源。 |
| `ValueChange` | `app/worlds/mobile/verify.py` | 同一个控件、同一个位置，文字（或无障碍描述）变了。 |
| `Verdict` | `app/worlds/mobile/verify.py` | 一次验证的结论。`evidence` 是给人和日志看的依据，`detail` 是给模型看的解释。 |
| `NowPlaying` | `app/worlds/music/model.py` | 此刻在放什么。 |
| `PlayTarget` | `app/worlds/music/model.py` | 一次"去播放"的结果。 |
| `Track` | `app/worlds/music/model.py` | 一首可被定位的歌。 |
| `PlayArgs` | `app/worlds/music/tools.py` |  |
| `SearchArgs` | `app/worlds/music/tools.py` |  |
| `_NoArgs` | `app/worlds/music/tools.py` | `now_playing` 不需要参数：它问的是"这台机器"，不是"哪个平台"。 |
| `NewsDigest` | `app/worlds/news/model.py` | 一次聚合的结果。 |
| `NewsItem` | `app/worlds/news/model.py` | 一条要闻（可能已合并多家来源）。 |
| `WeeklyArgs` | `app/worlds/news/tools.py` |  |
| `WebHit` | `app/worlds/web/model.py` | 一条搜索结果。W0 没有搜索 provider，先把形状定下来。 |
| `WebPage` | `app/worlds/web/model.py` | 一次成功取得响应的抓取结果。 |
| `FetchArgs` | `app/worlds/web/tools.py` |  |
| `SearchArgs` | `app/worlds/web/tools.py` |  |
| `ExecResult` | `core/execution/base.py` |  |
| `Goal` | `core/kernel/goal.py` | 当前目标的全量快照。 |
| `TodoItem` | `core/kernel/todo.py` |  |
| `FoldedStream` | `core/llm/fold.py` |  |
| `MeterSnapshot` | `core/llm/meter.py` |  |
| `OpenAiCompatConfig` | `core/llm/openai_compat.py` |  |
| `_Picture` | `core/llm/openai_compat.py` | 一张已经读成 URL 的图，和它所属的工具调用 id。 |
| `CallSpec` | `core/llm/registry.py` |  |
| `ModelSelection` | `core/llm/registry.py` |  |
| `RetryPolicy` | `core/llm/retry.py` |  |
| `AssistantMessage` | `core/llm/types.py` |  |
| `BlockEnd` | `core/llm/types.py` |  |
| `BlockStart` | `core/llm/types.py` |  |
| `DeveloperMessage` | `core/llm/types.py` |  |
| `FinishChunk` | `core/llm/types.py` |  |
| `ImageBlock` | `core/llm/types.py` |  |
| `LlmErrorInfo` | `core/llm/types.py` | 可序列化的错误快照，用于 `finish` chunk 与 `turn/end{error}`。 |
| `LlmRequest` | `core/llm/types.py` |  |
| `ReasoningBlock` | `core/llm/types.py` | 思维链。**只在流中与日志里存在，不回传给 provider**（多数 API 不接受它）。 |
| `ReasoningDelta` | `core/llm/types.py` |  |
| `StrictModel` | `core/llm/types.py` | 核心类型禁止未知字段：多出来的字段通常意味着适配器写错了，静默忽略会掩盖 bug。 |
| `SystemMessage` | `core/llm/types.py` |  |
| `TextBlock` | `core/llm/types.py` |  |
| `TextDelta` | `core/llm/types.py` |  |
| `ToolCallBlock` | `core/llm/types.py` |  |
| `ToolCallDelta` | `core/llm/types.py` | 工具调用增量。 |
| `ToolResultMessage` | `core/llm/types.py` | 工具结果。 |
| `ToolSchema` | `core/llm/types.py` | 发给 provider 的工具描述。由 `tools` 层从 `ToolDefinition` 转换而来。 |
| `Usage` | `core/llm/types.py` |  |
| `UsageChunk` | `core/llm/types.py` |  |
| `UserMessage` | `core/llm/types.py` |  |
| `WidgetBlock` | `core/llm/types.py` | **只给 UI 看**的内联图表。 |
| `SessionMetrics` | `core/observability/metrics.py` |  |
| `ApprovalOutcome` | `core/policy/permission.py` |  |
| `ApprovalRequest` | `core/policy/permission.py` |  |
| `Decision` | `core/policy/permission.py` |  |
| `Rule` | `core/policy/permission.py` | 一条策略规则。`tool` 与 `value_pattern` 都是 glob，最后匹配者胜出。 |
| `ApprovalAskedData` | `core/session/events.py` | 审批请求已发出。没有它，"用户拒绝了"与"系统根本没问"在日志里分不出来。 |
| `ApprovalDecidedData` | `core/session/events.py` |  |
| `CompactionData` | `core/session/events.py` | 一次上下文压缩：摘要消息 + 它遮蔽的区间。 |
| `ContextTrimmedData` | `core/session/events.py` | 一次预算裁剪：一句"更早的 N 组已省略" + 它遮蔽的区间。 |
| `GoalChangeData` | `core/session/events.py` | 一次目标变更。 |
| `LlmRetryData` | `core/session/events.py` |  |
| `SessionCreatedData` | `core/session/events.py` |  |
| `SessionEvent` | `core/session/events.py` |  |
| `StepEndData` | `core/session/events.py` |  |
| `StepStartData` | `core/session/events.py` |  |
| `SurfaceAppend` | `core/session/events.py` |  |
| `SurfaceReplace` | `core/session/events.py` | 压缩不是删日志，是加一条遮蔽记录。被遮蔽的节点靠 `source_event_seqs` 追溯。 |
| `TodoUpdateData` | `core/session/events.py` | 一次计划的全量快照，不是增量。 |
| `ToolCallData` | `core/session/events.py` |  |
| `ToolResultData` | `core/session/events.py` |  |
| `ToolStartData` | `core/session/events.py` | dispatch 已开始。有了它，"没启动"与"启动了但没结果"才能在恢复时区分。 |
| `TurnEndData` | `core/session/events.py` |  |
| `TurnStartData` | `core/session/events.py` |  |
| `SessionMeta` | `core/session/store.py` |  |

## 接口 Protocol（14 个）

| 类名 | 所在文件 | 职责（源码 docstring） |
|---|---|---|
| `HomeStore` | `app/worlds/home/caps.py` | capability 层对世界的最低要求：六个语义动作 + 一次观察。 |
| `MobileStore` | `app/worlds/mobile/caps.py` | capability 层对手机世界的最低要求：三个观察 + 五个动作。 |
| `VisionEnumerator` | `app/worlds/mobile/vision.py` | 可选能力：看一屏，列出上面有什么。 |
| `VisionLocator` | `app/worlds/mobile/vision.py` | capability 层对视觉定位器的最低要求。 |
| `MusicProvider` | `app/worlds/music/seam.py` | 一个音乐 provider 声明自己支持哪些动作。 |
| `NewsProvider` | `app/worlds/news/seam.py` |  |
| `WebProvider` | `app/worlds/web/seam.py` | 一个 web provider 声明自己支持哪些动作。 |
| `FileSystem` | `core/execution/base.py` |  |
| `ShellRunner` | `core/execution/base.py` |  |
| `Clock` | `core/kernel/clock.py` |  |
| `GoalService` | `core/kernel/goal.py` | 工具看到的目标服务。 |
| `LlmAdapter` | `core/llm/adapter.py` |  |
| `Approver` | `core/policy/permission.py` | 人工确认通道。CLI 用终端提示实现，Web 用前端弹窗实现，测试用脚本实现。 |
| `SessionStore` | `core/session/store.py` | 存储端口。`append` 只入内存缓冲，落盘由 `flush` 决定——批量写 + 检查点 fsync。 |

## 服务类（Registry / Store / Executor / Builder…）（57 个）

| 类名 | 所在文件 | 职责（源码 docstring） |
|---|---|---|
| `HttpConnector` | `agent/extensions/connector.py` |  |
| `McpStdioClient` | `agent/extensions/mcp.py` |  |
| `SkillRegistry` | `agent/extensions/skill.py` |  |
| `SkillSource` | `agent/extensions/skill.py` | 把已激活的技能注入 system prompt。 |
| `MemorySource` | `agent/memory/store.py` |  |
| `MemoryStore` | `agent/memory/store.py` |  |
| `Agent` | `agent/runtime/agent.py` |  |
| `AgentConfig` | `agent/runtime/agent.py` |  |
| `AgentStatus` | `agent/runtime/agent.py` | Agent 现在在忙吗。 |
| `AgentsMdSource` | `agent/runtime/agents_md.py` |  |
| `Compactor` | `agent/runtime/compact.py` |  |
| `ContextBuilder` | `agent/runtime/context.py` |  |
| `DriftDetector` | `agent/runtime/drift.py` | 按步喂进工具结果，在阈值点上吐出一次提示。 |
| `InboxItem` | `agent/runtime/inbox.py` |  |
| `InboxKind` | `agent/runtime/inbox.py` |  |
| `SteeringInbox` | `agent/runtime/inbox.py` |  |
| `JobManager` | `agent/runtime/jobs.py` |  |
| `JobState` | `agent/runtime/jobs.py` |  |
| `ContextSource` | `agent/runtime/prompt.py` | Prompt 的扩展点。 |
| `PromptBuilder` | `agent/runtime/prompt.py` |  |
| `SourceBlock` | `agent/runtime/prompt.py` | 一段外部注入内容（技能说明 / 记忆 / 连接器提示）。 |
| `SubagentRequest` | `agent/tools/builtin/task.py` |  |
| `SubagentResult` | `agent/tools/builtin/task.py` |  |
| `ToolExecutor` | `agent/tools/executor.py` |  |
| `ToolRegistry` | `agent/tools/registry.py` |  |
| `SpillStore` | `agent/tools/spill.py` |  |
| `ApprovalBroker` | `app/product/api.py` | 把"工具在等审批"变成可查询、可答复的状态。 |
| `StaticSource` | `app/product/profiles.py` | 一段固定文本的 prompt 片段。 |
| `Runtime` | `app/product/runtime.py` |  |
| `HaHomeStore` | `app/worlds/home/ha.py` | `HomeStore` 的 Home Assistant 实现。 |
| `MockHomeStore` | `app/worlds/home/mock.py` |  |
| `MqttHomeStore` | `app/worlds/home/mqtt.py` |  |
| `AdbMobileStore` | `app/worlds/mobile/adb.py` | 一台通过 adb 连接的 Android 设备。 |
| `AttachmentStore` | `app/worlds/mobile/attachments.py` | 把截图存进工作区内的一个目录，并返回相对路径引用。 |
| `FakeMobileStore` | `app/worlds/mobile/fake.py` | 实现 `MobileStore`，数据全在内存。 |
| `OpenAiVisionLocator` | `app/worlds/mobile/vision.py` | 用 `llm/openai_compat.py` 发"图 + 指令"，自己写提示词与解析。 |
| `FakeMusicProvider` | `app/worlds/music/providers/fake.py` |  |
| `KuGouProvider` | `app/worlds/music/providers/kugou.py` | name 是 `kugou`：多个音乐 provider 并存时按能力选，不是按注册顺序选。 |
| `MusicSeam` | `app/worlds/music/seam.py` | provider 注册表 + 统一调用入口。 |
| `FakeNewsProvider` | `app/worlds/news/providers/fake.py` |  |
| `RssNewsProvider` | `app/worlds/news/providers/rss.py` |  |
| `NewsSeam` | `app/worlds/news/seam.py` |  |
| `HttpFetchProvider` | `app/worlds/web/providers/http.py` | 按能力声明只支持 `fetch`，不装搜索。 |
| `WebSeam` | `app/worlds/web/seam.py` | provider 注册表 + 统一调用入口。 |
| `ExecRegistry` | `core/execution/handles.py` | 本进程里所有"还在跑"的命令。给模型一个可以回头读的把手。 |
| `Workspace` | `core/execution/local.py` | 一个根目录 + 越界检查。所有文件类工具都必须经过它，不允许自己拼 path。 |
| `ServiceContainer` | `core/kernel/container.py` | 注册表 + 生命周期。 |
| `TypedEventBus` | `core/kernel/events.py` |  |
| `_Builder` | `core/llm/fold.py` |  |
| `TokenMeter` | `core/llm/meter.py` |  |
| `OpenAiCompatAdapter` | `core/llm/openai_compat.py` |  |
| `LlmRegistry` | `core/llm/registry.py` |  |
| `Policy` | `core/policy/permission.py` |  |
| `SessionGoalService` | `core/session/goal.py` | 一个会话一个实例，和 `SessionLog` 同寿。 |
| `ProjectionRegistry` | `core/session/projection.py` |  |
| `BlobStore` | `core/session/store.py` | 内容寻址存储。同一份内容只落一次盘，事件里只存 sha256 引用。 |
| `JsonlStore` | `core/session/store.py` |  |

## 异常类（自定义 Exception）（27 个）

| 类名 | 所在文件 | 职责（源码 docstring） |
|---|---|---|
| `ConnectorError` | `agent/extensions/connector.py` |  |
| `McpError` | `agent/extensions/mcp.py` |  |
| `McpTimeout` | `agent/extensions/mcp.py` |  |
| `SkillError` | `agent/extensions/skill.py` |  |
| `_StepBlocked` | `agent/runtime/agent.py` | `agent/pre-step` 拒绝本步进入。 |
| `CompactionError` | `agent/runtime/compact.py` |  |
| `_StageFailure` | `agent/tools/executor.py` | 拦截链拒绝了这次调用。携带的是"最终该返回什么"，不是异常本身。 |
| `ToolNameError` | `agent/tools/registry.py` |  |
| `ToolError` | `agent/tools/types.py` | 工具内部抛出的可归因错误。`code` 必须是 `ErrorCode` 里的闭集成员。 |
| `WidgetError` | `app/visual/contract.py` | markup 不满足契约。调用方应把它变成工具的明确失败，而不是把内容发出去。 |
| `HaRejected` | `app/worlds/home/ha.py` |  |
| `HaUnavailable` | `app/worlds/home/ha.py` | 连不上 HA（网络、超时、连接被拒）。与"HA 返回 4xx"是两件事。 |
| `HomeError` | `app/worlds/home/model.py` | 世界层的可归因失败。 |
| `MobileError` | `app/worlds/mobile/model.py` | Mobile World 的可归因失败。 |
| `MusicError` | `app/worlds/music/seam.py` | 播放器层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。 |
| `NewsError` | `app/worlds/news/seam.py` | 聚合层可归因的失败。`status` 决定工具回执里的 `ActionStatus`。 |
| `WebError` | `app/worlds/web/seam.py` | 抓取层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。 |
| `ExecError` | `core/execution/local.py` |  |
| `Cancelled` | `core/kernel/cancel.py` | 取消信号。 |
| `ServiceCycleError` | `core/kernel/container.py` |  |
| `ServiceResolutionError` | `core/kernel/container.py` |  |
| `AgentError` | `core/kernel/errors.py` | 所有可归因错误的基类。 |
| `ConfigError` | `core/kernel/errors.py` |  |
| `LlmError` | `core/kernel/errors.py` | LLM 层错误。 |
| `SessionError` | `core/kernel/errors.py` |  |
| `GoalError` | `core/kernel/goal.py` |  |
| `GoalStaleError` | `core/kernel/goal.py` | 修订号不匹配：调用方手里的视图已经过期。 |

## 枚举 / 值对象 / 内部数据（67 个）

| 类名 | 所在文件 | 职责（源码 docstring） |
|---|---|---|
| `Skill` | `agent/extensions/skill.py` |  |
| `SkillLoadError` | `agent/extensions/skill.py` | 一份没能加载的 SKILL.md，带着路径与原因。 |
| `_Frontmatter` | `agent/extensions/skill.py` |  |
| `CompactionPlan` | `agent/runtime/compact.py` | 一次压缩要做的事。`start_seq`/`end_seq` 是日志里的遮蔽区间（闭区间）。 |
| `CompactionResult` | `agent/runtime/compact.py` |  |
| `BuiltContext` | `agent/runtime/context.py` | 一次装配的结果，以及"为了放得下丢了什么"。 |
| `Drift` | `agent/runtime/drift.py` | 一次检测结果。`code` 是给日志/测试用的稳定标识，`text` 是给模型看的话。 |
| `StepGate` | `agent/runtime/events.py` | `agent/pre-step` 的载荷：一次 step **还没有进入**时的问询。 |
| `PromptContext` | `agent/runtime/prompt.py` |  |
| `SpillRef` | `agent/tools/spill.py` | 落盘结果。`path` 是相对工作区根的路径，模型可以直接 `read_file`。 |
| `ToolCallStage` | `agent/tools/stages.py` | `tools/pre-execute` 的载荷：一次即将执行的调用。 |
| `ToolResultStage` | `agent/tools/stages.py` | `tools/post-execute` 的载荷：一次已经**执行完**的结果。 |
| `ActionStatus` | `agent/tools/types.py` | 一次动作的结局。五个值不是"错误分类"，而是**五种不同的下一步**。 |
| `ToolContext` | `agent/tools/types.py` | 工具执行时能看到的运行时上下文。 |
| `ToolDefinition` | `agent/tools/types.py` |  |
| `AppState` | `app/product/api.py` |  |
| `ConsoleApprover` | `app/product/cli.py` | 终端确认。默认拒绝：回车即拒绝，必须显式输入 y。 |
| `ConsoleRenderer` | `app/product/cli.py` | 把运行时事件渲染成终端输出。只依赖事件，不碰 Agent 内部状态。 |
| `Profile` | `app/product/profiles.py` | 一个 Agent 实例的装配描述。 |
| `WorldGroup` | `app/product/runtime.py` | 一组可以整体开关的工具（手机 / 家居 / 以后的世界）。 |
| `_RelayApprover` | `app/product/runtime.py` | 把子代理的审批请求转发到父会话。 |
| `_Inspector` | `app/visual/contract.py` |  |
| `BrightnessArgs` | `app/worlds/home/caps.py` |  |
| `EntityType` | `app/worlds/home/model.py` | 实体的类别。它决定"能对它做什么"，而不是"它是谁"。 |
| `_Slot` | `app/worlds/home/mqtt.py` |  |
| `FailureKind` | `app/worlds/mobile/attribution.py` | P6 的六类失败 + 一个如实兜底。 |
| `BatchKeyStep` | `app/worlds/mobile/caps.py` |  |
| `BatchTapStep` | `app/worlds/mobile/caps.py` |  |
| `BatchTypeStep` | `app/worlds/mobile/caps.py` |  |
| `BatchWaitStep` | `app/worlds/mobile/caps.py` |  |
| `_FakeWheel` | `app/worlds/mobile/fake.py` | 一张"纸糊的滚轮"：值在一张表里循环，拖动按**确定的格数**移动。 |
| `ConnectionKind` | `app/worlds/mobile/model.py` | 设备是怎么连上来的。 |
| `DeviceState` | `app/worlds/mobile/model.py` | `adb devices` 报告的状态。只有 `DEVICE` 才代表"能执行命令"。 |
| `SwipeSnapshot` | `app/worlds/mobile/model.py` | 滑动的输出：在 `ActionSnapshot` 之上补两轴（M1 第二阶段）。 |
| `SensitiveHit` | `app/worlds/mobile/sensitive.py` | 一次命中。`evidence` 是给日志和前端看的机器串，其余两个是给人看的。 |
| `SwipeVerdict` | `app/worlds/mobile/verify.py` | 滑动判定 = 结论 + **测量结果**。 |
| `Extracted` | `app/worlds/web/extract.py` |  |
| `_TextCollector` | `app/worlds/web/extract.py` |  |
| `ExecHandle` | `core/execution/handles.py` | 一条正在跑（或已结束）的命令。只由 `LocalExecution.start()` 创建。 |
| `OutputSlice` | `core/execution/handles.py` | 一次读取的结果，带"下一次从哪读"。 |
| `_Stream` | `core/execution/handles.py` | 一条输出流的保留缓冲。 |
| `LocalExecution` | `core/execution/local.py` |  |
| `StreamDecoder` | `core/execution/output.py` | 把字节流增量解成文本。 |
| `CancelCause` | `core/kernel/cancel.py` |  |
| `CancelToken` | `core/kernel/cancel.py` | 一次性、幂等的取消令牌，支持父子级联。 |
| `FrozenClock` | `core/kernel/clock.py` | 测试用：时间只在 `advance()` 时前进。 |
| `SystemClock` | `core/kernel/clock.py` |  |
| `_Entry` | `core/kernel/container.py` |  |
| `ErrorCode` | `core/kernel/errors.py` | 错误码闭集。命名规则：`领域_具体原因`，全大写。 |
| `DispatchFailure` | `core/kernel/events.py` | `emit` 期间被隔离的监听者异常，供测试与可观测性断言。 |
| `GoalAction` | `core/kernel/goal.py` |  |
| `GoalPhase` | `core/kernel/goal.py` | 相位。四个值对应四种**不同的下一步**，不是"错误分类"。 |
| `TodoStatus` | `core/kernel/todo.py` |  |
| `RetryRecord` | `core/llm/retry.py` |  |
| `FinishReason` | `core/llm/types.py` |  |
| `HumanFormatter` | `core/observability/logging.py` |  |
| `JsonFormatter` | `core/observability/logging.py` |  |
| `DangerLevel` | `core/policy/permission.py` | 按"能否改变外部世界"分级，不按工具类别分。 |
| `DecisionKind` | `core/policy/permission.py` |  |
| `PermissionMode` | `core/policy/permission.py` |  |
| `Command` | `core/session/commands.py` | 一条**已识别**的命令。`args` 保留原样（含空格），由处理函数自己决定怎么解释。 |
| `CommandResult` | `core/session/commands.py` | 执行结果。 |
| `SessionEventType` | `core/session/events.py` |  |
| `TurnEndReason` | `core/session/events.py` | 7 元闭集。禁止临时值：恢复逻辑要靠它穷举。 |
| `SessionLog` | `core/session/log.py` |  |
| `RepairAction` | `core/session/repair.py` |  |
| `SurfaceFold` | `core/session/surface.py` |  |
