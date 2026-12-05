# M2 第一阶段：Open-AutoGLM 源码审计报告

- 审计对象：`.ua/vendor/Open-AutoGLM`（vendored 副本）
- 上游来源：`https://github.com/zai-org/Open-AutoGLM.git`
- 提交：`86f55382982fb054e8fc98ca80609dff8a2cdc3c`（`Update README_en.md`）
- 审计方式：**纯只读**。未修改任何上游文件，未执行任何应用工作流，未启动 Agent 跑任务
- 审计时间：2026-12-05
- 审计范围：Android 路径全量 + 公共层（model/config/device_factory）；iOS(`xctest/`)、HarmonyOS(`hdc/`) 仅做存在性确认，不做能力评估（本项目不用）

---

## 0. 一句话结论

**Open-AutoGLM 提供的是一个"决策循环 + 动作投递器"，不是一个"执行运行时"。**

它能把"看屏幕 → 问模型 → 执行一个动作"串起来，但链路上**没有一处**在判断"动作到底生效了没有"：

- 14 个动作键映射到 **13 个处理器**，其中 **12 个**无条件 `return ActionResult(True, False)`；唯一会因为失败返回 False 的是 `_handle_launch`，而它只看"应用名是否在字典里"，不看启动结果
- 全仓 Android 路径 **`grep "def verify\|verify_\|assert \|retry\|max_retries"` 零命中**
- 模型输出格式错误 → 被降级成 `finish(message=<原文>)`（`agent.py:192-195`），即**解析失败 = 任务"成功"结束**
- 所有 `subprocess.run` **不检查 returncode**

因此，M2 的包装重点不是"把它的能力暴露出来"，而是**在外面补一层它没有的东西**：判定、护栏、停止、可观测。

---

## 1. 代码结构与规模

### 1.1 总量

40 个 Python 文件，8309 行。Android + 公共层相关约 3616 行，其中真正决定行为的核心四文件是 **1109 行**。

| 文件 | 行数 | 定位 | 本次是否逐行阅读 |
|---|---|---|---|
| `main.py` | 853 | CLI 入口、系统自检、交互模式 | ✅ 全文 |
| `phone_agent/agent.py` | 253 | **决策循环**（核心） | ✅ 全文 |
| `phone_agent/actions/handler.py` | 399 | **动作分发与执行**（核心） | ✅ 全文 |
| `phone_agent/model/client.py` | 290 | 模型调用与响应解析 | ✅ 全文 |
| `phone_agent/device_factory.py` | 167 | 设备后端选择的**全局单例** | ✅ 全文 |
| `phone_agent/adb/connection.py` | 353 | 连接管理（唯一支持 `adb_path` 的地方） | ✅ 全文 |
| `phone_agent/adb/device.py` | 252 | 8 个设备控制函数 | ✅ 全文 |
| `phone_agent/adb/input.py` | 109 | 文本输入（ADB Keyboard 广播） | ✅ 全文 |
| `phone_agent/adb/screenshot.py` | 109 | 截图 + 黑图兜底 | ✅ 全文 |
| `phone_agent/config/timing.py` | 167 | 延时配置（env 可覆盖） | ✅ 全文 |
| `phone_agent/config/apps.py` | 226 | 应用名 → 包名映射（168 条） | ✅ 全文 |
| `phone_agent/config/prompts*.py` | 75/79/77 | 系统提示词 | 仅确认导出 |
| `phone_agent/config/i18n.py` | 81 | 中文/英文 UI 文案 | 仅确认导出 |
| `examples/basic_usage.py` | 190 | 官方用法示例 | ✅ 全文 |
| `phone_agent/agent_ios.py` + `xctest/*` | 277 + 1416 | iOS 路径 | ❌ 不评 |
| `phone_agent/hdc/*` | 1018 | HarmonyOS 路径 | ❌ 不评 |
| `scripts/*` | 244 | 部署自检脚本 | ❌ 不评 |

### 1.2 分层

```
main.py                          ← 唯一带"体检"的入口（且体检会硬拦 ADB Keyboard）
  └─ phone_agent/__init__.py     ← 只导出 PhoneAgent / IOSPhoneAgent
       ├─ agent.py               ← 决策循环（run / step / reset / _execute_step）
       │    ├─ model/client.py    ← OpenAI 兼容流式调用 + 响应切分
       │    └─ actions/handler.py ← 动作字典 → 14 个 _handle_* → device_factory
       └─ device_factory.py      ← 全局单例，ADB / HDC 后端切换
            └─ adb/
                 ├─ connection.py ← 连接（唯一有 adb_path 参数）
                 ├─ device.py     ← tap/swipe/back/home/launch/current_app
                 ├─ input.py      ← type_text/clear_text/IME 切换
                 └─ screenshot.py ← screencap + pull + 黑图兜底
```

设计上有两个真实的正面属性，后面方案设计要用：

1. **仓库只有一个动作分发点**：`ActionHandler.execute()`（`handler.py:45`）。所有动作都从这进。
2. **所有设备操作都收在 `DeviceFactory` 的 13 个同名方法里**（`device_factory.py:48-126`），且 `ActionHandler` 每次都**重新 `get_device_factory()`**（`handler.py:124/147/155/186/192/198/209/220`），不缓存引用。这两点让"单点拦截 + 单点验证"在技术上可行。

---

## 2. 执行调用链（含行号）

### 2.1 CLI 入口阶段

```
main.main()                                    main.py:684
├─ parse_args()                                main.py:686 → 355
├─ set_device_type(DeviceType.ADB)             main.py:698
├─ args.list_apps?  → 打印并 return            main.py:707-728
├─ handle_device_commands(args)                main.py:731 → 602
│    ├─ --list-devices / --connect / --disconnect / --enable-tcpip
│    └─ conn = ConnectionClass()  ← 注意：不传 adb_path   main.py:620-621
├─ check_system_requirements(ADB)              main.py:735 → 37
│    ├─ 1. shutil.which("adb")                 main.py:71        ← 不在 PATH 直接判死
│    ├─ 2. adb devices                         main.py:129
│    └─ 3. adb shell ime list -s
│           必须含 com.android.adbkeyboard/.AdbIME
│           否则 all_passed=False              main.py:206-220   ← 本项目必死（M1.5 已证未装）
├─ 失败 → sys.exit(1)                          main.py:741
├─ check_model_api(base_url, model)            main.py:744 → 272
│    失败 → sys.exit(1)                        main.py:745
├─ ModelConfig(...)                            main.py:748-753
├─ AgentConfig(max_steps, device_id, ...)      main.py:771-776
├─ agent = PhoneAgent(...)                     main.py:778-781
└─ agent.run(task)  /  交互模式 while True     main.py:823 / 829-849
```

**结论**：`main.py` 不可作为我们的入口。两个硬门槛（`adb` 必须在 PATH、ADB Keyboard 必须已装）都是本项目当前不满足的；且 CLI 无结构化输出、无超时、无取消。

### 2.2 单步执行阶段（核心，`_execute_step`）

```
_execute_step(user_prompt, is_first)                     agent.py:136
├─ self._step_count += 1                                  agent.py:140
├─ device_factory = get_device_factory()                  agent.py:143   ← 全局单例，见 §4.6
├─ screenshot = factory.get_screenshot(device_id)         agent.py:144   ← 不在 try 内
├─ current_app = factory.get_current_app(device_id)       agent.py:145   ← 不在 try 内，可能 raise
│
├─ [is_first] 追加 system message                         agent.py:149-151
│             追加 user(text=任务+屏幕信息, image=b64)     agent.py:153-160
├─ [else]     追加 user(text=屏幕信息, image=b64)          agent.py:162-169
│
├─ try: response = model_client.request(self._context)    agent.py:172-177
│  except → StepResult(finished=True, message="Model error")  agent.py:178-187
│
├─ try: action = parse_action(response.action)            agent.py:190-191
│  except ValueError:
│      action = finish(message=response.action)           agent.py:195   ← ★ 解析失败 → 假成功
│
├─ print(thinking / action)  [verbose]                    agent.py:197-202
├─ 把上一条 user 消息里的图片删掉（省 token）               agent.py:205
│
├─ try: result = action_handler.execute(action, w, h)     agent.py:208-211
│  except → 用 finish(str(e)) 再 execute 一次             agent.py:212-217
│
├─ 追加 assistant 消息：<think>…</think><answer>…</answer> agent.py:220-224
├─ finished = (action._metadata=="finish") or result.should_finish   agent.py:227
└─ return StepResult(...)                                 agent.py:237-243
```

### 2.3 动作执行阶段（`ActionHandler.execute`）

```
execute(action, screen_width, screen_height)               handler.py:45
├─ action_type = action.get("_metadata")                   handler.py:59
├─ == "finish"  → ActionResult(True, should_finish=True)    handler.py:61-64
├─ != "do"      → ActionResult(False, should_finish=True,
│                              "Unknown action type: …")   handler.py:66-71  ← ★ 未知类型也结束任务
├─ handler_method = self._get_handler(action["action"])    handler.py:73-74 → 90
│    14 个键：Launch/Tap/Type/Type_Name/Swipe/Back/Home/
│             Double Tap/Long Press/Wait/Take_over/Note/Call_API/Interact
├─ None → ActionResult(False, should_finish=False, "Unknown action")  handler.py:76-81
├─ try: return handler_method(action, w, h)                handler.py:83-84
└─ except → ActionResult(False, False, "Action failed: …") handler.py:85-88
```

### 2.4 设备层

```
_handle_tap      → factory.tap(x,y)       → adb.tap        device.py:41-61
                     └ x,y = element/1000*screen_w/h    handler.py:110-116
_handle_swipe    → factory.swipe(...)     → adb.swipe      device.py:121-167
_handle_launch   → factory.launch_app()   → adb.launch_app device.py:208-245
_handle_type     → detect_and_set_adb_keyboard()          input.py:56-87
                 → clear_text()                            input.py:40-53
                 → type_text()                             input.py:8-37
                 → restore_keyboard()                      input.py:90-102
截图              → adb.get_screenshot()                    screenshot.py:25-85
前台应用          → adb.get_current_app()                   device.py:12-38
```

所有命令最终落到 `_get_adb_prefix(device_id)`，该函数**在三个模块里各有一份完全相同的实现**，且都把 `"adb"` 写成字面量：

- `device.py:248-252`
- `input.py:105-109`
- `screenshot.py:88-92`

---

## 3. 关键类与方法

### 3.1 `PhoneAgent`（`agent.py:42`）

| 成员 | 行号 | 语义 | 对外可用性 |
|---|---|---|---|
| `AgentConfig.max_steps` | 20 | 步数上限，默认 100 | 构造时可注入 |
| `AgentConfig.device_id` | 21 | 传给 `ActionHandler`，作为 `adb -s` 的值 | 构造时可注入 |
| `AgentConfig.system_prompt` | 23 | `__post_init__` 按 `lang` 填默认值 | 可覆盖 |
| `PhoneAgent.__init__` | 64-82 | 建 `ModelClient` + `ActionHandler`，**不调 `set_device_type`** | — |
| `run(task)` | 84-110 | 清空上下文 → 首步 → `while` 裸循环 | 阻塞、不可中断 |
| `step(task=None)` | 112-129 | 单步；`task` 仅首步必需 | **可外部驱动**（关键） |
| `reset()` | 131-134 | 清 `_context` 与 `_step_count` | 可用 |
| `_execute_step` | 136-243 | 真正的一步 | 私有，但可被重写 |
| `context` / `step_count` | 245/251 | 只读属性 | 可用于观测 |

**`run()` 的实际形态**（`agent.py:104-110`）：

```python
while self._step_count < self.agent_config.max_steps:
    result = self._execute_step(is_first=False)
    if result.finished:
        return result.message or "Task completed"
return "Max steps reached"
```

全仓无 `threading.Event`、无 `asyncio`、无 `cancel`、无 `pause`、无 `signal` 处理——已 grep 确认。**唯一的外部控制点是 `step()`**。

### 3.2 `ActionHandler`（`handler.py:24`）

| 成员 | 行号 | 语义 |
|---|---|---|
| `confirmation_callback` | 42 | 缺省走 `_default_confirmation`（`input()`，320-324） |
| `takeover_callback` | 43 | 缺省走 `_default_takeover`（`input()`，326-329） |
| `execute()` | 45-88 | **唯一分发点** |
| `_handle_tap` | 130-149 | 仅当 `"message" in action` 才走确认（139-145） |
| `_handle_type` | 151-173 | 无条件切 IME，恒 `True`（173） |
| `_handle_launch` | 118-128 | 唯一有失败返回的动作 |
| `_handle_interact` | 253-256 | **空实现**，直接返回 `(True, False, "User interaction required")` |
| `_handle_note` / `_handle_call_api` | 241-251 | **空实现**，恒 `True` |
| `_send_keyevent` | 258-318 | **定义但全仓零调用**（死代码） |
| `parse_action()` | 332-387 | 见 §4.3 |

### 3.3 `ModelClient`（`client.py:41`）

| 成员 | 行号 | 语义 |
|---|---|---|
| `ModelConfig.base_url` | 17 | 默认本地 8000，可完全注入 |
| `ModelConfig.model_name` | 19 | 默认 `autoglm-phone-9b` |
| `ModelClient.__init__` | 49-51 | `OpenAI(base_url=…, api_key=…)`，**无 timeout 参数** |
| `request()` | 53-… | `stream=True`（71-80），逐 chunk 拼 content |
| `_parse_response()` | 176 | 四条规则；规则 4 兜底 `return "", content` |
| `MessageBuilder.create_user_message` | 219+ | 图片转 `data:image/png;base64,…` |
| `MessageBuilder.build_screen_info` | 278-290 | `{"current_app": …}` 的 JSON |

### 3.4 `DeviceFactory`（`device_factory.py:15`）

13 个方法，全部是 `return self.module.<同名函数>(...)` 的一行转发。`module` 由 `DeviceType` 决定（32-46）。

`device_factory.py:143-167` 是**进程级全局单例**：

```python
_device_factory: DeviceFactory | None = None

def set_device_type(device_type: DeviceType):
    global _device_factory
    _device_factory = DeviceFactory(device_type)

def get_device_factory() -> DeviceFactory:
    global _device_factory
    if _device_factory is None:
        _device_factory = DeviceFactory(DeviceType.ADB)
    return _device_factory
```

`set_device_type` 的调用点全仓只有一处：`main.py:698`。`PhoneAgent.__init__` 不调用它。

---

## 4. 十二项关键代码事实

每条格式：**事实 → 证据 → 对本项目的影响**。

### 4.1 解析失败被伪装成"任务成功"

`agent.py:190-195`：

```python
try:
    action = parse_action(response.action)
except ValueError:
    action = finish(message=response.action)   # ← 原文塞进 message
```

`parse_action` 只在三种情况返回：`do(...)` / `finish(...)` / `do(action="Type")` 特例（`handler.py:348-382`），其余一律 `raise ValueError`（`handler.py:384`）。

**影响**：模型输出任何不合格式的文本（空响应、markdown 代码块、多余标签），都会被转成一个"成功结束"。**这是本审计发现的最严重缺陷**，因为它在语义上把"我不理解"变成了"我做完了"。既有包装 `run_agent.py:395-398` 已经不得不自己补一条判据来识别这种假 finish。

### 4.2 未知动作类型也结束任务

`handler.py:66-71`：`action_type != "do"` 时返回 `should_finish=True`。

`parse_action` 只产生 `_metadata` 为 `"do"` 或 `"finish"`，所以正常不会触发。但若上游解析被替换（例如我们的适配器重写 `parse_action`），任何 `_metadata` 拼错的 dict 都会**直接终止任务**，而不是报错重试。

### 4.3 `finish` 的消息是用字符串切片抠出来的

`handler.py:378-382`：

```python
elif response.startswith("finish"):
    action = {
        "_metadata": "finish",
        "message": response.replace("finish(message=", "")[1:-2],
    }
```

`[1:-2]` 假定原文恰好是 `finish(message="…")`。若模型写成 `finish(message='…')` 或带尾随空格/换行，切出来的 message 会带上残留字符或截断。`parse_action` 开头有 `response.strip()`（347），能挡一部分，但**括号内引号风格、转义、多余空格都不处理**。

**影响**：任务结论文本不可信。适配器必须把"结论"与"结论文本"分开：结论由我们自己的验证引擎给，文本只作参考。

### 4.4 `Type` 动作无条件成功，且强依赖 ADB Keyboard

`handler.py:151-173` 四步：切 IME → 清空 → 输入 → 恢复 IME，**中间没有任何结果检查**，最后 `return ActionResult(True, False)`。

底层 `type_text`（`input.py:8-37`）走的是：

```
adb shell am broadcast -a ADB_INPUT_B64 --es msg <base64>
```

`detect_and_set_adb_keyboard`（`input.py:56-87`）会把 `default_input_method` 改成 `com.android.adbkeyboard/.AdbIME`。本机**未安装该输入法**（M1.5 已实测确认），因此：

- `ime set` 失败，命令 exit code 仍是 0（不走 `cmd ime` 的失败分支也不会报错），`current_ime` 原样返回
- 广播无接收者，`am broadcast` 打印 `Broadcast completed: result=0`，exit 0
- `_handle_type` 依然返回 `True`

**影响**：这是 M1.5 三约束死锁的代码级根因。包装必须**绕开 `_handle_type` 整条链路**，不能只换 `type_text`（因为 IME 切换仍会执行）。

### 4.5 截图失败返回 1080×2400 黑图，而坐标换算用的正是这两个数

`screenshot.py:95-109`：

```python
def _create_fallback_screenshot(is_sensitive: bool) -> Screenshot:
    default_width, default_height = 1080, 2400
    black_img = Image.new("RGB", (default_width, default_height), color="black")
```

失败路径有三条：`Status: -1`/`Failed`（54-55）、pull 后文件不存在（65-66）、任何异常（83-85）。

而 `agent.py:209-211` 用 `screenshot.width/height` 做相对坐标换算，`handler.py:114-115`：

```python
x = int(element[0] / 1000 * screen_width)
y = int(element[1] / 1000 * screen_height)
```

本机实际坐标系 **2560×1600**（`mRotation=1`）。

**影响**：一旦截图失败，模型看到黑图（决策已无意义），同时后续所有 tap 坐标会按 1080×2400 换算——即 **y 轴放大 1.5 倍、x 轴缩小 2.37 倍**。不是"可能点错"，是"必然点错"。适配器必须在截图失败时**中止本步**，而不是让流程继续。

### 4.6 设备工厂是全局单例，且 `PhoneAgent` 不初始化它

`PhoneAgent.__init__`（`agent.py:64-82`）只建 `ModelClient` 和 `ActionHandler`，不碰 `set_device_type`。`get_device_factory()` 在首次调用时惰性创建 ADB 后端（`device_factory.py:165-167`）。

**影响**：
- 同进程内两个 `PhoneAgent` 共享同一个后端对象 → 无法在同一进程里同时跑两台设备的不同后端
- 任何模块级补丁（例如替换 `DeviceFactory.get_screenshot`）会**全局生效**，影响同进程所有 Agent
- 单看类定义无法判断"这台 Agent 走 ADB 还是 HDC"，必须看进程里最后一次 `set_device_type`

### 4.7 `get_current_app` 在设备休眠时抛异常，且不在 try 内

`device.py:24-29`：

```python
result = subprocess.run(adb_prefix + ["shell", "dumpsys", "window"], ...)
output = result.stdout
if not output:
    raise ValueError("No output from dumpsys window")
```

`agent.py:143-145` 这两行**不在任何 try 里**（try 从 172 行才开始）。

**影响**：这就是 M1.5 记录的 **C1**（休眠态 `dumpsys`/`uiautomator` 返回空壳但 exit=0）在 upstream 的直接后果——设备一休眠，`step()` 抛 `ValueError`，异常直接穿透到调用方，整个循环崩掉。适配器必须在每步前做设备可用性前置检查。

### 4.8 应用名硬映射 168 条，不认识就拒绝启动

`device.py:225-226`：

```python
if app_name not in APP_PACKAGES:
    return False
```

`APP_PACKAGES`（`apps.py:3-188`）168 条，英文键 118 条，中文键 50 条。有「微信」「淘宝」「Chrome」，**没有「设置」的中文键**（只有 `"Settings"`），也**没有小米浏览器**。既有包装 `run_agent.py:224-246` 就是为此在内存里补了一套中文别名——但补的是 **Huawei 包名**（`com.huawei.*`）。

**影响**：`Launch` 动作在我们的 MIUI 设备上会大面积 `App not found`。需要一套按设备生成的别名表（M1 已扫出 `com.miui.*` 真实包名，可直接复用）。

### 4.9 模型调用没有超时

`client.py:51`：`OpenAI(base_url=…, api_key=…)` —— **没有 `timeout=`**。
`client.py:71-80`：`stream=True`，无外层超时。

对比 `connection.py`：那里每个 `subprocess.run` 都带 `timeout=`（5/10 秒），说明作者知道要加超时，只是模型调用漏了。

**影响**：`agent.step()` 可能**无限期阻塞**在一次网络读上。这是"外部能否可靠停止"的决定性事实：**在进程内无法用信号/标志位中断一次阻塞的 socket 读**（Python 的 `signal` 只在主线程、且 Windows 上不可用）。可靠的停止只能靠**杀进程**。

### 4.10 全链路不检查 returncode

| 位置 | 命令 | 是否检查 |
|---|---|---|
| `device.py:58/81/85/113/153/183/202/231` | `input tap/swipe/keyevent`、`monkey` | ❌ |
| `input.py:23/49/69/78/100` | `am broadcast`、`settings get`、`ime set` | ❌ 仅 `settings get` 读了 stdout |
| `screenshot.py:45/58` | `screencap`、`pull` | ❌ 只看输出关键字与文件是否存在 |
| `handler.py:314` | `input keyevent`（死代码） | ❌ |
| `connection.py:76/112/128/244/273/285/314/321` | `connect/devices/tcpip/...` | 部分（`tcpip` 在 248 行用了 returncode） |

全仓 `returncode` / `check=` 仅 4 处命中，全在 `connection.py` 与 `xctest/screenshot.py`。

**影响**：与 M1.5 已确立的纪律完全一致——**exit=0 不能作为成功证据**。而 upstream 连 exit code 都懒得看，因此"动作已送达"和"动作已生效"在代码里根本没有区分。

### 4.11 没有"连接"概念，也就没有"释放"

上游不维护长连接：每个动作都是一次独立的 `subprocess.run(["adb", …])`，adbd 的连接由 adb server 复用。

- `ADBConnection` 只有 `connect` / `disconnect` / `enable_tcpip` / `restart_server`（`connection.py:56/97/219/305`），**没有 `close()`、没有 `__enter__`/`__exit__`、没有上下文管理**
- `PhoneAgent` 也没有 `close()` / `shutdown()`（`agent.py` 全文）
- 设备侧产生的临时文件 `/sdcard/tmp.png`（`screenshot.py:46`）**从不删除**，本地 temp 文件只在成功路径删（`screenshot.py:77`），异常路径不删

**影响**：任务结束不需要"释放设备"，但**进程被 kill 时会留下 adb 子进程与设备上的残留文件**。适配器需要在收尾时做清理（父进程 kill 后 `adb shell rm` 未必能执行，需在下次启动时自检）。

### 4.12 多设备时存在串设备 / 静默失败风险

`_get_adb_prefix`（`device.py:248-252`）只在 `device_id` 非空时才拼 `-s`。当 `device_id` 为 `None` 且机器上连着两台设备时，`adb` 会返回
`error: more than one device/emulator`，退出码 1 —— **但调用方不检查 returncode**，于是：

- `tap()` 正常返回 `None`（`device.py:58-61`）
- `_handle_tap` 返回 `ActionResult(True, False)`（`handler.py:149`）
- 循环继续，模型看到"没变化的截图"，再点一次

`main.py:813-816` 更是只把 `devices[0].device_id` **打印**出来（`"(auto-detected)"`），**不写回 `agent_config.device_id`**。

**影响**：这就是"串设备"在代码层的真实形态——不是点到另一台设备上，而是**在没有任何证据的情况下继续跑**。适配器必须强制要求显式 `serial`，并在启动时校验"当前 `adb devices` 只有目标设备"（或至少确认目标在列表中且状态为 `device`）。

---

## 5. 七个已知陷阱在 upstream 中的对应表现

| 陷阱 | 编号 | upstream 对应代码 | 后果 |
|---|---|---|---|
| 休眠态截图黑图/dump 空壳但 exit=0 | C1 | `device.py:28-29` 抛 `ValueError`；`screenshot.py:83-85` 吞异常返回黑图 | 崩循环 / 坐标全错 |
| exit=0 ≠ 生效（含文本截断） | C2 | `device.py` 全部 `subprocess.run` 无检查；`handler.py:149/173/188/194` 恒 `True` | 动作"成功"但界面没变 |
| 坐标系 2560×1600 ≠ `wm size` 1600×2560 | C3 | upstream 用截图尺寸（`agent.py:210`），**这一点是对的**；但失败时退化成 1080×2400 | 正常路径正确，失败路径灾难 |
| 两套 adb 抢 5037 | C4 | `device.py:251` / `input.py:108` / `screenshot.py:91` / `handler.py:313` 硬编码 `"adb"`；`connection.py:47` 有 `adb_path` 但 `main.py:621` 不传 | 无法固定用项目 adb 37.0.3 |
| 空 EditText 读出 hint 占位符 | C6 | upstream **不读控件文本**，只吃模型看图结论 | 模型可能把 hint 当已输入内容 |
| MIUI `.Settings` 落到子页 | C7 | upstream 只按 `APP_PACKAGES["Settings"]` 走 `monkey` | 可能落到锁屏设置页 |
| 充电动画覆盖层劫持 dump | C8 | `get_current_app` 解析 `mCurrentFocus`，覆盖层不改它 → **看不出来** | 拿到"前台正确 + 画面无关"的矛盾态 |

C3 一项要特别说明：**upstream 在正常路径上是对的**，因为 `screencap` 输出的 PNG 尺寸就是真实坐标系；它错在失败兜底。这一点在写包装时不能"顺手改成读 `wm size`"，那反而会引入 C3。

---

## 6. 运行环境事实（直接决定包装方案）

| 事实 | 证据 | 影响 |
|---|---|---|
| 工程 `.venv` **没有** `openai`、**没有** `PIL` | `.venv/Scripts/python.exe -c "import openai"` → `ModuleNotFoundError`；`import PIL` 同样 | Open-AutoGLM **无法**在工程主运行时内进程导入 |
| `.ua/venv-autoglm` 有 `openai 3.63.0` + `Pillow 13.0.0`，Python 3.13.14 | 实测 | 唯一可运行环境，与工程 `.venv` 同为 3.13.14 |
| 工程依赖只有 pydantic/httpx/typer/rich | `pyproject.toml:13-18` | 引入 openai+Pillow 属实质依赖扩张 |
| `adb` **不在 PATH** | PowerShell `Get-Command adb` → not found；`which -a adb` 空 | upstream 的 `"adb"` 字面量**当前完全不可用** |
| 项目 adb 在 `.iot/android/platform-tools/adb.exe`，v37.0.3 | 实测 | 与雷电 adb 34.0.4 并存（C4 累计 7 次冲突） |
| 既有包装需 `export PATH="/d/leidian/LDPlayer9:$PATH"` | `OPEN_AUTOGLM_REAL_DEVICE_EVALUATION.md:54,602` | 证明 PATH 注入是已验证可行的做法 |
| Git Bash 会改写 `shell` 后的绝对路径 | 同上 `:55`，需 `MSYS_NO_PATHCONV=1` | 调用方环境变量必须显式设置 |
| `PYTHONPATH` 必须是 Windows 风格 | 同上 `:56`，Unix 风格 `/e/...` 不被识别 | 子进程环境必须显式构造 |

---

## 7. 既有包装先例（`.ua/autoglm/run_agent.py`，439 行）

这是 M2 最重要的既有资产：**它已经在真机上跑通过**，证明了"不改上游源码、只在进程内打补丁"这条路可行。它做的事：

| 补丁 | 目标 | 手法 | 证据 |
|---|---|---|---|
| P1 截图缩放 | 2560×1600 PNG → base64 约 3.8MB，DashScope 返回 500/空流 | 替换 `DeviceFactory.get_screenshot`，缩到宽 540 JPEG，**保留原 width/height** | `run_agent.py:73-118` |
| P2 响应解析 | 模型把推理放 `reasoning_content`，`content` 只有 `<answer>do(...)</answer>`，上游规则 2 会把 `</answer>` 算进动作 | 替换 `phone_agent.agent.parse_action`，先去标签再切分 | `:121-131` |
| P3 追踪客户端 | 上游只取 `delta.content`，`reasoning_content` 全丢；空响应会被兜底成假 finish | 子类化 `ModelClient`，收集 reasoning + 空响应重试 2 次 | `:150-219` |
| P4 历史清洗 | assistant 消息同时含 `<think>` 与 `<answer>do(..)</answer>` 时上游稳定 500 | 折叠成 user 侧文本，或剥标签后只留动作表达式 | `:222-308` |
| P5 应用别名 | 中文 prompt 下模型输出 `app="设置"` 直接 `App not found` | `APP_PACKAGES.setdefault()` 补中文别名（Huawei 包名） | `:223-246` |

**另外三项可复用的事实**：

1. 用 `agent.step()` 自己写循环（`:366-402`），而不是 `agent.run()` —— 这是"外部可控"的最低成本实现
2. 自己补了一条假 finish 判据（`:395-398`）：`finished && _metadata=="finish" && message 为空` → 判失败
3. `confirmation_callback` / `takeover_callback` 可注入（`:330-338`），说明护栏有官方挂点

**它的局限（也就是 M2 要解决的）**：

- `DEVICE` 默认值 `6HJ4C19925002902` 是华为 SEA-AL10，不是本项目的 `c484ae7`
- 用的 adb 是雷电 34.0.4，不是项目 37.0.3（C4 风险）
- 别名表是 Huawei 包名，MIUI 上无效
- 只记录 `result.success`，**没有独立验证**——它的"成功"仍来自 upstream 的恒 `True`
- 没有超时、没有硬停止、没有结构化事件输出

---

## 8. 明确的 `unknown` 清单（未找到证据，不猜测）

| 项 | 为什么未知 |
|---|---|
| `type_text` 能否在**不装 ADB Keyboard** 的情况下靠替换 `DeviceFactory.type_text` 生效 | 代码上可行（`handler.py:158-170` 四次调用都是可替换的类方法），但**未实测**。且 `_handle_type` 仍会执行 IME 切换，必须同时屏蔽 |
| `clear_text` 的可靠替代 | 上游用 `ADB_CLEAR_TEXT` 广播，本机无接收者。替代方案（`KEYCODE_MOVE_END` + 多次 `KEYCODE_DEL`）**未实测** |
| `Wait` 动作的 `duration` 真实语义 | `handler.py:226-230` 用 `float(duration_str.replace("seconds",""))`，模型若给 `"2s"` 会 `ValueError` 退 1 秒；实际模型输出格式**未采样** |
| 模型 `gui-plus` / `autoglm-phone-9b` 对 `<think>/<answer>` 的稳定要求 | 仅 `run_agent.py` 单机单模型的观察（P2/P4），**未经多模型验证** |
| `Take_over` / `Interact` 在真实链路中是否会出现 | 两者都是空实现，模型是否真会输出 `Interact` **无样本** |
| `monkey -p <pkg>` 在本机 MIUI 上是否等价于"打开首页" | `device.py:231-245` 后不看输出。C7 已证 `am start -n .Settings` 会落子页，`monkey` 是否同样**未测** |
| 上游在 HDC/iOS 路径上的能力 | 本次不评 |

---

## 9. 本审计对 M2 的三条硬约束

1. **不要试图在工程主运行时内直接 `import phone_agent`**。`.venv` 缺 `openai` 与 `PIL`，且 `pyproject.toml` 的依赖面刻意很窄（无 openai、无 Pillow）。
2. **不要用 `main.py` 作入口**。两道硬门槛（PATH 上的 `adb`、已装 ADB Keyboard）本项目都不满足，且它没有任何可控接口。
3. **不要把 `ActionResult.success` 当结论**。13 个处理器里 12 个无条件 `True`；结论必须由我们自己的验证层产出。

---

*本报告所有结论均标注了文件与行号。凡未找到证据的项，已列入第 8 节 `unknown`，未做推断。*
