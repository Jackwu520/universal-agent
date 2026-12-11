# SPEC：app/worlds — 六类外部系统（能力描述 + 状态观察 + 动作执行）

> 源码快照 2026-12-11 · 六个 World 目录 · 依赖：kernel/llm/policy/execution/tools/worlds。
> **World 之间禁止 import**（`test_worlds_do_not_import_each_other`）；World 不依赖 runtime/session/product。

---

## 1. 模块目标
把"被操作的外部系统"封装成统一约定的能力集：模型看能力描述，World 负责观察环境、执行动作并**独立验证结果**。

## 2. 职责范围
每个 World 的六件套：`model.py`（领域模型）· `caps.py`（能力声明 + 工具定义）· `seam.py`/store Protocol（provider 接缝）· `providers/`（实现）· `tools.py`（部分 world）· `fake.py`（离线实现）。

## 3. 非职责范围
- 不 import 其他 World（共享东西上浮到 tools/policy/kernel）
- 不 import runtime/session/product（不知道 Agent 怎么跑、产品怎么装）
- 不做跨 World 编排（那是 Universal Agent 的职责）
- **不统一底层接口形状**（Home 同步 observe / Mobile 异步 observe 是刻意差异，D-043）

## 4. 当前实现（逐 World 源码核实）

### 4.1 Home（`home/`，可用）
- `model.py`：`EntityType` / `EntityState` / `Entity` / `HomeSnapshot` / `HomeError`
- `caps.py`：`HomeStore(Protocol)`（observe + turn_on/off/set_brightness/lock/unlock）、`build_home_tools(store, simulated=False)`、`_success`/`_mismatch`（执行后状态校验）
- 三种后端：`mock.py`（MockHomeStore，可注入故障）、`mqtt.py`（MqttHomeStore，paho + "必须等到回话"铁律 D-037）、`ha.py`（HaHomeStore，Home Assistant REST + 状态等待）
- 测试：`test_mock_world.py`(12)、`test_home_ha.py`(12)、`test_home_mqtt.py`(9)、`test_home_ha_live.py`(live, 默认跳过)

### 4.2 Mobile（`mobile/`，最厚，20 工具）
- `model.py`：`DeviceInfo` / `UiNode` / `ForegroundApp` / `MobileSnapshot` / `ActionResult` 家族 / `MobileError`
- `caps.py`：`MobileStore(Protocol)`（3 观察 + 输入/滚动/启动等）+ 各 Args 模型 + `build_mobile_tools(store, ...)`
- `adb.py`：`AdbMobileStore`（真机 adb，含 settle/前台/屏幕状态解析）；`fake.py`：`FakeMobileStore`（内存，可模拟离线/超时/锁屏/滚轮）
- `verify.py`：`verify_tap/back/home/key/text/swipe/launch/open_uri/set_text/cleared` 三轴判定 + `content_shift`/`value_changes`
- `sensitive.py`：敏感操作拦截（不触碰设备）；`attribution.py`：失败归因日志；`attachments.py`：截图压缩落盘；`dump.py`：uiautomator XML 解析；`vision.py`：`VisionLocator`/`OpenAiVisionLocator`（坐标来自控件树，视觉仅描述）
- 测试：`test_mobile_*` 系列 400+ 用例（caps 93 / verify 69 / adb 83 多为 mock / wiring 15）；真机 UNKNOWN

### 4.3 Web / Music / News（Seam 模式）
- `web/`：`WebSeam` + `HttpFetchProvider`（W0 只读 fetch，挡私网）+ `extract.py`（HTML 正文抽取）
- `music/`：`MusicSeam` + `KuGouProvider`（窗口标题还原跑马灯 + 打开页面）+ `FakeMusicProvider`
- `news/`：`NewsSeam` + `RssNewsProvider`（RSS/Atom 解析 + bigram 聚类 + 配额轮转）+ `FakeNewsProvider`
- 共同约定：**没有 provider 就不注册工具**（模型看不到就不会声称能做）
- 测试：`test_web_*` / `test_music.py`(31) / `test_news.py`(38)

### 4.4 Computer（空壳）
- 只有 `__init__.py`；实际操作由 `agent/tools/builtin/{files,shell}` + `core/execution/local.py` 承担
- **无 world 级契约**（agent_readiness 标 U）

## 5. 目标能力
- Home/Web/Music/News：补真机/真源验证（P3，用 JSON fixture 回放，不连真设备）
- Mobile：真实任务闭环（P2）——建 Mobile Runtime 执行器，封装 Open-AutoGLM，独立进程
- Computer：补契约（P3）
- 所有 World：加"已验证/未验证"状态表 + 能力声明字段（扩展 `/worlds` 投影）

## 6. 现有类清单（核心）
`HomeStore`·`MockHomeStore`·`MqttHomeStore`·`HaHomeStore`·`HomeSnapshot`·`Entity`·`EntityState`·`MobileStore`·`AdbMobileStore`·`FakeMobileStore`·`MobileSnapshot`·`UiNode`·`Verdict`·`SwipeVerdict`·`Shift`·`SensitiveHit`·`FailureKind`·`AttachmentStore`·`VisionLocator`·`OpenAiVisionLocator`·`WebSeam`·`WebProvider`·`HttpFetchProvider`·`MusicSeam`·`MusicProvider`·`KuGouProvider`·`NewsSeam`·`NewsProvider`·`RssNewsProvider` + 大量 Args 模型。

## 7. 候选新增类
- `ComputerWorldStore` / `ComputerCaps` — **候选（P3）**：Computer World 契约，复用 LocalExecution
- `MobileRuntime` / `OpenAutoGLMAdapter` / `TaskManager` / `ExecutionController` / `VerificationEngine` — **候选（P2）**：放 `.iot/mobile_runtime/` 或新模块，独立进程；**不是第二个 Universal Agent**
均为候选设计，未实现。

## 8. 需要调整职责的类
- 各 World 的 caps/tools — **KEEP**（工具定义不动）
- `WorldGroup`（在 app/product/runtime.py）— **MODIFY（候选）**：加能力声明字段（读/写/前置观察/能解决什么问题）
- Mobile World 内部 — **KEEP**；新增 Mobile Runtime 作为**执行器层**（ADD 候选），不改 MobileStore Protocol

## 9. 函数级规格（核心，按 World）

| World | 函数 | 签名 | 职责 / 规则 | 测试 | 标记 |
|---|---|---|---|---|---|
| Home | `build_home_tools` | `(store, *, simulated=False) -> list[ToolDefinition]` | 六语义动作 + 观察；`_success` 判"命令接受且状态达成"，`_mismatch` 判"执行了但没变" | test_mock_world | KEEP |
| Home | `HaHomeStore._act` / `_await_state` | `async (target, domain, service, data, satisfied)` | 调 HA 服务后**等状态满足**；200≠成功 | test_home_ha | KEEP |
| Home | `MqttHomeStore._publish_and_wait` | `async (target, payload, expected, action)` | publish→等回话→返回最新状态；失败抛 HomeError | test_home_mqtt | KEEP |
| Mobile | `build_mobile_tools` | `(store, *, simulated, vision, attachments, auto_vision, view_by_default) -> list[ToolDefinition]` | 造 M0 capability；敏感拦截、视觉兜底、动作后递增视觉代次 | test_mobile_wiring(15) | KEEP |
| Mobile | `verify_tap` | `(before, after, x, y) -> Verdict` | 不能只看"界面变了没"——看这一点本来有什么（hit_test） | test_mobile_verify(69) | KEEP |
| Mobile | `verify_swipe` | `(before, after, start, end, *, stable=True) -> SwipeVerdict` | 三轴判定 + 内容位移中位数 + 稳定前提 | test_mobile_verify | KEEP |
| Mobile | `assess_action` / `assess_typing` | `(snapshot, target) -> SensitiveHit|None` | 敏感特征命中→拒绝，**动作未发出** | test_mobile_sensitive(16) | KEEP |
| Mobile | `augment_with_vision` | `async (snapshot, *, locator, store, reason, ...) -> MobileSnapshot|None` | 视觉枚举并入快照；失败返回 None（树仍可用） | test_mobile_vision | KEEP |
| Mobile | `_parse_display` / `_parse_screen_state` | `(raw)` | 当前朝向尺寸/旋转角、屏幕状态；问不到返回 None 不猜 | test_mobile_adb | KEEP |
| Web | `HttpFetchProvider.fetch` | `async (url, *, timeout_s, cancel) -> WebPage` | validate 私网→decode（中文 charset 回退）→截断 | test_web_http_provider | KEEP |
| Music | `unmarquee` / `parse_track` | `(raw, *, anchor) / (merged, *, provider)` | 跑马灯标题还原 + 歌手/歌名切分 | test_music | KEEP |
| News | `cluster_items` / `rank_items` | `(items, *, threshold, window) / (items, *, limit, min_coverage, per_source)` | bigram Jaccard 聚类 + 多源同题置顶、按源轮转补满 | test_news | KEEP |

## 10. 数据结构与 Schema
- `ActionResult.status` 五态：succeeded / failed / unreachable / timeout / mismatch
- Home：`HomeSnapshot.find/ids`；`HomeError(status, message)`
- Mobile：`MobileSnapshot.unseen()`（看不到界面时返回原因）、`SwipeDelivery`（送达/稳定，不判成败）、`ActionSnapshot`（动作后快照 + 验证结论）、`Verdict(ok, evidence, detail)`
- Seam 三件套：`register/extend/has/_pick`（按能力选 provider，不按注册顺序）

## 11. 对外接口
各 World 的 `build_*_tools` 函数 + Store Protocol + `*Seam`；由 `Runtime.create` 装配进 ToolRegistry。

## 12. 依赖关系
依赖 kernel/llm/policy/execution/tools + 自身 world；**禁止 import 其他 world / runtime / session / product**。Mobile 的 vision 用 `core/llm` 适配器（不经过 Agent Loop）。

## 13. 调用链
`Runtime.create → 各 build_*_tools → ToolRegistry.extend → 模型可见工具`；工具执行：`handler → store.observe → 动作 → store.observe → verify → ToolOutcome(ActionResult)`。

## 14. 异常处理
- World 错误带 `ActionStatus`，直接决定工具回执状态
- 动作后状态不符 → mismatch（不是 failed）；服务 200 但没变 → mismatch（D-037/Home 同理）
- 屏幕看不见 → `_unseen_refusal`，设备未被触碰；settle 期间读失败不算错
- 单源/单 provider 失败不影响其他（news `_fetch_one` 单源失败不抛）

## 15. 安全要求
- Mobile 敏感操作（支付/密码/交易入口）在动作前拦截，不触碰设备
- Web `is_private_url` 挡私网字面量（SSRF 防护）
- 坐标必须落在**这台设备**屏幕内（起点终点各查一次）
- deep link / 文本输入有合法性校验（`uri_problem` / `input_text_problem`）
- 截图压缩落盘到工作区内（AttachmentStore）

## 16. 单元测试
现有充分（见 §4 各 World 测试行）。缺失：真机行为验证（live 默认跳过，不算 VERIFIED）；Computer World 契约测试。

## 17. 集成测试
`test_mock_world.py:240`（Home 三步闭环）、`test_worlds.py`（工具定义与隔离）、`test_layering.py::test_worlds_do_not_import_each_other`。

## 18. 回归测试
- World 隔离（不得互相 import）
- Home publish≠成功的判定（D-037 的 bug 复盘）
- Mobile 敏感拒绝不触碰设备
- Fake 与契约一致性（不把 Fake 通过说成真机可用）

## 19. 验收标准（分 World）
- Real World 验证按 [`TESTING/REAL_WORLD_TEST_PLAN.md`](../TESTING/REAL_WORLD_TEST_PLAN.md)，用 JSON fixture 回放（P3）
- Mobile Runtime 独立进程，从 `PhoneAgent + step()` 接入，不碰主进程全局（P2）
- 每个 World 有"已验证/未验证"状态表（A7-4）
- live 测试无设备时仍 skip，不假通过（A7-5）

## 20. 尚未确认的问题
- 真实 adb 设备 / 真 HA / 真 RSS 源行为 UNKNOWN（`pytest -m live` 默认跳过）
- Open-AutoGLM 76 项能力仅 14 直接可用（`.iot/mobile_runtime/M2_CAPABILITY_MATRIX.md`），Mobile Runtime 接入需专用环境（K1-K6）
- Computer World 契约形状待定（候选）
- Mobile Runtime 用哪个进程边界（独立进程 vs 子进程池）——候选，待批准
