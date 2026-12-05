# system_knowledge

系统级知识：关于**设备本身**的约束，而不是某个应用的功能。

## 为什么单独放一层

应用知识（`apps/`）回答"这个 App 能做什么"；系统知识回答"这台设备允许你怎么做"。
两者必须分开，否则会出现最危险的误读：

> ❌ "设备支持 `input tap`，所以淘宝搜索已验证。"

设备能点击 ≠ 应用能跑通。M0 的 11 项 verified 全部是**设备级**能力（adb / screencap / tap / swipe / uiautomator 等），它们只能证明"动作能送达设备"，不能证明"应用对此有正确响应"。

## 当前已知的系统级约束（摘要，完整版见 `limitations.md`）

| ID | 约束 | 对应用流程的影响 | 证据 |
|---|---|---|---|
| C1 | `mWakefulness=Asleep` 时 `screencap` 返回 19838 字节近全黑图、`uiautomator dump` 返回 1129 字节空壳 XML，两者 `exit=0` | 所有"获取当前界面"步骤必须先判态，否则拿到空数据还以为成功 | `device_profile/raw/cap_locked.png` vs `cap_awake.png` |
| C2 | `exit=0` 不代表操作生效。在文本输入场景下具体表现为**参数截断**：`input text "a b"` 只得到 `a`，空格必须写 `%s` | 成功判据必须是实际文本读取或像素差，不能写返回码；含空格的输入必须转义 | `m15_evidence/I-04_space/03_post_literal.xml` vs `03_post_escaped.xml` |
| C3 | 坐标系是横屏 `2560x1600`，而 `wm size` 返回 `1600x2560` | 所有坐标必须按当前 `cur=` 计算，用 `wm size` 原值横向会溢出 960px | `dumpsys window displays`: `init=1600x2560 cur=2560x1600` |
| C4 | 项目内 adb（37.0.3）与雷电 adb（34.0.4）共用 5037 端口，启动任一方会 kill 对方 server | 无线通道会莫名掉线；恢复只需 `adb connect` | 累计 6 次（M0 3 / M1 1 / M1.5 2） |
| C6 | 空 `EditText` 的 `text` 属性返回的是 **hint 占位符**（如 `搜索…`），不是 `""` | 判"输入框是否干净"必须比 hint，不能比空串；否则把占位符当用户输入 | `m15_evidence/I-01_english/00_probe_search.xml` |
| C7 | `com.android.settings/.Settings` 在 MIUI 13 上落到**锁屏设置子页**，页面全是会改系统行为的开关 | 禁止按 Activity 名推断页面功能；输入测试固定用 `SETTINGS_SEARCH` | `m15_evidence/I-01_english/00_probe_settings.xml` |

## 设备身份

- `device_id`：`xiaomi-nabu-c484ae7`
- 该 ID 由品牌 + codename + `ro.serialno` 组成，**不包含 IP 和 transport_id**（两者都会变）。
- USB 与 Wi-Fi 两条通道读到同一 `ro.serialno`，且 `ro.boot.serialno` 一致（后者来自内核参数，可排除 adb 侧伪造）。

## 当前设备能力的分层

| 层级 | 数量 | 存在位置 | 含义 |
|---|---:|---|---|
| M0 设备级 verified | 11 | `device_profile.json#/capabilities/verified` | 动作能送达设备并有观测证据 |
| M0 设备级 unknown | 11 | `device_profile.json#/capabilities/unknown` | M0 阶段未实测 |
| M1.5 设备级 verified | 3 | `device_capabilities.json` → `adb_input_text_english` / `_numeric` / `_space` | ADB 原生文本输入已真机验证 |
| M1.5 设备级 unknown | 4 | `device_capabilities.json` → `open_auto_glm_type_text` / `input_text_chinese` / `input_text_special_characters` / `input_text_multiline` | 未验证，含中文与换行 |
| 应用级 verified | **0** | `apps/*/verification.json` | 应用工作流一律未执行 |
| 应用级 discovered | 16 | `apps/*/verification.json` | 有静态证据的功能入口 |
| 应用级 unknown | 5 | `apps/*/verification.json` | 连静态证据都没有 |

**查询时必须走分别的接口**：`get_device_capabilities()` / `get_device_capability(id)` 与 `get_capabilities(app_id)`。不要合并。

设备级能力文档：

- 手写源：`device_capabilities.json`（改这个才有效）
- 派生视图：`DEVICE_CAPABILITIES.md`（由 `tools/build_device_caps.py` 生成，勿手改）

## 关键区分：两条输入路径不能互相继承状态

| 路径 | capability_id | 机制 | 状态 |
|---|---|---|---|
| ADB 原生 | `adb_input_text_*` | `adb shell input text` → InputManager 注入按键，**不经过输入法** | 3 项 verified |
| Open-AutoGLM 封装 | `open_auto_glm_type_text` | `am broadcast -a ADB_INPUT_B64`，**唯一依赖 ADB Keyboard** | unknown（本机未装该输入法） |

设备支持 `input text` ≠ Open-AutoGLM 的 `type_text` 可用。两者的 `status` 必须独立维护。

## 系统级限制文档

设备会怎么"骗你"（`exit=0` 假成功、hint 混淆、Activity 落错页、输入法缺失等）统一记在
**`limitations.md`**。新增能力前先读它。

## 待补的系统知识（尚未采集）

- 系统级权限授予现状（`appops` / `pm list permissions`）—— 未读，避免被误认为在改设置。
- 前台通知栏、锁屏、分屏对操作的影响 —— 未测。
- 多窗口 / 分屏下 `uiautomator dump` 是否覆盖全部窗口 —— 未测。
- 中文输入的可行路径 —— 三条候选（ADB Keyboard / 点拼音键盘 / 其他）均未获批准，保持 unknown。

> 输入法状态已在 M1.5 采集完毕，见 `limitations.md#输入法相关的结构性限制`。
