# Mobile M1 第一阶段实施报告：三个写操作 + 真实屏幕验证

> 基线：`94d513a`（M0 只读）→ 本次实现 tap / back / home，并在真机 SEA-AL10 上完成 6 步验收。
> **Fake 测试与真机测试分开报告**，第 5 节是离线结果，第 6 节是真机结果，两者不互相引用作为证据。

---

## 1. 结论

| 项 | 结果 |
|---|---|
| 三个动作 | `mobile_tap(x,y)` / `mobile_press_key(back)` / `mobile_press_key(home)`，无 swipe / input / launch |
| 真机验收 6 步 | **全部通过**（点设置 → 确认打开 → 返回 → 确认回桌面 → 断连返回 UNREACHABLE） |
| Agent 自然语言版 | 通过：8 步、5 次工具调用，模型自己从 bounds 算出 (666,1816) |
| 测试 | 新增 36 例（共 82 个 mobile 用例）；全量 **338 例，0 失败 0 错误 4 跳过** |
| 静态检查 | ruff 全过；mypy strict 81 文件无问题 |
| Runtime / config | **零改动**（比设计审查预估的还少：连 config 都不用动） |
| 三个决策 | D1=方案 A、D2=不加 `tap(index)`、D3=ALLOW 验收且 READONLY 实测拦截 |

---

## 2. 文件清单

### 新增

| 文件 | 行数 | 作用 |
|---|---|---|
| `worlds/mobile/verify.py` | 237 | 判定树（纯函数）：`verify_tap` / `verify_home` / `verify_back` / `hit_test` / `node_fingerprint` |
| `tests/test_mobile_verify.py` | 182 | 16 例纯函数测试，覆盖全部 6 种 verdict |
| `scripts/mobile_m1_accept.py` | 131 | 真机 6 步验收脚本（不经过 Agent，坐标现算） |

### 修改（+685 / -24，删除全部来自列表与导入重构，没有删功能）

| 文件 | 改动 |
|---|---|
| `worlds/mobile/caps.py` | `MobileStore` 加 `tap` / `press_key` / `home_component`；新增 `TapArgs` / `KeyArgs` / `_check_bounds` / `_action_outcome`；两个 `ToolDefinition`（`WRITE`） |
| `worlds/mobile/adb.py` | `tap` / `press_key` / `home_component` / `_settle` / `_parse_component`；`_KEYCODES = {back:4, home:3}` |
| `worlds/mobile/model.py` | `Verification`（7 种证据）、`KeyName`、`ActionSnapshot` |
| `worlds/mobile/fake.py` | 两屏切换（桌面/设置）、点击跳转表、返回栈、按键处理 |
| `tests/test_mobile_caps.py` | +13 例 |
| `tests/test_mobile_adb.py` | +5 例（argv 精确匹配、按键映射、桌面包名解析） |
| `tests/test_mobile_wiring.py` | +2 例（READONLY 拦截写、放行读） |

`Agent Core` / `Home World` / `MqttHomeStore` / `Runtime` / `config.py` / MQTT 契约：**一行未改**。

---

## 3. 验证模型（D1 的落地）

`ActionStatus` 仍是那五态（没加第 6 态），新增的是**证据维度** `verification`：

| verification | status | 含义 | detail 措辞（实际输出） |
|---|---|---|---|
| `confirmed` | SUCCEEDED | 命中可点控件 + 界面变化 | 「命中可点控件「设置」，前台切换到 com.android.settings/.HWSettings」 |
| `reached` | SUCCEEDED | 明确到达目标（前台是桌面） | 「前台已是桌面（com.huawei.android.launcher）」 |
| `already_satisfied` | SUCCEEDED | 动作前就在目标状态 | 「动作前就在桌面，界面无变化符合预期」 |
| `inert_target` | SUCCEEDED | 点在空白处，未变化符合预期 | 「该位置没有可交互控件，界面未变化与预期一致（点空白本来就是 no-op）」 |
| `no_effect` | **MISMATCH** | **观察到明确不符合预期**：命中控件却没反应 | 「命中可点控件「相册」，但界面没有任何变化（控件无响应，或变化是瞬时的 Toast/涟漪）。重发同样的点击不会有用」 |
| `unexpected_screen` | **MISMATCH** | 界面变了但不是期望的 | 「按了 home，但前台是 X，不是桌面」 |
| `insufficient` | **MISMATCH** | **命令已执行，但无法确认效果** | 「命令已执行，但**无法确认效果**：界面没有变化，而动作前的前台不是桌面。可能 home 被应用拦截…」 |

`no_effect` 与 `insufficient` 都报 `MISMATCH`，但 `verification` 与措辞完全不同，
且 `insufficient` 的文案里**不出现"失败"二字**——这正是 D1 要求的区分。

### 判定树（要点）

- **tap 不只看"界面变了没有"**：先算点击点落在哪个可点控件上（取面积最小的，即最内层），
  命中控件 + 有变化 = 成功；命中控件 + 无变化 = **明确异常**；点空白 + 无变化 = **合法的 no-op**。
- **home 有可命名的目标**：桌面包名由 `cmd package resolve-activity … CATEGORY_HOME` 现问系统，
  不硬编码；`reached` / `already_satisfied` / `unexpected_screen` / `insufficient` 四选一。
- **back 没有可命名的目标**：只能靠"界面是否变化"，本来就在桌面时属于 `already_satisfied`。

---

## 4. 安全约束落地

| 约束 | 落地 |
|---|---|
| 继续用 `create_subprocess_exec`，禁 `shell=True` | 全项目 `grep shell=True` = 0 命中 |
| 命令由 Adapter 固定构造 | `["shell","input","tap", str(int(x)), str(int(y))]`、`["shell","input","keyevent", code]`；测试断言 argv 精确等于这些字面量 |
| 不允许 LLM 传任意命令 | `TapArgs.x: int`（`"540; reboot"` 在参数层 422）；`KeyArgs.key: Literal["back","home"]`，`_KEYCODES` 查表，未知键名**在打 adb 之前**就被拒 |
| 坐标必须校验边界 | 三层：`int` → `ge=0/le=20000` → 与 `wm size` 比对（越界 → `FAILED` 并回写真实分辨率） |
| 不绕过 Policy | 两个工具标 `WRITE`；**实测** READONLY 下 `mobile_tap` 返回 `TOOL_DENIED`，`mobile_observe` 照常放行 |
| 不改 Home World | 未触碰 `worlds/home/**` |
| 不改 MobileStore 的现场观察语义 | `observe()` 仍是 async 现场抓；写操作只加 `tap`/`press_key`，不引入缓存 |

---

## 5. Fake 测试结果（离线，**不是真机**）

```bash
pytest tests/test_mobile_verify.py tests/test_mobile_caps.py tests/test_mobile_adb.py \
       tests/test_mobile_dump.py tests/test_mobile_wiring.py
→ 82 例，0 失败 0 错误
```

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `test_mobile_verify.py` | 16 | 六种 verdict、最内层命中、指纹忽略 index、点空白有/无变化 |
| `test_mobile_caps.py` | 25 | 点设置→confirmed、点"相册"→no_effect、点空白→inert_target、越界→FAILED、home/back 四种分支、断连→UNREACHABLE、超时→TIMEOUT、`"540; reboot"`→参数错误 |
| `test_mobile_adb.py` | 21 | argv 字面量匹配、键码 4/3、未知键不打 adb、桌面包名解析与缓存、authorizing 竞态 |
| `test_mobile_wiring.py` | 10 | 装配、READONLY 拦截写、放行读 |
| `test_mobile_dump.py` | 10 | （M0 既有） |

全量回归：**338 例，0 失败 0 错误 4 跳过**（既有 live 用例）。

---

## 6. 真机测试记录（SEA-AL10 / Android 10 / 1080×2340 / USB）

### 6.1 脚本版：`scripts/mobile_m1_accept.py`（原始输出）

```text
== 1. 观察当前屏幕 ==
前台=com.huawei.android.launcher/com.huawei.android.launcher.unihome.UniHomeLauncher 节点=39
目标「设置」bounds=(540, 1668, 792, 1964) → 中心 (666, 1816)
  截图： .ua/attachments/shot-f30c69c9fb5f34fe.png

== 2. 点击 ==
mobile_tap：status=succeeded verification=confirmed foreground=com.android.settings/com.android.settings.HWSettings
    命中可点控件「设置」，前台切换到 com.android.settings/com.android.settings.HWSettings

== 3. 重新观察（确认真打开了） ==
前台=com.android.settings/com.android.settings.HWSettings

== 4. 返回 ==
mobile_press_key(back)：status=succeeded verification=confirmed foreground=com.huawei.android.launcher/...

== 5. 再观察 ==
前台=com.huawei.android.launcher/com.huawei.android.launcher.unihome.UniHomeLauncher

== 结论 ==
点击后界面变化: True | 返回后界面: com.huawei...UniHomeLauncher | 桌面包: com.huawei.android.launcher
```

截图证据（`.ua/attachments/`，gitignore 内）：`shot-f30c69c9fb5f34fe.png`（点击前桌面）、
点击后与返回后各一张。

### 6.2 Agent 版：自然语言「找到设置并点开，然后按一次返回」

```text
A: reason = completed steps = 8
A: call = mobile_device_info {}
A: call = mobile_observe {}
A: call = mobile_press_key {'key': 'home'}      → succeeded / already_satisfied
A: call = mobile_observe {}
A: call = mobile_tap {'x': 666, 'y': 1816}      → succeeded / confirmed
A: call = mobile_observe {}
A: call = mobile_press_key {'key': 'back'}      → succeeded / confirmed
A: call = mobile_observe {}

A: 回答 = …「设置」图标在 (540,1668)-(792,1964)，取中心点 (666,1816) 点击。
          设置首页已确认打开（标题「设置」+ 设置项列表）。现在按一次返回。完成了，流程验证通过。
```

回合结束后独立复核：前台 = `com.huawei.android.launcher/...UniHomeLauncher`，与模型结论一致。

### 6.3 断连 → UNREACHABLE

用真实 adb + 不存在的 serial（等价于"设备不在列表"这个拔线后的首个可观测状态）：

```text
mobile_tap         is_error=True status=unreachable
    mobile:R5CT30NOTHERE：没有找到 serial=R5CT30NOTHERE 的设备（当前已连接的：6HJ4C19925002902）…
mobile_press_key   is_error=True status=unreachable
```

---

## 7. 未验证项（如实列出）

1. **物理拔线**没有做（手机是你的，我没有让你拔线）。覆盖到的是 `absent` / `unauthorized` /
   `authorizing` 三种真实状态，它们都会返回 `UNREACHABLE`；"已连接时突然消失"走的是同一条 `_probe` 路径。
2. **swipe / input_text / launch_app**：本批明确不做。
3. **多分辨率/多厂商**：只在这台 1080×2340 的 EMUI 10 上验证；坐标是像素，换设备靠 `wm size` 换算。
4. **横屏**：未验证。快照里的 `rotation` 已记录，但点击坐标未做旋转换算。
5. **`tap` 点到动画中间**：`_settle` 是"连续两次前台相同"就返回，极端情况下仍可能抓到中间态。

---

## 8. 实施中发现并修掉的两个 Bug

1. **`home` 的验证永远判"无法确认"**：`home_component()` 返回 `pkg/.Act`，而 `verify_home`
   比较的是**包名**，两者永不相等。被 `test_press_home_when_already_home_is_already_satisfied`
   在离线阶段拦下（真机上会表现为"按 home 永远 insufficient"）。修法：capability 层先切出包名再比对。
2. **测试脚手架的并发竞态**：假 adb 用"计数器文件"记录调用次数，而 `device_info` 会并发发 5 条命令，
   读写同一文件导致空读 `int('')` 崩溃。改成"标志文件存在即已发生"（幂等），并连跑 3 次确认稳定。
   —— 这是测试代码的问题，不是产品代码；但它伪装成了 `adb shell getprop 失败`，值得记一笔。

---

## 9. 已知限制

- **一次 tap 约 3~4 秒**：前后各抓一次完整快照（`uiautomator dump` 在这台机器上约 1~1.5s）
  加 settle。工具描述里已写明"先 observe 再点"，模型不会以为点了立刻就好。
- **坐标由模型算**：本次验收模型算对了（666,1816）。按 D2 未加 `tap(index)`——若后续出现点歪，
  再作为 M1.1 加，不动架构。
- **deep back stack**：第一次验收时 Settings 的返回栈里还有「开发人员选项」，
  一次 back 落到的是设置子页而不是桌面。**这是正确行为**（界面确实变了，判 confirmed），
  但也说明"返回一次就回桌面"不是普遍成立的假设。

---

## 10. 复现

```bash
# 真机验收（不经过 Agent）
UA_MOBILE_SERIAL=6HJ4C19925002902 \
UA_MOBILE_ADB_PATH=E:/industry-agent/.iot/android/platform-tools/adb.exe \
UA_MOBILE_TIMEOUT=15 \
.venv/Scripts/python.exe scripts/mobile_m1_accept.py
```

---

## 11. Git

一次提交：`verify.py` + 两个写工具 + 固定 argv + 假手机换屏 + 36 个新用例 +
验收脚本 + 本文档 + DECISIONS/CHANGELOG/README 更新。
`.iot/`（platform-tools）、`.ua/`（截图与实验脚本）均在 `.gitignore` 内，未进提交。
