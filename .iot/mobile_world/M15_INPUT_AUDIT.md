# M1.5 Phase 1：输入能力只读审计报告

| 项 | 值 |
|---|---|
| 审计对象 | Xiaomi Pad 5 / `xiaomi-nabu-c484ae7` |
| 审计时间 | 2026-12-05 10:20 ~ 10:36 (+0800) |
| 审计阶段 | M1.5 Phase 1（只读） |
| 审计性质 | **纯读操作**：未执行任何 `input`、`ime set`、`pm install`、`am start` |
| 结论 | **`input_text` 在本机当前约束下不存在任何可行路径** → M1.5 后续全部 BLOCKED |

---

## 0. 审计方法与边界

本次审计遵循任务书第四节「检查」清单与 15 条安全约束。所有设备侧命令均为只读查询（`get`/`list`/`dumpsys`/`shell input`（无参数，仅打印 usage）），**零写入**。

审计分两条独立证据链：

1. **设备侧现状链** —— 直接读设备，回答"这台机器现在有什么"。
2. **实现侧源码链** —— 读 Open-AutoGLM 源码，回答"上游打算怎么输入"。两条链缺一不可：只查设备会漏掉"上游只支持 ADB Keyboard"这个致命前提；只读源码会误判"设备上已经具备条件"。

> **审计纪律**：本报告严格区分三种陈述 —— ①「实测」（附命令与输出）、②「源码确认」（附文件与行号）、③「推断」（明确标注为推断，且不得升级为 verified）。

---

## 1. 结论摘要

| # | 检查项 | 结论 | 证据等级 |
|---|---|---|---|
| 1 | ADB 版本 | `1.0.41 / 37.0.3-16887417`，双通道在线 | 实测 |
| 2 | 设备连接状态 | USB `c484ae7` + Wi-Fi `192.168.191.2:5555` 均 `device` | 实测 |
| 3 | **设备唤醒状态** | **`mWakefulness=Asleep`、`mScreenState=OFF`** | 实测 |
| 4 | 当前默认输入法 | `com.sohu.inputmethod.sogou.xiaomi/.SogouIME`（搜狗） | 实测 |
| 5 | **是否安装 ADB Keyboard** | **未安装**（`ime list -s` 无、`pm list packages` 无） | 实测 |
| 6 | 其他可用输入法服务 | 仅 2 个：百度 `com.baidu.input_mi`、讯飞 `com.iflytek.inputmethod.miui` | 实测 |
| 7 | Open-AutoGLM 输入实现 | **仅 1 条**：`am broadcast ADB_INPUT_B64` 广播注入 | 源码确认 |
| 8 | 是否走无障碍服务 | **否**，全仓无 AccessibilityService 输入路径 | 源码确认 |
| 9 | Python 输入依赖 | `uiautomator2`/`adbutils`/`ppadb`/`airtest` **全未安装** | 实测 |

**一句话结论**：上游 Open-AutoGLM 的文本输入**完全依赖 ADB Keyboard 广播**，而 ADB Keyboard 在本机**未安装且安装被约束 2 禁止**；切默认输入法被约束 3 禁止。因此 `input_text` 的任何一次真机执行都**必然违反安全约束**。中文输入（I-03）在当前环境下**无路径**。

---

## 2. 分项审计

### 2.1 ADB 环境

```
$ adb version
Android Debug Bridge version 1.0.41
Version 37.0.3-16887417
```

- 使用项目内固定路径 `.iot/android/platform-tools/adb.exe`，未使用 PATH。
- 已知隐患 **C4**（双 ADB server 互顶）：雷电 `D:\leidian\LDPlayer9\adb.exe`（`34.0.4`）与本项目 adb 共用 5037 端口。M0~M1.5 累计已发生 **5 次** 无线通道掉线。
- 本次审计未触发 C4（全程只用项目内 adb，且仅 `-s c484ae7` 单目标）。

### 2.2 设备连接状态

```
$ adb devices
List of devices attached
c484ae7                device product:nabu model:21051182C device:nabu transport_id:1
192.168.191.2:5555     device product:nabu model:21051182C device:nabu transport_id:2
```

双通道同源（M0 已证 `ro.serialno == ro.boot.serialno == c484ae7`），device_id 稳定为 `xiaomi-nabu-c484ae7`。

### 2.3 设备唤醒状态 —— **硬阻断**

```
$ adb -s c484ae7 shell "dumpsys power | grep -E 'mWakefulness=|mScreenState='"
mWakefulness=Asleep
mScreenState=OFF
```

任务书第十四节明确：
> 「如果设备当前处于 Asleep，立即停止测试计划中的实际操作，不得自动唤醒。」

约束 12：
> 「不擅自唤醒休眠设备。」

**⇒ M1.5 所有真机交互在此处即被阻断，与输入能力本身无关。** 即使后续批准了测试计划，若设备仍为 Asleep，仍不得执行。

同时，依据已知陷阱 **C1**：Asleep 态下 `screencap` 返回 ~19838 B 黑图、`uiautomator dump` 返回 ~1129 B 空壳，**且两者 exit code 均为 0**。这意味着休眠态下"截图无变化"**不能**作为操作失败的证据，反之"exit=0"也不能作为成功的证据 —— 休眠态的一切 Observe 证据链均无效。

### 2.4 输入法现状

```
$ adb -s c484ae7 shell "settings get secure default_input_method"
com.sohu.inputmethod.sogou.xiaomi/.SogouIME

$ adb -s c484ae7 shell "settings get secure enabled_input_methods"
com.baidu.input_mi/.ImeService:com.iflytek.inputmethod.miui/.FlyIME:com.sohu.inputmethod.sogou.xiaomi/.SogouIME

$ adb -s c484ae7 shell "ime list -s"
com.baidu.input_mi/.ImeService
com.iflytek.inputmethod.miui/.FlyIME
com.sohu.inputmethod.sogou.xiaomi/.SogouIME

$ adb -s c484ae7 shell "dumpsys input_method"   (关键字段)
mCurMethodId=com.sohu.inputmethod.sogou.xiaomi/.SogouIME
mHaveConnection=true  mBoundToMethod=true  mVisibleBound=true
mShowRequested=false  mInputShown=false    mIsInputViewShown=true
```

结论：设备**只有 3 个输入法，全部为中文拼音类**，且默认搜狗 IME 已连接、绑定正常、但**软键盘未弹出**（`mInputShown=false`）。这符合"无焦点输入框"的休眠态特征。

> 注意：`mIsInputViewShown=true` 与 `mInputShown=false` 并不矛盾 —— 前者指输入法视图容器已就绪，后者指当前无输入框请求显示。不能据 `mIsInputViewShown=true` 推断"键盘已弹出"。

### 2.5 ADB Keyboard 安装情况 —— **硬阻断**

```
$ adb -s c484ae7 shell "ime list -s" | grep -i adbkeyboard
(无输出)

$ adb -s c484ae7 shell "pm list packages | grep -i adb"
(无输出，exit=1)
```

双重确认：**ADB Keyboard 的 IME 服务未注册，APK 包本身也不存在**。

对比上游要求：

```
.ua/vendor/Open-AutoGLM/main.py:206
    if "com.android.adbkeyboard/.AdbIME" in ime_list:
        print("✅ OK")
    else:
        print("❌ FAILED")
        print("   Error: ADB Keyboard is not installed on the device.")
```

即：**上游 `main.py` 的启动自检在本机必然 FAILED**。

### 2.6 Open-AutoGLM 输入实现 —— 源码级确认

#### 2.6.1 唯一的输入实现在 `phone_agent/adb/input.py`

```python
# phone_agent/adb/input.py:8-37
def type_text(text: str, device_id: str | None = None) -> None:
    """
    Type text into the currently focused input field using ADB Keyboard.
    Note: Requires ADB Keyboard to be installed on the device.
    """
    adb_prefix = _get_adb_prefix(device_id)
    encoded_text = base64.b64encode(text.encode("utf-8")).decode("utf-8")
    subprocess.run(
        adb_prefix + ["shell", "am", "broadcast",
                      "-a", "ADB_INPUT_B64", "--es", "msg", encoded_text],
        capture_output=True, text=True,
    )
```

**该函数体内没有 except、没有兜底分支、没有返回值**。它把一个广播甩给系统，完全不检查结果 —— 这正是已知陷阱 **C2**（exit=0 ≠ 生效）的上游根源。

#### 2.6.2 上层调用链

```
phone_agent/actions/handler.py:150  _handle_type()
    → device_factory.detect_and_set_adb_keyboard()   # 切换默认输入法
    → device_factory.clear_text()                    # ADB_CLEAR_TEXT 广播
    → device_factory.type_text()                     # ADB_INPUT_B64 广播
    → device_factory.restore_keyboard()              # 恢复原输入法
```

`detect_and_set_adb_keyboard` 的实现（`input.py:56-87`）：

```python
if "com.android.adbkeyboard/.AdbIME" not in current_ime:
    subprocess.run(adb_prefix + ["shell", "ime", "set",
                                 "com.android.adbkeyboard/.AdbIME"], ...)
```

**关键含义**：`_handle_type` 是**无条件**切换默认输入法的。它不判断 ADB Keyboard 是否安装 —— 若未安装，`ime set` 会失败（`Error: Unknown id`），但 `subprocess.run` 不检查 returncode，流程继续往下走到 `type_text` 广播，广播无人接收，**静默无效果**。

**⇒ 若跑上游 `_handle_type`，会同时触犯约束 2（需装 ADB Keyboard）与约束 3（改默认输入法），且失败是静默的。**

#### 2.6.3 确认不存在无障碍 / 其他注入路径

已核查：

- `phone_agent/adb/` 下仅 `connection.py`、`device.py`、`input.py`、`screenshot.py` —— `device.py` 的函数清单只有 `get_current_app/tap/double_tap/long_press/swipe/back/home/launch_app`，**无文本输入**。
- `phone_agent/actions/handler.py` 中所有 `input` 关键字命中，除 `_handle_type` 外仅有 `input keyevent`（按键码）与 `input()`（Python 控制台读入，非设备输入）。
- 全仓 `grep -rn "AccessibilityService\|accessibility"` 无设备输入实现（仅 iOS/HDC 侧无关引用）。
- `phone_agent/hdc/input.py:94-117` 是鸿蒙占位实现，注释明写 `HarmonyOS may not support ADB Keyboard`，与本机 Android 无关。

**⇒ 上游对 Android 的文本输入只有一条路：ADB Keyboard 广播。没有第二条。**

#### 2.6.4 文档与提示词侧的印证

- `README.md:960`：**「不要跳过 ADB Keyboard：没有它，中文输入会失败」**
- `README.md:950` 故障表：`中文输入变成乱码或无输入 | ADB Keyboard 未启用`
- `config/prompts_zh.py:31`：要求模型"查看屏幕底部是否显示 'ADB Keyboard {ON}'"

上游自己承认：**ADB Keyboard 是中文输入的唯一支柱**。

### 2.7 Python 环境依赖

```
$ python -V
Python 3.13.14

$ 逐模块 find_spec 探测
uiautomator2       -> not installed
adbutils           -> not installed
pyadb              -> not installed
pure_python_adb    -> not installed
ppadb              -> not installed
airtest            -> not installed
```

**⇒ 不存在通过第三方库走 UIAutomator2 / 无障碍 / 设备端 agent 的替代输入路径。**

---

## 3. 输入路径可行性矩阵（审计结论）

四种可能的输入方式，逐条对照安全约束：

| 方式 | 实现机理 | 是否装 APK | 是否改默认 IME | 中文支持 | 约束判定 |
|---|---|---|---|---|---|
| **A. `adb shell input text`** | 系统 `InputManager` 直接注入 key event，走 `KeyCharacterMap.VIRTUAL_KEYBOARD` 键位映射 | 否 | **否** | **理论不支持**（非 ASCII 无键位可映射） | ✅ **不违反约束 2/3**，但需批准做真机交互 |
| **B. `am broadcast ADB_INPUT_B64`** | ADB Keyboard 应用注册的 BroadcastReceiver 收到 base64 后经 `InputConnection.commitText` 写入 | **是（需装）** | 是（需 `ime set`） | 支持（UTF-8 base64） | ❌ 违反约束 2 + 3 |
| **C. 系统输入法 UI 点击** | 截图/dump 出搜狗键盘布局后逐个 tap 键位，靠拼音候选组词 | 否 | **否**（仍是搜狗） | 理论支持（拼音组合） | ⚠️ 不直接违反 2/3，但属高频真实应用交互，**必须批准**；且极脆弱 |
| **D. 上游 `type_text()` 封装** | = B 的封装，且**无条件** `ime set` | **是** | **是** | 依赖 B | ❌ 违反约束 2 + 3 |

### 3.1 方式 A 的中文限制 —— 必须如实标注

`input text` 的实现机制（Android 11 / API 30）：

```
InputShellCommand.inputText() → KeyCharacterMap.load(VIRTUAL_KEYBOARD)
                             → kmap.getEvents(text.toCharArray())
                             → 无法映射的字符 → events 为 null → 注入失败
```

虚拟键盘 charmap 只覆盖 ASCII 可打印字符。**推断**（非实测）：中文、emoji、部分全角符号无法注入。

> ⚠️ 依据任务书纪律，**此为推断，状态必须保持 `unknown`，不得写成 `unsupported` 或 `failed`** —— 状态词表要求 `unsupported`/`failed` 也必须由实测支撑。只有在获得批准并真机执行 I-03 后，才能落定结论。

### 3.2 关键澄清：方式 A 不改输入法

这一点很重要，也是唯一的技术突破口：`adb shell input text` 走的是 **InputManager 事件注入**，**不读取、不切换、不影响** `default_input_method`。因此：

- 不违反约束 3（"不修改系统默认输入法"）。
- 不违反约束 2（"不安装 ADB Keyboard 或其他 APK"）。
- 但它**只能解决 I-01/I-02**（英文、数字），**解决不了 I-03**（中文）。

**⇒ 中文输入（I-03）在「不装 APK + 不改 IME」双约束下，唯一剩余路径是方式 C（点搜狗键盘）。而方式 C 需要打开真实应用、点真实输入框、多次 tap 键盘 —— 属最高风险档，必须单独批准。**

---

## 4. 关键发现

### F1 —— 上游的自检在本机必然失败（严重）

`main.py:194-206` 的启动自检第 3 项检查 `ime list -s` 是否含 `com.android.adbkeyboard/.AdbIME`。本机不含 → 自检 FAILED → `main.py` 正常入口直接拒绝启动。

这解释了为什么仓库里存在 `run_agent.py`，其文档字符串第一行写着：

> 「真机运行 Open-AutoGLM：**绕过 main.py 的 ADB Keyboard 检查**，逐步记录。」

即：**绕过自检不是优化，是这台设备的必需品**。但绕过自检只解决了"能不能启动"，没解决"输入能不能生效"—— 输入仍然会静默失败。

### F2 —— 静默失败是结构性的，不是偶发（严重）

`type_text()`、`clear_text()`、`detect_and_set_adb_keyboard()` 三处 `subprocess.run` **全部丢弃了 returncode**，且不检查 stdout/stderr。没有 ADB Keyboard 时：

- `ime set` → 返回 `Error: Unknown id: com.android.adbkeyboard/.AdbIME`，被忽略
- `am broadcast -a ADB_INPUT_B64` → 返回 `Broadcast completed: result=0`（无接收者也是 result=0），被忽略
- `_handle_type` → 返回 `ActionResult(True, ...)` **永远报告成功**

**⇒ 这是 C2 陷阱的代码级根源。任何基于 Open-AutoGLM `ActionResult` 判定输入成功的证据链，全部无效。**

### F3 —— 中文输入的三重阻塞（严重）

同时满足以下三条才能输入中文，本机三条全不满足：

1. 需 ADB Keyboard 已安装 → **未安装**
2. 需 ADB Keyboard 已启用（在 `enabled_input_methods` 里）→ **不在**
3. 需允许 `ime set` 切换 → **被约束 3 禁止**

### F4 —— 设备休眠使一切 Observe 证据链失效（阻断）

Asleep 态下 C1 生效：截图 19838 B 黑图、dump 1129 B 空壳，**exit 全为 0**。此时任何"输入后截图比对"都会得到"0.000% 变化"的假阴性，或"看到黑图"的假阳性。

**⇒ 必须设备先处于 Awake 才能进入 Phase 5，而唤醒本身被约束 12 禁止 → 需用户手动唤醒并告知。**

### F5 —— 三条约束形成死锁（结构性）

- 约束 2 禁止装 ADB Keyboard
- 约束 3 禁止改输入法
- 上游唯一输入路径要求同时做这两件事

**⇒ 在不解除任一约束的前提下，`input_text` 的中文能力为 `unknown`（且不可达），英文/数字能力仅剩方式 A。**

---

## 5. 对 M1.5 的阻断判定

依据任务书「如果用户没有批准真机测试，只交付审计报告和测试计划，其他项目标记 BLOCKED，不得擅自执行。」

| 交付项 | 状态 | 阻断原因 |
|---|---|---|
| 1. `M15_INPUT_AUDIT.md` | ✅ 本文件 | — |
| 2. `M15_TEST_PLAN.md` | ✅ 同批交付 | — |
| 3. `M15_EXECUTION_REPORT.md` | ⛔ **BLOCKED** | 未批准 + 设备 Asleep（约束 12/15） |
| 4. I-01~I-06 输入验证 | ⛔ **BLOCKED** | 同上；I-03 另有 F3 结构性阻断 |
| 5. `browser.open_url` 验证 | ⛔ **BLOCKED** | 未批准 |
| 6. `wechat.search_contact` 验证 | ⛔ **BLOCKED** | 未批准 |
| 7. `taobao.search_product` 验证 | ⛔ **BLOCKED** | 未批准 |
| 8. 能力矩阵更新 | ⛔ **BLOCKED** | 无真机证据，knowledge 保持 `unknown`，**不修改** |
| 9. App Knowledge 更新 | ⛔ **BLOCKED** | 同上，**不修改** |

**verified 计数维持不变：能力 0/21、流程 0/6。** 不因本次审计而变动 —— 审计只读源码与设备状态，未产生任何"操作成功"证据。

---

## 6. 证据附录

### 6.1 设备侧命令原文（全部只读）

```bash
adb version                                   # 1.0.41 / 37.0.3-16887417
adb devices                                   # c484ae7 + 192.168.191.2:5555 均 device
adb -s c484ae7 shell "dumpsys power | grep -E 'mWakefulness=|mScreenState='"
                                              # mWakefulness=Asleep / mScreenState=OFF
adb -s c484ae7 shell "settings get secure default_input_method"
                                              # com.sohu.inputmethod.sogou.xiaomi/.SogouIME
adb -s c484ae7 shell "settings get secure enabled_input_methods"
                                              # baidu : iflytek : sogou
adb -s c484ae7 shell "ime list -s"             # 3 个，无 adbkeyboard
adb -s c484ae7 shell "pm list packages | grep -i adb"   # 无输出 exit=1
adb -s c484ae7 shell "input"                   # 打印 usage，未执行任何注入
```

`input` usage 原文（含 `text <string>` 行）已完整记录，确认 `input text` 子命令存在且可用。

### 6.2 源码侧证据索引

| 文件 | 行号 | 内容 |
|---|---|---|
| `phone_agent/adb/input.py` | 8-37 | `type_text()` — `ADB_INPUT_B64` 广播，无 returncode 检查 |
| `phone_agent/adb/input.py` | 40-53 | `clear_text()` — `ADB_CLEAR_TEXT` 广播 |
| `phone_agent/adb/input.py` | 56-87 | `detect_and_set_adb_keyboard()` — 无条件 `ime set` |
| `phone_agent/adb/input.py` | 90-102 | `restore_keyboard()` — `ime set <原 IME>` |
| `phone_agent/adb/device.py` | — | 8 个函数，**无文本输入** |
| `phone_agent/actions/handler.py` | 150-172 | `_handle_type()` — 四步串联，恒返回 `ActionResult(True)` |
| `phone_agent/device_factory.py` | 108-121 | `type_text/clear_text/detect/set/restore` 转发 |
| `phone_agent/adb/__init__.py` | 24-31 | 导出 `type_text` 等 4 个输入函数 |
| `main.py` | 194-220 | ADB Keyboard 自检，本机必然 FAILED |
| `README.md` | 950, 960 | 上游自述"没有它中文输入会失败" |

### 6.3 未执行清单（合规声明）

本次审计**未**执行以下任何一项：

- ❌ 未 `adb shell input text` / `keyevent` / `tap` / `swipe`
- ❌ 未 `ime set` / `ime enable` / `settings put`
- ❌ 未 `pm install` / `adb install` / `adb push`
- ❌ 未 `am start` / 启动任何应用
- ❌ 未唤醒设备（`input keyevent KEYCODE_WAKEUP` 未执行）
- ❌ 未截取新截图（避免休眠态 19838 B 黑图污染证据库）
- ❌ 未修改 `mobile_world/` 下任何 knowledge / registry 文件

---

## 7. 需要用户决策的三个问题

1. **是否批准方式 A（`adb shell input text`）** —— 这是唯一不违反约束 2/3 的路径，可覆盖 I-01（英文）、I-02（数字）、I-04（ASCII 特殊字符）的最可能部分，但**无法覆盖 I-03（中文）**。
2. **中文输入是否解除约束** —— 三选一：
   - (a) 批准安装 ADB Keyboard（解除约束 2，接受"临时启用 ADB Keyboard 后恢复搜狗"的操作模式）
   - (b) 批准方式 C（点搜狗键盘 UI），不改 IME 不装 APK，但需大量 tap 且脆弱
   - (c) 接受 I-03 永久标记为 `unknown` / 不纳入 M1.5 验证范围
3. **谁负责唤醒设备** —— 约束 12 禁止我唤醒。需要用户手动亮屏解锁后告知，或在批准文件中明确授权一次 `KEYCODE_WAKEUP`。

---

*本报告为 M1.5 Phase 1 唯一产物之一。同批交付 `M15_TEST_PLAN.md`。执行阶段全部 BLOCKED，等待批准。*
