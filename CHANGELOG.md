# Changelog

格式参考 [Keep a Changelog](https://keepachangelog.com/)，版本遵循 SemVer。

## [Unreleased]

### Added
- **Mobile M1 写操作**（`worlds/mobile/`）：`mobile_tap(x,y)` / `mobile_press_key(back|home)`，
  坐标经"int → 0..20000 → 与 wm size 比对"三层校验；键名是枚举查表（back=4/home=3），
  不存在传任意命令的通道。新增 `verify.py` 判定树：命中控件+界面变化→成功、命中控件无变化→
  MISMATCH(no_effect)、点空白无变化→成功(inert_target)；home 用系统解析的桌面组件判定
  reached/already_satisfied/unexpected_screen，拿不到组件时如实报 insufficient（D-044）。
- **Android Mobile World（M0，只读）**（`worlds/mobile/`）：三个只读工具
  `mobile_device_info` / `mobile_observe` / `mobile_screenshot`，经 adb 读取真机；
  `AdbMobileStore` 是唯一接触 subprocess 的地方，argv 全静态、禁 shell、serial 必填不自动选；
  `dump.py` 把 uiautomator XML 过滤成可见文本/可点控件（密码框打码、数量与长度双上限）；
  `attachments.py` 截图按内容哈希落盘、目录封闭、原子替换。截图默认不喂模型。
  `MobileStore` Protocol 与 `HomeStore` 形状不同（观察是 async 现场抓），只共享
  `ActionStatus`/`ActionResult`/`ToolOutcome`（D-043）。
- **Virtual Home 可视化管理页面**（`frontend/src/home/` + `product/api.py` 的 `/api/home/*`）：
  Dashboard / 设备列表 / 设备详情 / 环境监控 / 系统状态五个区块，深色主题复用既有 CSS 变量；
  控制走后端并复用 Home World 既有动作语义（TIMEOUT→504 / UNREACHABLE→502 / FAILED→409），
  实时状态用 SSE（revision 变化才推）并以 2s 轮询兜底；浏览器不接触 MQTT（D-042）。
- **SHT31 虚拟温湿度传感器**（`iot/wokwi/esp32_light/src/main.cpp`）：C3 固件经 I2C 读
  esp-emu 的 SHT31 部件（0x44，0x2400，CRC-8），按数据手册换算温湿度，发布独立 Entity
  `sensor.living_room_environment`，每 5 秒上报一次 retained 状态；读失败如实报 `available=false`。
  `EntityState` 只加一个可选 `humidity` 字段，Agent Core / HomeStore / Topic 契约未动（D-041）。
- **ESP32 灯设备**（`iot/`）：一个 ESP32 + LED 的 Wokwi 项目（`diagram.json` /
  `wokwi.toml` / `platformio.ini` / `src/main.cpp`，GPIO2 → 220Ω → LED，PWM 调光），
  外加一份**与固件逐字同契约**的 Python 等价设备（`iot/python/esp32_light.py`）。
  两者都订阅 `home/light/living_room_main/set`，发布完整 Entity 到 `.../state`（retained，qos1）。
  Agent 侧零改动——`MqttHomeStore` 与 `caps.py` 一行没动（D-039）。
  状态：Python 等价设备已端到端验证；**固件编译与 Wokwi 模拟器实跑尚未进行**（本机无工具链/网关）。
- 契约测试 `tests/test_esp32_light.py`（6 例）：钉住"`state` 必须是完整 Entity""下发的
  `set` 只带意图""`brightness` 必须同时打开 `power`"，将来换 Wokwi 真机时原样应通过。
- **固件编译验证通过**：`pio run` 在 espressif32 9.0.0 / Arduino core 4.0.0 下产出
  `firmware.bin`（976KB，RAM 15.3%、Flash 73.8%）。`ledcAttach`（core 3+ 分支）、
  `snprintf` 拼装、`setBufferSize` 全部过编译——这是 Wokwi 封存后还能消掉的唯一固件风险。

- **Profile 装配**（`product/profiles.py`）：`build_agent(log, profile="home_only")` 按名字造
  Agent 实例，`default` 与实验前完全等价。profile 用 **glob** 裁工具（`home_*`），
  加新工具不需要改 profile；选不到任何工具时报错而不是静默变成空壳（D-038）。
- `task` 工具新增 `capabilities` 参数：子代理只拿到指定子集，且**永远不会比父代理更大**
  （spawner 从父的注册表出发做 subset）。`test_subagent_inherits_parent_restriction` 钉住后门。
- **MQTT 家居世界**（`worlds/home/mqtt.py`）：`HomeStore` 的第二种实现，
  与 Mock 共用 `caps.py` 的能力定义。topic 为 `home/{type}/{name}/{set|state}`，
  payload 是统一语义（`{"brightness": 50}`），不模拟任何厂商协议。
  动作必须等到设备回报 state 才算完成——`publish` 成功只证明 broker 收下了消息（D-037）。
- **虚拟家居设备**（`scripts/virtual_home.py`）：独立进程，4 个设备，支持
  `--stuck` 与 `.../inject` 主题在运行时注入故障（`stuck` 回报不变状态 → mismatch；
  `silent` 完全不回应 → timeout）。state 用 retained 发布，新订阅者立刻拿到当前状态。
- `UA_HOME_WORLD=mock|mqtt|off` 取代 `UA_MOCK_WORLD`（旧变量仍兼容），
  另有 `UA_MQTT_HOST` / `UA_MQTT_PORT` / `UA_HOME_TOPIC_PREFIX` / `UA_MQTT_TIMEOUT`。
- **Entity / Capability / Action / ActionResult 契约**（World Phase 1 第一步）。
  家居设备改为实体寻址（`light.living_room_main`），房间降级为 `metadata.room`——同一房间的
  两盏灯现在能分别控制。`ToolDefinition.target_type` 声明能力作用于哪类实体；
  `ToolOutcome.action` 携带五态结论（succeeded / failed / unreachable / timeout / mismatch）
  与动作后的实际状态，并随 `tool/result` 落盘（D-036）。
- 家居能力改为按域划分：`home_observe` / `home_light_{turn_on,turn_off,set_brightness}` /
  `home_lock_{lock,unlock}` / `home_scene`。**工具名不带 mock 前缀**——契约不该带实现名，
  将来换 MQTT 时模型看到的工具、参数、描述完全不变。
- 每个有副作用的动作在 capability 层统一做**期望状态校验**，于是 `mismatch`（命令成功但设备没动）
  可被发现，而不是永远报成功。
- **大输出落盘（spill）**。工具结果超过 6k 字符时写入 `.ua/spill/<session>/<call>__<tool>.txt`，
  回给模型的是"完整路径 + 前 40 行预览 + 分段读的指引"；落盘失败保留原文。
  `read_file` 这类可分页工具豁免（否则"读全文 → 又被落盘"会死循环，D-032）。
  执行层输出上限从 30k 提到 120k，让落盘能拿到完整内容。
- **工具输出契约**：`ToolDefinition` 新增 `output_model`（结果结构化校验，校验失败降级不报错）、
  `always_confirm`（高风险动作不复用授权）、`world`（归属分组）、`spillable`（是否参与落盘）。
- **审批记忆**：同一 turn 内同名工具批准过一次就不再问；`always_confirm` 与 `Rule.remember=False`
  可以单独收紧；拒绝不进记忆（D-033）。`ToolExecutor.begin_turn` 是记忆的边界。
- **Mock World**（`worlds/home/mock.py`）：内存家居设备表（6 个实体：4 盏灯 / 门锁 / 温度计），
  实现 `HomeStore` 的六个动作。capability 定义在 `caps.py`，与实现分离——
  换实现只需换 store。接入只改了装配处一行，`runtime/` 与 `session/` 零改动（D-034）。
  `UA_MOCK_WORLD=0` 可关。
- **子代理（`task` 工具）**。把会产生大量中间输出的子任务交给独立会话（`parent_session`
  指向父会话），只把结论带回主对话。子代理继承父的权限档位；它的审批请求会转发到父会话，
  否则前端看不到、只能等到超时；父取消时子代理会收尾并写下 `turn/end{aborted}`
  （`cancel_cause=parent`）。子代理不能再派子代理——靠"服务不存在"判断，不用深度计数器（D-031）。
- **上下文压缩**。历史超过预算的 60% 时，把最早的一段折叠成摘要，写入 `compaction` 事件并用
  `surface.replace` 遮蔽区间；最近 35% 原样保留。摘要替代历史**出现在被取代区间的起点**
  （按自身 seq 排会把顺序倒过来）。摘要失败 / 被 `max_tokens` 截断 / 收益不足 40% 时一律放弃，
  并冷却 3 轮再试（D-030）。`agent/compacted` 广播 + 一条分隔注记在界面上说明发生了什么。
- `SurfaceFold` 新增 `fold_surface_nodes`：折叠同时保留每个节点的 seq，压缩用它算遮蔽区间。
- `ErrorCode.COMPACT_FAILED`；`AgentConfig.{compaction,compact_at,compact_keep}` 可关闭或调阈值。
- **`todo_write` 工具 + 计划条**。模型可以把多步任务拆成计划并随进展更新状态；计划落成
  `todo/update` 事件（全量快照），`GET /sessions/{id}` 返回 `todos` 投影，前端在对话上方
  显示"完成数/总数 + 进度条 + 当前项"，刷新与重开会话都不丢（D-029）。
  工具定级 READ：只读档位下也能列计划。
- 系统提示词新增第 2 条规则：3 步以上的任务先立计划，一两步的琐事不立。
- **权限档位选择器**（输入框右下方，三档：只读 / 询问 / 全自动）。档位跟**每一轮**走：
  `POST /sessions/{id}/stream` 与 `/messages` 接受 `permission`，同一进程里两个会话
  可以一个只读分析、一个全自动重构。实际生效的档位写进 `turn/start`，事后可审计（D-028）。
- **Web UI**（`frontend/`，React 19 + Vite + TS，约 2000 行）：会话列表（新建/搜索/重命名/删除）、
  流式消息流、工具调用折叠卡、审批弹窗（含"本会话全部允许"）、停止按钮、
  文件树与预览、工具与技能面板、用量统计条、浅/深双主题。
- 后端端点：`PATCH/DELETE /sessions/{id}`、`GET /skills`、`GET /workspace/tree`、
  `GET /workspace/file`（文本内联 / 图片 base64 / 二进制占位）。
- 静态托管：`frontend/dist` 由 FastAPI 挂载，带 SPA fallback；未构建时静默跳过。
- `Settings.ui_dir`（`UA_UI_DIR` 可覆盖）。
- `tool/result` 事件新增 `value` 字段：工具的结构化载荷（字节数 / 行数 / 命中数 / exit code）落盘。
  旧日志没有该字段，读取为 `None` 并走回退路径（D-025）。
- `product/summary.py`：`tool_summary` / `failure_reason`，按工具分派摘要而不是解析结果文本。
- `product/export.py`：markdown / JSON 导出从 CLI 抽出为纯函数，只消费事件流，可离线重放。

### Changed
- **Wokwi 路线封存（D-040）**：Wokwi 的私有 IoT 网关只对付费账号开放，而公网 MQTT 隧道
  又会把 1883 暴露出去。因此不购买、不开隧道，模拟器实跑暂不做；相关文件保留并修正，
  等真机或付费账号到位后直接可用。
- `diagram.json` 修正两处会白费时间的问题：电阻属性 `resistance` → `value`（写错会被忽略，
  落回默认 1kΩ）；补 `esp:TX/RX → $serialMonitor` 连线（否则看不到串口日志）。
- `main.cpp`：`WiFi.begin(..., 6)` 指定信道（官方称省约 4 秒）；纠正缓冲区注释
  （实测 state 174 字节，默认 256 够用，512 是余量）。
- `HomeStore` 的动作改为 async（观察保持同步）：发命令要等回执，看一眼现在什么样只读缓存。
- 场景（回家/离家/睡眠）从 `HomeStore` 移到 `caps.py`：它是编排，不是设备能力，
  否则每个实现都要复制一遍"回家开哪几盏灯"。
- **目录按世界分组**：新增 `worlds/{home,computer,mobile}/`，Mock World 从
  `tools/builtin/mock_world.py` 迁到 `worlds/home/mock.py`（函数改名 `build_mock_home_tools`）。
  分层测试新增两条：`worlds` 不得 import `runtime/session/product`；各 world 之间不得互相 import。
  `computer/` 与 `mobile/` 是空占位（D-035）。
- mock 工具的 `world` 归属从 `"mock"` 改为 `"home"`：名字说明实现是模拟的，归属说明它操作哪个系统。
- 审批弹窗的"本会话全部允许"改为把档位切成 `allow`，不再是一个隐形的 ref：
  用户看得见它开着，也能改回去（D-028）。
- **SSE 帧改为 `{"type": ..., "data": ...}`**。原先只序列化 payload，而 7 种运行时事件之间没有
  共同判别字段，前端只能靠形状猜类型（D-026）。
- 会话删除改为移入 `sessions/_trash/<id>_<ts>/`，不物理删除（D-027）。
- 会话标题超过 40 字时补省略号，避免 `ua sessions` 里读起来像一句说完的话。

### Fixed
- **`surface.replace` 的代替者被排在历史末尾**。摘要事件的 seq 天然在日志尾部，按 seq 排序会让
  模型先读最近的事、再读更早的摘要。现在折叠时把代替者输出在区间起点（D-030）。
  这一条在本版之前没有写入方，所以是个潜伏的语义错误，不是回归。
- 前端打开会话时会把会话 id 写进 URL（`?session=`），刷新或分享链接不再跳回最新会话。
- `ToolRegistry.register` 改用 `dataclasses.replace` 改名：原先手写复制 8 个字段，
  每加一个字段就漏一个（漏的是默认值，不会报错，只会让新能力静默失效）。
- `.ua`（会话 / 记忆 / 落盘）加入 `grep`、`glob` 与文件面板的隐藏列表：运行数据不该污染项目搜索。
- 工具摘要补上 `todo_write` 与 `task`：这两个工具没有 path/command 参数，之前走默认分支
  会显示成 `todo_write todo_write` / `task task`。
- 导出 markdown 时工具结果退化为"content 首行"，`list_dir` 因此渲染成 `工具成功：.env`
  （`.env` 只是目录列表的第一项，读起来像"写入了 .env"）。现在输出
  `✓ list_dir 列出 工作区根目录（31 项） · 3 ms`；失败则输出原因，不再把拒绝说成"写入 0 字节"。
- CLI 工具成功行只有工具名与耗时，现在补上与导出一致的摘要，并把时长格式统一为 `· N ms`。
- 前端刷新页面后，后端卡在审批中的 turn 不再被晾到超时：审批轮询改为"有选中会话就轮询"，
  与 streaming 状态解耦。
- 工作区文件预览的行数改用 `splitlines()`，修掉"以换行结尾的文件多算一行"。

## [0.1.0.dev1] - 2026-12-03

Phase 4–16：从"能连模型"到"能对话、能干活、能被拦住"。

### Added
- `runtime/`：`SteeringInbox`（next-turn / next-step 双队列）、`PromptBuilder`（分节确定性）、
  `ContextBuilder`（按消息组裁剪）、`Agent`（turn/step 状态机、7 元结束原因、取消落半截消息、
  步数预算）、`JobManager`（协作式取消）。
- `tools/`：`ToolDefinition`（args_model + danger + concurrency_safe）、`ToolRegistry`（名字 sanitize）、
  `ToolExecutor`（参数校验 / 权限 / 超时 / 取消 / 异常归因 / 并行闸门）。
- `tools/builtin/`：`read_file` `write_file` `edit_file` `list_dir` `glob` `grep` `shell`。
- `policy/`：4 档 mode、glob 规则（末条优先）、`Approver` 协议、fail-closed 默认。
- `execution/`：`Workspace` 路径监狱、`LocalExecution`（进程组终止 / 输出截断 / 可取消）。
- `extensions/`：`Skill`（SKILL.md 解析 + 激活）、`McpStdioClient`（JSON-RPC / id 配对 / stderr drain）、
  `HttpConnector`（声明式工具）。
- `memory/`：JSONL 长期笔记 + 关键词打分 + 注入上限 + 两个工具。
- `observability/`：JSON 日志、`SessionMetrics`（可从历史事件重算）。
- `product/`：`Settings`（.env + 环境变量）、`Runtime`（唯一装配点）、
  `cli`（chat/run/sessions/show/export/tools/skills）、`api`（会话 CRUD / SSE / 带外审批 / cancel）。
- 事件：新增 `approval/asked`、`approval/decided`（16 类）。

### Changed
- `LlmRegistry.create(..., llm=...)`：装配层支持注入 provider（测试与多网关）。
- `ToolDefinition.parameters`：外部来源可自带 JSON Schema，与 args_model 二选一。
- `Workspace.display()` 统一输出 `/` 分隔，避免 Windows 反斜杠进上下文。

### Fixed
- `JobManager` 协作式取消：body 正常返回但 token 已取消时记为 CANCELLED（原先误记成功）。
- `read_file` 的 `offset` 在超大文件上会与截断叠加，现在明确提示"内容已截断"。

### Verified
- 真实网关：`ua run "创建 .ua/e2e_probe.txt 并用 cat 确认" -y` → 3 step / 2 次工具 / 文件真实落盘；
  `ua run "..." -s <id>` 续聊正确复用上下文。
- 145 例测试（144 默认运行 + 1 例真实网关）、ruff 0、mypy --strict 0。

## [0.1.0.dev0] - 2026-12-03

## [0.1.0.dev0] - 2026-12-03

Phase 1–3 落地：内核可用、能连真实模型、会话可持久化与修复。

### Added
- `kernel/`：`AgentError` 族（闭集错误码 / `to_json()`）、`NewType` 标识、
  `Clock` 注入、`CancelToken`（幂等 / 父子级联 / 可取消 sleep）、
  `TypedEventBus`（`emit` 隔离 / `serial` 传播 / `waterfall` 可改写）、
  `ServiceContainer`（惰性单例 / 子作用域 / 逆序释放 / 环检测）。
- `llm/`：7 种 stream chunk、5 种 finish、`fold_chunks()` 折叠器、
  OpenAI-compatible SSE 适配器（usage 双口径 / tool_call 增量拼装 / 错误分类 / 黏性头）、
  `LlmRegistry`（部署名与协议名分离 / 调用代冻结）、`stream_with_retry`（仅零 chunk 时重试）、
  `TokenMeter`。
- `session/`：事件信封 + 14 类事件闭集、`JsonlStore`（torn tail 物理截断 / 中间损坏拒绝 /
  未知类型 fail-closed / seq 连续性校验）、`SessionLog`（创建 / 加载 / 追加 / 检查点 flush）、
  `fold_surface`（replace 遮蔽 + 来源追溯）、`repair`（补 `turn/end`、synthetic `tool/result`、
  关闭未完成 step）、8 个默认投影。
- `tests/`：85 例（kernel / llm / session / recovery / layering），`FakeLlm` 脚本化替身，
  `pytest -m live` 真实网关冒烟。
- `tests/test_layering.py`：AST 扫描 import 方向，且扫描器自身有测试。

### Changed
- 最低 Python 版本 3.11 → **3.12**（PEP 695 命名递归类型，见 D-005）。
- `DECISIONS.md`：P-001~P-004 转为已确认（按推荐方案）。

### Removed
- `_archive/v1-20261203/`：旧实现（8,880 行）按指令删除；仍可从 `dcce11c` / `bd0640b` 取回。

### Added（历史）
- `ARCHITECTURE.md`：系统形状定稿（DSH 机制解剖 → Python 等价设计、分层硬约束、turn/step 时序、
  存储与恢复矩阵、权限三旋钮、扩展接缝、测试策略）。
- `ROADMAP.md`：22 个 Phase + 5 个里程碑，每阶段带出口条件。
- `DECISIONS.md`：4 项待确认架构决策（P-001~P-004）+ 12 项已决实现决策（D-001~D-012）。
- `TODO.md`：19 条明知缺口与临时方案。
- `src/universal_agent/` 包骨架（仅版本声明）。
- Python 3.13 虚拟环境与 `pyproject.toml`（pydantic v2 / httpx / typer / rich；dev: pytest / ruff / mypy）。

### Changed
- 旧实现（`agent/` 8,880 行 + `tests/` + `main.py` + `real_run.py`）整体归档到 `_archive/v1-20261203/`，
  不作为新实现的起点。
- 研究资料统一迁入 `docs/research/`。

### Removed
- 无（没有删除任何用户代码，全部为移动归档）。

---

## [0.0.0] - 2026-12-01 ~ 2026-12-03

- 参考实现研究阶段（旧 v1 实现，已归档）。
