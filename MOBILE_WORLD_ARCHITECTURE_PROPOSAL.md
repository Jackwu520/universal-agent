# Android Mobile World 架构审查与提案

> 日期：2026-12-04 · 基线：`11fb746` · **本轮只审查，未写实现代码、未提交 Git**
>
> 审查方式：逐文件读实际代码，不按文件名推测。每条结论都标出证据位置（`文件:行号`）。
> 标记约定：**【已有】** 现有代码已支持 · **【复用】** 可直接复用 · **【新增】** 需要新增 · **【待决策】** 需你拍板

## 0. 实际读了什么

| 文件 | 读到的关键事实 |
|---|---|
| `worlds/home/model.py` | `Entity / EntityState / EntityType / HomeSnapshot / HomeError`，宽模型 + 可选字段 |
| `worlds/home/caps.py` | `HomeStore` Protocol（44-66 行）、`build_home_tools`（184 行）、三段式 `act()`（192-233 行） |
| `worlds/home/mock.py` | Store 实现只做状态映射，不定义 capability；故障注入 `inject()` |
| `worlds/home/mqtt.py` | 动作 async 等回报、观察 sync 读缓存；`_publish_and_wait` |
| `tools/types.py` | `ToolDefinition`（121-152）、`ToolOutcome`、`ActionResult`、`ActionStatus` 五态 |
| `policy/permission.py` | `DangerLevel` 四级、`PermissionMode` 四档、`Rule`（glob + 参数匹配）、`Policy.check` |
| `product/runtime.py` | 装配只有 120-144 行那几个 if；`home_store` 是 Runtime 字段（75、87 行） |
| `execution/local.py` | `run()` 的 `asyncio.wait` + 超时 + `_terminate(proc)` 进程树终止 |
| `tools/executor.py` | 工具超时（335、347 行）、`concurrency_safe` 并发、spill 落盘 |
| `tools/spill.py` | **只处理文本**（`content: str`），无二进制通道 |
| `llm/types.py:59-61` | 已有 `ImagePart(type="image", data_base64=...)`，但**没有任何代码产生它** |
| `worlds/mobile/__init__.py` | 空实现，docstring 写明两个前置条件 |
| `ARCHITECTURE_PROPOSAL.md` §6/§7/§10 | `form: inline\|scripted\|goal`、`WorldSpec`、策略作用域三条规则 |
| `TODO.md:40` | T-35 截图未走附件存储 |

---

## A. World 架构

### A1. 按什么模式新增

**照 Home 的三件套结构，不要发明新层。**【已有】

```text
worlds/mobile/
├── model.py    # MobileSnapshot / UiNode / AppInfo / DeviceInfo / MobileError（纯数据）
├── caps.py     # MobileStore Protocol + build_mobile_tools()（只说能做什么）
├── adb.py      # AdbMobileStore：唯一知道 adb 命令长什么样的地方
└── __init__.py # 只导出 build_mobile_tools / AdbMobileStore / model
```

对照 Home 已验证过的三条分界（`worlds/home/__init__.py:3-12`）：

- `caps.py` 只说"能做什么"，不知道 ADB 存在；
- 实现（`adb.py`）只做"怎么做到"，不定义任何 capability；
- 产品层（`runtime.py`）只调 `build_mobile_tools(store)`，不关心下面挂 USB 还是 WiFi。

### A2. 哪些能直接复用

| 机制 | 结论 | 说明 |
|---|---|---|
| `ToolDefinition` | **【复用】** | 字段够用：`name/description/args_model/handler/danger/target_type/world/output_model`，`world="mobile"` 就是分组标签 |
| `ToolOutcome` / `ActionResult` / `ActionStatus` | **【复用】** | 五态语义（尤其 `UNREACHABLE` 与 `MISMATCH`）与手机完全对得上 |
| `ToolContext` | **【复用】** | 不需要给 mobile 加 service，caps 闭包持有 store 即可（与 home 一致） |
| `Policy` / `Rule` | **【复用】** | `Rule(tool, argument, value_pattern)` 的 glob 参数匹配，天然能做"包名黑名单"（见 E3） |
| `Runtime.create()` 的装配位 | **【复用】** | 加一个 `elif settings.mobile_world == "adb":` 分支，与 home 并列（`runtime.py:120-144`） |
| `output_model` + `value` | **【复用】** | `MobileSnapshot` 挂上去，前端就能按结构渲染而不是解析文本（`tools/types.py:136-139`） |

### A3. 手机怎么建模

**不要套 Home 的 Entity。** Entity 是"一台有若干开关的设备"，手机是"一块屏幕 + 一串动作"，
硬套会得到 `entity_id=com.tencent.mm/.ui.LauncherUI, state={power:...}` 这种畸形。

**三层模型：**【新增】

```python
class DeviceInfo(BaseModel):
    serial: str                 # USB=序列号；WiFi=ip:port
    model: str
    android: str
    sdk: int
    transport: Literal["usb", "wifi"]
    screen: tuple[int, int]     # 像素宽高，坐标校验要用

class AppInfo(BaseModel):
    package: str                # com.android.settings
    activity: str               # .Settings
    label: str | None           # 桌面显示名（可能取不到）

class UiNode(BaseModel):
    text: str | None
    desc: str | None            # content-desc
    rid: str | None             # resource-id
    cls: str | None             # 控件类，如 android.widget.Button
    bounds: tuple[int, int, int, int]   # 点击要用
    clickable: bool
    enabled: bool = True

class MobileSnapshot(BaseModel):
    device: DeviceInfo
    foreground: AppInfo | None
    nodes: list[UiNode]         # 扁平化，只保留可交互 + 有文字的
    screenshot: ScreenshotRef | None   # 引用，不是 base64
    revision: int               # 每次 observe +1，前端判断"变了没有"
```

三个刻意的选择：

1. **`nodes` 扁平化，不是树。** 树对模型没有额外价值（它只会点叶子），而缩进会多花 2-3 倍 token。
2. **`screenshot` 是引用不是内容。** 见 A5 与 E4。
3. **`revision` 与 Home 同构。** 前端已经会用 `revision` 判断"- 有没有新数据"（`HomeApp.tsx` 的 SSE 逻辑），复用这套语义。

### A4. 是否需要独立的 MobileStore Protocol

**需要，且它与 HomeStore 有一个不可消除的形状差异。**

```python
class MobileStore(Protocol):
    async def observe(self) -> MobileSnapshot: ...        # 注意：async
    async def tap(self, x: int, y: int) -> None: ...
    async def swipe(self, x1, y1, x2, y2, duration_ms: int) -> None: ...
    async def press(self, key: KeyName) -> None: ...
    async def input_text(self, text: str) -> None: ...
    async def launch(self, package: str) -> None: ...
    async def screenshot(self) -> ScreenshotRef: ...
```

**关键差异：Home 的 `observe()` 是同步的，Mobile 的必须是 async。**

这不是风格问题，是事实决定的（`caps.py:44-53` 那段注释已经把理由写清楚了）：

| | Home | Mobile |
|---|---|---|
| 观察是什么 | 读**本地缓存**（MQTT 推送维护） | **现场问设备**（跑 `uiautomator dump`） |
| 能否同步 | 能，几十微秒 | 不能，几十毫秒到几秒 |
| 是否有推送 | 有（订阅 state） | **没有**（手机不会主动推 UI 变化） |

所以：**同一个动作语义（observe / act）在两个 world 里是不同形状的协议，不要强行统一。**
真正该统一的是 `ActionStatus` 的失败分类和 `ToolOutcome` 的返回形态——那两样已经在 `tools/types.py` 里了。

> ⚠️ 这条会带来一个后果：`caps.py` 里 Home 的 `act()` 三段式（先 `observe().find(target)` 判断可达/已达成）
> **不能照抄**。Mobile 的等价逻辑是"操作前先取一次前台 App 与屏幕尺寸"，
> 但每加一次 observe 就多一次 ADB 往返。建议：**只在需要的动作上做前置观察**（见 C3）。

### A5. 截图放哪（这是 T-35 的落点）

现状：`spill.py` 只处理 `str`；`llm/types.py` 有 `ImagePart` 但没人产生它；会话事件里没有附件类型。

**【新增】最小附件存储**，不做完整 T-35：

```text
.ua/attachments/<sha256前16位>.png     # 内容寻址，天然去重
```

- `ScreenshotRef { path, width, height, bytes, sha256 }` —— 只存引用，不进事件流；
- 工具返回给模型的默认是**文本**（"截图已保存：800x600，路径 …"），只有显式 `mobile_screenshot` 才产生图；
- 模型想看时用已有 `read_file`？**不行**——`read_file` 现在不认图片（`files.py` 里无 mime 分支）。
  所以第一版：截图**只落盘 + 返回引用**，不喂给模型。等真要做 VLM 时再接 `ImagePart`。

**【待决策 D5】**：截图默认是否返回给模型（走多模态），还是只在显式请求时返回。
我建议"只在显式请求时返回，且第一版连显式都不喂图"——因为一喂图就要处理 token 预算与事件流体积。

---

## B. ADB Adapter

### B1. Python 怎么管 ADB

**用 `asyncio.create_subprocess_exec`，argv 数组，绝不用 `shell=True`。**【新增】

理由与现有 `LocalExecution` 一致：它也是 `_spawn(command, workdir)` 走进程而不是 shell 字符串
（`execution/local.py:136`），但没有复用它的原因是——`LocalExecution` 绑死 `Workspace` 监狱
（`workspace.resolve(cwd)`），而 ADB 不操作工作区文件。**新写一个薄执行器，不硬套。**

```python
async def _run(self, *argv: str, timeout: float = 10.0) -> str:
    proc = await asyncio.create_subprocess_exec(
        "adb", "-s", self.serial, *argv,
        stdout=PIPE, stderr=PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        await _kill_tree(proc)      # 参考 local.py 的 _terminate，独立实现
        raise MobileError(ActionStatus.TIMEOUT, f"adb {argv[0]} 超过 {timeout}s")
    if proc.returncode != 0:
        raise MobileError(ActionStatus.FAILED, _summarize(err))
    return out.decode("utf-8", "replace")
```

### B2. USB 和 WiFi 能否共用一个 Adapter

**能，而且必须。** ADB 协议层不区分传输：

| 连接 | `adb devices` 里的 serial | 差异 |
|---|---|---|
| USB | 硬件序列号，如 `R5CT30XXXXX` | 无需配对 |
| WiFi | `192.168.1.23:5555` | 首次需 `adb pair` + 一次 USB 或无线调试配对码 |

适配器里只有一个 `self.serial`，其余完全一致。**"USB 和 WiFi 用一个 MobileStore 抽象"这条约束天然满足。**

### B3. 多设备

三种做法，我建议第一种：

| 方案 | 工具形态 | 评价 |
|---|---|---|
| **A. 一个 store = 一台设备**（`UA_MOBILE_SERIAL` 必填） | `mobile_tap(x,y)` | **建议第一版**：工具签名最干净，且不会点错设备 |
| B. 工具带 `device` 参数 | `mobile_tap(device, x, y)` | 每台设备都带一串冗余参数，模型容易写错 |
| C. 每设备一套工具前缀 | `mobile_R5CT__tap` | 工具数量爆炸，且序列号对模型无意义 |

**【待决策 D3】**：第一版是单设备还是多设备？
我的建议：**单设备，但 serial 必须显式配置**（不提供"自动选第一台"）。
理由：`adb devices` 里出现第二台设备时，"自动选第一台"就是操作错设备的直接原因。

### B4. 连接状态怎么管

`adb get-state` 三态 + 异常：

| 状态 | 含义 | 映射到 |
|---|---|---|
| `device` | 正常 | 继续 |
| `offline` | 有连接但不可用 | `UNREACHABLE`「设备离线」 |
| `unauthorized` | 未授权 USB 调试 | `UNREACHABLE`「未授权，请在手机上点允许」 |
| 命令不存在 | 设备被拔掉 | `UNREACHABLE` |

**不缓存连接状态。** 每次动作前跑一次 `get-state`（约 20ms），比缓存一个"上次还连着"可靠——
手机拔线是随时发生的，缓存只会让错误延后暴露。

### B5. 超时 / 断连 / 失败 / 并发

| 情况 | 处理 | 对应 status |
|---|---|---|
| 命令超时 | 杀进程树，报超时 | `TIMEOUT`（结果未知） |
| 设备断开 | `get-state` 失败或 `error: device offline` | `UNREACHABLE` |
| 命令失败（exit≠0） | 取 stderr 前 200 字符 | `FAILED` |
| 两处同时操作同一台机 | `asyncio.Lock` per serial | 串行，不并行 |
| 工具并发 | `concurrency_safe=False`（默认） | 执行器不并行调度 |

`ToolDefinition.concurrency_safe` 默认就是 `False`（`tools/types.py:130`，注释写明 fail-closed），
所以这里**什么都不用做**——不声明即安全。

### B6. 怎么防 Agent 执行任意 shell

**根本不给 shell 口子。**

- 不提供 `mobile_shell` 工具（哪怕"临时调试"也不加，加了就一定有人用）；
- Adapter 内部只有白名单构造器：

```python
tap(x, y)        → ("shell", "input", "tap", str(x), str(y))
press("home")    → ("shell", "input", "keyevent", "KEYCODE_HOME")
launch(pkg)      → ("shell", "am", "start", "-n", f"{pkg}/.MainActivity")  # 需先查 activity
```

- **不接受任何来自模型的"命令字符串"**，只接受结构化参数；
- 包名走正则 `^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+)+$`；
- `press` 的 key 是 `Literal["home","back","recents","enter","volume_up",...]`，不是自由字符串。

这样"防任意 shell"不是靠过滤，而是**表达能力上就没有这个形状**。

---

## C. 手机操作能力

### C1. 九个能力的归属

| 能力 | 归属 | 理由 |
|---|---|---|
| `get_device_info` | **Store**（+ 薄工具） | 纯查询，但模型需要它来判断"屏幕多大、坐标范围" |
| `get_screen`（截图） | **Capability** | 要落盘、算哈希、返回引用——是"组合"行为，不是原语 |
| `get_ui_tree` | **Store**（+ 工具暴露） | 原语。但**默认不单独暴露**，见 C2 |
| `tap` | **Store 原语 + Capability 包装** | 原语只发命令；包装层做坐标校验与结果验证 |
| `swipe` | 同上 | 同上 |
| `press_key` | 同上 | 同上 |
| `input_text` | 同上 | 同上，且额外受 Policy 约束 |
| `launch_app` | 同上 | 需要"先解析 launch activity"，属于组合 |
| `get_foreground_app` | **Store**（+ 工具） | 原语，且是"操作是否生效"的主要判据 |

**判断标准写成一句话：**
> 与外部系统交互的、无副作用的是 Store；需要组合多个原语、做参数校验、做结果验证的是 Capability。

这条与 Home 完全一致：`caps.py` 里 `home_scene` 是编排（不进 Store），`turn_on` 是原语（在 Store）。

### C2. 不建议把 `get_ui_tree` 直接暴露给模型

理由：`mobile_observe` 已经包含 UI 树摘要。单独暴露 `get_ui_tree` 会诱导模型
"先 observe 再 get_ui_tree"，两次 ADB 往返拿同一份数据。

建议：**`mobile_observe` 一次性返回 `foreground + nodes + 屏幕尺寸`，不提供独立的 `get_ui_tree` 工具**
（Store 内部有这个方法，但不注册成工具）。

### C3. 操作后怎么验证（这是 MISMATCH 的来源）

Home 靠"设备回报 state"验证；手机没有回报，只能**再观察一次**。

```text
tap(x, y)
  → 等 300ms（UI 动画）
  → 重新 observe（只取 foreground + 节点集合的 hash）
  → 与操作前对比：
       前台 App 变了        → SUCCEEDED（跳转成功）
       前台没变但节点变了    → SUCCEEDED（页面内变化）
       两者都没变            → MISMATCH「点击已执行，但界面没有变化」
```

`MISMATCH` 在这里的含义非常准确：**点击确实发出去了，但屏幕没反应**——
可能是坐标落在空白处、可能是被弹窗挡住、可能是应用卡死。模型拿到这个状态才知道"再点一次没用"。

**成本控制**：验证用的 observe 只取"前台包名 + 节点数 + hash"，不取完整节点列表，
比对成本约一次 ADB 往返（`dumpsys window | grep mCurrentFocus` 比 `uiautomator dump` 快一个数量级）。
**【新增】** 一个轻量 `foreground()` 原语专门给验证用。

### C4. 工具清单（第一版）

| 工具 | 参数 | danger |
|---|---|---|
| `mobile_observe` | — | READ |
| `mobile_device_info` | — | READ |
| `mobile_screenshot` | — | READ |
| `mobile_tap` | `x, y` | WRITE |
| `mobile_swipe` | `x1,y1,x2,y2,duration_ms` | WRITE |
| `mobile_press_key` | `key: Literal[...]` | WRITE |
| `mobile_input_text` | `text: str(max 500)` | WRITE |
| `mobile_launch_app` | `package` | WRITE |

合计 8 个工具。对比 Home 的 7 个，规模相当。

**【待决策 D6】**：要不要 `mobile_tap_text(text)` 这种语义动作？
它能把"找节点 → 算中心坐标 → 点击"合成一步，模型成功率会明显提高，但会多一次 observe。
我倾向于**第一版不做**，先看模型用坐标点得准不准，再决定。

---

## D. Companion App 是否需要

### D1. ADB 已经能做 / 做不好

| 能力 | ADB | 说明 |
|---|---|---|
| 截图 | ✅ | `screencap -p` |
| 点击 / 滑动 | ✅ | `input tap/swipe` |
| 按键 | ✅ | `input keyevent` |
| 英文输入 | ✅ | `input text` |
| **中文输入** | ❌ | `input text` 不支持非 ASCII，需装 ADBKeyBoard 输入法 |
| UI 树 | ✅ | `uiautomator dump`（部分 ROM 慢或失败，要重试） |
| 启动 App | ⚠️ | `am start` 需要正确的 Activity，或 `monkey -p pkg 1` 兜底 |
| 前台 App | ✅ | `dumpsys window`（比 dump 树快） |
| 通知监听 | ❌ | 需要 `NotificationListenerService` |
| 主动事件（来电/推送） | ❌ | 需要常驻 App |
| 锁屏下操作 | ❌ | ADB 无法解锁（也不该） |
| 跨公网 | ❌ | ADB 需同网段或端口转发 |

### D2. 结论

**第一阶段不需要 Companion App。** ADB 覆盖了 9 个能力里的 8 个。

**真正需要 App 的触发条件**（按价值排序）：

1. **通知感知** —— 这是手机作为"世界"最独特的价值（"谁给我发消息了"），ADB 完全做不到；
2. **主动事件** —— 来电、闹钟、电量变化，需要常驻进程；
3. **中文输入稳定性** —— ADBKeyBoard 是第三方输入法，不如自建 App 可控；
4. **跨网络** —— ADB over WiFi 仍要求同网段，出差场景需要 relay。

**但有一个前置问题必须先解决**：`worlds/mobile/__init__.py` 里写的"多模态预算"。
App 一旦开始推通知和截图，事件流体积会立刻成为主要矛盾。

### D3. 如果要做，通信方式怎么选

**【待决策 D7】**（这一轮不定，只是列出选项）

| 方式 | 优点 | 缺点 |
|---|---|---|
| 手机 App 起 HTTP 服务，电脑主动连 | 与现有 FastAPI 同构、调试方便 | 手机 IP 会变；需要前台服务保活 |
| App 主动连电脑（WebSocket） | 能穿透 NAT、可主动推送 | 电脑侧要开端口（安全模型冲突） |
| 复用 MQTT（与 ESP32 同构） | **零新协议**，`MqttHomeStore` 的思路可复用 | 手机侧要跑 MQTT 客户端；语义是"设备"不是"世界" |

我倾向于第三种：**手机 App 作为 MQTT 客户端，发布 `mobile/<serial>/state`**，
这样后端连协议都不用新写。但这属于 M3 之后的事，本轮不做。

---

## E. 安全与验证

### E1. 危险等级怎么定

| 工具 | danger | 理由 |
|---|---|---|
| `mobile_observe` / `device_info` / `screenshot` | `READ` | 无副作用 |
| `mobile_tap` / `swipe` / `press_key` | `WRITE` | 改变屏幕状态，但可返回 |
| `mobile_launch_app` | `WRITE` | 启动应用 |
| `mobile_input_text` | `WRITE` + `always_confirm=False` | 输入可能含隐私（密码、验证码） |
| 对敏感包的任意操作 | `DESTRUCTIVE` + `always_confirm=True` | 见 E3 |

**【待决策 D4】**：`input_text` 是否应该 `always_confirm=True`？
我建议**默认不强制**（否则每输一个字都要确认，体验崩坏），但**敏感包名下强制**。

### E2. 现有 Policy 够不够用

`Policy.check(tool, arguments, danger)` 的决策链是 `rules 匹配 → 否则按 mode`
（`permission.py:126-151`），`Rule` 支持 `tool` glob + `argument` + `value_pattern` glob。
**这套机制不用改就能表达"手机包名黑名单"**：

```python
Rule(tool="mobile_launch_app", argument="package",
     value_pattern="com.*.bank*", decision=DENY, note="银行类应用禁止自动操作")
Rule(tool="mobile_*", argument=None, decision=ASK, note="mobile 默认每次询问")
```

唯一缺的是 `Rule.world` 字段（`ARCHITECTURE_PROPOSAL.md` §10 已经提出，但**当前代码里没有**）。
**【新增，可选】**：给 `Rule` 加 `world` 字段，让"mobile 默认 ask、computer 保持现状"能写进配置。
不改也能用（靠工具名前缀 glob `mobile_*` 达到近似效果）。

### E3. 参数校验放在哪

| 参数 | 校验点 | 规则 |
|---|---|---|
| 坐标 | Capability | `0 <= x < screen.width`，`0 <= y < screen.height`（**屏幕尺寸运行时才知道，必须动态校验**） |
| `duration_ms` | pydantic | `ge=50, le=5000` |
| `text` | pydantic + Capability | `max_length=500`；拒绝控制字符 |
| `package` | pydantic | 正则 `^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+)+$` |
| `key` | pydantic | `Literal[...]` 枚举，不是字符串 |

**坐标动态校验是必须的**：LLM 很容易按 1080x2400 生成坐标，而实际设备是 1440x3200。
越界不校验的话，`input tap` 会静默失败（不报错），然后被误判成 MISMATCH。

### E4. 操作结果的统一表达

复用 `ActionResult(status, target, observed, detail)`：

```python
ActionResult(
    status=MISMATCH,
    target="mobile:tap(540,1200)",
    observed={"foreground": "com.android.settings/.Settings", "nodes": 12},
    detail="点击已执行，但前台应用与界面节点均未变化",
)
```

**`observed` 里放的是"操作后重新观察到的状态"**，正好是 `ActionResult` 定义里说的
"动作后的实际状态"（`tools/types.py:59-62`）。

### E5. 多设备怎么避免操作错设备

三条硬约束：

1. **serial 必须显式配置**（`UA_MOBILE_SERIAL`），不做"自动选第一台"；
2. 每个工具的描述里带上当前设备型号（`"当前设备：Pixel 7 (R5CT30XXXX)"`），
   模型在生成参数前就知道自己在操作哪台；
3. `mobile_observe` 返回 `device.serial`，模型每次都能核对。

**【待决策 D3】**（同 B3）：第一版是否支持多设备。

---

## F. 实施计划

### F1. 第一阶段最小范围（M0 只读）

**只做四件事，能回答"现在屏幕上是什么"：**

| 工具 | 验收 |
|---|---|
| `mobile_device_info` | 返回型号/Android 版本/分辨率/连接方式 |
| `mobile_observe` | 返回前台 App + 可交互节点（文本、bounds） |
| `mobile_screenshot` | 落盘为 `.ua/attachments/<hash>.png`，返回引用与尺寸 |

**验收标准（必须真机跑）**：
1. 插上 USB、开 USB 调试 → `mobile_device_info` 能说出机型与分辨率；
2. 在微信界面调 `mobile_observe` → 返回 `com.tencent.mm` 与 3 个以上可点节点；
3. 调 `mobile_screenshot` → 文件存在、尺寸与 `device_info` 一致、能用系统看图软件打开；
4. 拔掉数据线 → 三个工具都返回 `UNREACHABLE`，不是超时也不是崩溃。

**不做**：任何点击/输入（M1 才做），所以 M0 零风险，可以先跑通链路。

### F2. 目录结构

```text
src/universal_agent/worlds/mobile/
├── __init__.py       # 只导出 build_mobile_tools / AdbMobileStore
├── model.py          # DeviceInfo / AppInfo / UiNode / MobileSnapshot / ScreenshotRef / MobileError
├── caps.py           # MobileStore Protocol + 8 个 ToolDefinition
├── adb.py            # AdbMobileStore：argv 白名单构造器 + _run + 解析 dump
├── dump.py           # uiautomator XML → list[UiNode]（纯函数，最好测）
└── attachments.py    # 截图落盘 + sha256 + 引用（T-35 的最小版）
```

`dump.py` 单独拆出来的理由：XML 解析是唯一能纯函数测试的部分，放独立文件可以
用样本 XML 覆盖各种畸形输入（空 dump、超长 text、缺 bounds），不需要真机。

### F3. 需要新增的文件

| 文件 | 内容 |
|---|---|
| `worlds/mobile/model.py` | 数据模型 + `MobileError(status, message)` |
| `worlds/mobile/caps.py` | Protocol + `build_mobile_tools(store)` |
| `worlds/mobile/adb.py` | `AdbMobileStore`（唯一接触 subprocess 的地方） |
| `worlds/mobile/dump.py` | `parse_ui_dump(xml) -> list[UiNode]` |
| `worlds/mobile/attachments.py` | 截图存储（最小版 T-35） |
| `tests/test_mobile_dump.py` | 纯函数测试（样本 XML） |
| `tests/test_mobile_caps.py` | 用 `FakeMobileStore` 测工具层（参数校验、MISMATCH） |
| `tests/test_mobile_adb_argv.py` | 用假 `adb` 可执行文件测 argv 构造与错误映射 |

### F4. 需要修改的现有文件

| 文件 | 改动 | 风险 |
|---|---|---|
| `product/config.py` | 加 `mobile_world: str = "off"`、`mobile_serial: str = ""`、`mobile_adb_timeout_s: float = 10.0` | 低（纯新增字段） |
| `product/runtime.py` | `create()` 加一个 `elif settings.mobile_world == "adb":` 分支 | **低**，不改 `__init__` 签名 |
| `product/api.py`（可选） | 若要页面看手机，加 `/api/mobile/*` | 第一版不做 |
| `README.md` | 补 mobile world 的开关与前置条件 | 低 |

**关于"不修改 Runtime"这条约束**：`Runtime.__init__` 有 `home_store` 字段（75、87 行），
Web API 靠它读状态。但 **Mobile 第一版不需要 Web API**，所以
**只需要在 `create()` 里装工具，不必给 `__init__` 加字段**——约束可以完整遵守。

### F5. 测试方案

三层，从便宜到贵：

| 层 | 用什么 | 测什么 | 需要真机 |
|---|---|---|---|
| 单元 | 样本 XML | `parse_ui_dump` 的各种畸形输入 | 否 |
| 契约 | `FakeMobileStore` | 工具参数校验、`MISMATCH` 判定、`UNREACHABLE` 映射 | 否 |
| 适配器 | 假 `adb` 可执行文件（shell 脚本记录 argv、返回预设输出） | argv 构造正确、超时、exit≠0、设备离线 | 否 |
| 冒烟 | 真机 | 三个只读工具、拔线行为 | **是** |

**不要 mock `asyncio.create_subprocess_exec`**。用一个真的假可执行文件（放到 `tmp_path` 并
`PATH` 前置），能同时验证"参数传对了"和"输出解析对了"，比 mock 更接近真实。

### F6. 各阶段验收标准

| 阶段 | 范围 | 验收（必须真机） |
|---|---|---|
| **M0** | device_info / observe / screenshot | 说清当前屏幕；拔线报 UNREACHABLE |
| **M1** | tap / swipe / press_key / input_text / launch | 完成「打开设置 → 关掉 WiFi → 返回」三步，每步 `SUCCEEDED` |
| **M2** | 操作后验证（MISMATCH）、`tap_text`、`wait_for` | 点空白处 → 报 MISMATCH 而不是 SUCCEEDED |
| **M3** | scripted（一次调用内多步）、通知感知 | 填一个 5 字段表单不产生 5 次往返 |

### F7. 预计的技术难点

| # | 难点 | 影响 | 建议 |
|---|---|---|---|
| 1 | `uiautomator dump` 在部分 ROM 上慢或失败 | observe 不稳定 | 重试 2 次 + 超时回退到 `dumpsys window` 只取前台 |
| 2 | 中文输入 | `input_text` 直接失败 | 第一版明确不支持，报 FAILED 并说明；装 ADBKeyBoard 才支持 |
| 3 | 坐标与截图分辨率不一致 | 点错位置 | 以 `device_info.screen` 为准，动态校验 |
| 4 | ADB server 端口冲突（5037） | 连不上 | 启动时 `adb start-server`，失败给出明确提示（不是堆栈） |
| 5 | 截图体积（1440p 约 1-3MB） | 会话膨胀 | 内容寻址落盘 + 默认不喂模型 |
| 6 | `am start` 需要准确 Activity | 启动失败 | 优先 `monkey -p pkg 1`，失败再尝试解析 `cmd package resolve-activity` |

---

## G. 待决策问题汇总（8 条）

| # | 问题 | 我的建议 | 不定的后果 |
|---|---|---|---|
| D1 | 只做 Android？iOS 排除？ | **只做 Android**。iOS 需 Mac + WDA + 开发者账号，当前环境做不到 | 若你要 iOS，整个 ADB 路线作废 |
| D2 | 第一版是否允许点击输入？ | **M0 只读先跑通，M1 再开写入** | 直接上写入，出问题难定位是链路还是参数 |
| D3 | 单设备还是多设备？ | **单设备**，serial 显式配置，不做"自动选第一台" | 多设备 + 默认选择 = 操作错设备的直接原因 |
| D4 | `input_text` 是否每次都审批？ | 默认不强制，**敏感包名下强制** | 全强制则体验崩坏；全放开则密码可能被输入到错误窗口 |
| D5 | 截图是否默认喂给模型？ | **第一版不喂**，只落盘 + 引用 | 一喂图就要处理 token 预算与事件流体积（T-35 的全部复杂度） |
| D6 | 是否需要 `tap_text` 语义动作？ | 第一版不做，先看坐标点击成功率 | 做了会多一次 observe，收益未验证 |
| D7 | App 与电脑的通信方式（M3 才需要） | 倾向复用 MQTT（`mobile/<serial>/state`） | 现在不定也不阻塞，但会影响 M3 的工作量 |
| D8 | `HomeError` 是否提取为共享 `WorldError`？ | **暂不提取**。Mobile 自己定义 `MobileError`，字段相同；等第三个 world 出现再抽象 | 提前抽象会让 home 包多一个"公共依赖"的角色，反而增加耦合 |

---

## H. 我建议的第一阶段最小方案（一句话版）

> **M0 只读三件套：`mobile_device_info` / `mobile_observe` / `mobile_screenshot`，
> 单设备、serial 显式配置、截图落盘不喂模型、不做任何点击输入。**
> 验收标准是"能说清当前屏幕 + 拔线报 UNREACHABLE"。
>
> 这一阶段不碰 Agent Core、不改 Runtime 的 `__init__`、不动 Home World、
> 不给 `Rule` 加 `world` 字段、不引入 MCP、不写 Companion App。
> 新增 5 个源文件 + 3 个测试文件，改 2 个现有文件（config 加字段、runtime 加一个 elif 分支）。

**为什么先做只读**：手机世界最大的不确定性不是"能不能点"，而是"能不能稳定地看到屏幕"。
`uiautomator dump` 在真机上的成功率、耗时、畸形输出，必须先摸清楚——否则后面所有
动作都在一个不稳定的观察基础上做验证，MISMATCH 会变成噪声。

---

## I. 与现有约束的逐条对照

| 约束 | 是否遵守 | 说明 |
|---|---|---|
| 不修改 Agent Core 和 Runtime | ✅ | 只在 `create()` 加一个 elif，不动 `__init__` 签名与 Agent Loop |
| 不创建 Mobile Agent | ✅ | 复用同一个 `Agent`，只换工具集 |
| Mobile World 不拥有自己的 Agent Loop | ✅ | 工具内部没有循环；M3 的 scripted 是"一次调用内的有界程序"，不是 loop |
| Mobile World 不直接依赖 ADB 命令 | ⚠️ **需要澄清** | 我理解为"capability 层不依赖 ADB"。`adb.py` 必然要写命令——那是 Adapter 的职责。若你的意思是"连 Adapter 也不能碰 adb 命令"，那就得走 Companion App，成本高一个数量级 |
| USB 和 WiFi 用同一个 MobileStore | ✅ | 只有 serial 不同 |
| 不引入 MCP | ✅ | 本地 subprocess，无 MCP |
| 不做复杂 Companion App | ✅ | 第一阶段完全不做 |
| 不新增 World Router / 插件协议 / DSL | ✅ | 就是 `if settings.mobile_world == "adb"` |
| 不为了 Mobile 改坏 Home | ✅ | 不改 `worlds/home/**` 任何文件 |

> 第 4 条是本提案唯一需要你确认理解的地方：**"Mobile World 不直接依赖 ADB 命令"**
> 我按"分层依赖"实现（caps 不依赖，adb.py 依赖），而不是"整个 world 不含 adb 命令"。
> 如果是后者，请明确，那会改变整个方案的实施成本。
