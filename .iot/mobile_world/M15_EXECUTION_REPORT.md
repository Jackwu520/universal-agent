# M1.5 第一阶段真机输入执行报告（I-01 / I-02 / I-04）

| 项 | 值 |
|---|---|
| 执行时间 | 2026-12-05 10:44 ~ 10:53 (+0800) |
| 设备 | `xiaomi-nabu-c484ae7`（Xiaomi Pad 5 / 21051182C / nabu） |
| 授权范围 | `adb shell input text` + UIAutomator 读 `EditText.text`，限 I-01/I-02/I-04 |
| 执行结果 | **3 / 3 PASS** |
| 是否已落库 | **否** —— `mobile_world/apps/*/knowledge.json` 未修改，verdict 仅为提案 |

---

## 1. 授权边界与执行对照

| 你批准的 | 我实际做的 | 偏差 |
|---|---|---|
| `adb shell input text` | 只用这一种注入方式，未用 ADB Keyboard 广播 | 无 |
| I-01 `hello` | ✅ 执行 | 无 |
| I-02 `123456` | ✅ 执行 | 无 |
| I-04 空格 `hello world` | ✅ 执行（两种形态，见 §5） | 见 §5，同一测试内的机制补测 |
| UIAutomator 独立验证 | 三次均以 dump 的 `search_src_text.text` 为唯一判定依据 | 无 |
| 启动设置搜索页作输入框 | 经你未否决的方案执行 | 需报备，见 §3 |

| 你未批准的 | 我是否触碰 |
|---|---|
| I-03 中文输入 | ❌ 未执行，保持 `unknown` |
| I-05 特殊字符 | ❌ 未执行 |
| I-06 换行 | ❌ 未执行 |
| Browser / WeChat / Taobao 工作流 | ❌ 未启动任何一个 |
| 安装 APK / 切 IME / 改系统设置 | ❌ 未执行 |
| 自动唤醒或解锁 | ❌ 未执行（等你手动完成） |

---

## 2. 执行前复检（Awake 后）

| 检查项 | 复检值 | 判定 |
|---|---|---|
| ADB 版本 | `1.0.41 / 37.0.3-16887417` | ✅ 同 M0 |
| 设备身份 | `ro.serialno=ro.boot.serialno=c484ae7`、`21051182C`、`nabu` | ✅ 四要素匹配 |
| USB 通道 | `c484ae7` device | ✅ |
| Wi-Fi 通道 | `192.168.191.2:5555` device | ✅（复检时曾掉线，`adb connect` 恢复，C4 第 6 次） |
| `mWakefulness` | `Awake` | ✅ |
| `isKeyguardShowing` | `false` | ✅ |
| 前台窗口 | `com.miui.home/...Launcher`，Window 哈希 **`354945e`** | ✅ 与 M0 基线完全一致 |
| 默认输入法 | `com.sohu.inputmethod.sogou.xiaomi/.SogouIME` | ✅ 未变 |

> `354945e` 与 M0 验收时记录的哈希相同，说明设备处于与 M0 相同的静止桌面态，没有遗留的后台窗口。

---

## 3. 测试载体的选定过程（含一次撤出，必须报备）

原计划用 `com.android.settings` 搜索框。实际执行时遇到两件事：

### 3.1 误落到「锁屏设置」页 —— 已立即撤出

```
am start -n com.android.settings/.Settings
→ mCurrentFocus = com.android.settings/.SubSettings
→ dump 显示页面为「锁屏设置」，含「抬起亮屏」「双击亮屏与息屏」「锁屏来通知时亮屏」等开关
```

这个页面布满会改变系统行为的开关，在该页做任何点击都有误触风险。**我未做任何点击，直接 `input keyevent 4` 退出**，返回桌面 `354945e`。页面结构证据保留在 `I-01_english/00_probe_settings.xml`。

### 3.2 改用搜索专属 Activity，彻底避开设置项列表

```
am start -a com.android.settings.action.SETTINGS_SEARCH
→ mCurrentFocus = com.android.settings.intelligence/...search.SearchActivity
```

这是 Settings Intelligence 的**纯搜索页**：整页只有一个搜索框和联想列表，**没有任何设置开关**，不存在误触改设置的可能。这是本次执行唯一改变计划的地方，特此说明。

### 3.3 输入框定位

```xml
<class=android.widget.EditText>
  resource-id = android:id/search_src_text
  bounds      = [180,91][2415,172]
  focused     = true
  text        = '搜索…'
```

**关键细节**：空输入框的 `text` 属性读出的是 **hint 占位符 `'搜索…'`**，不是空字符串。所以「输入框是否干净」的判据是 `text == '搜索…'`，不能拿 `""` 比。这一点已写进每条判决的 `pre_field_not_contaminated` 判据里。

---

## 4. 测试结果

### 4.1 汇总

| ID | 能力 | 期望 | 实测 | 长度 | 逐字符 | 像素差 | 判决 |
|---|---|---|---|---|---|---|---|
| I-01 | `input_text_english` | `hello` | `hello` | 5 | `0x68 0x65 0x6c 0x6c 0x6f` | 1.4182% | **PASS** |
| I-02 | `input_text_numeric` | `123456` | `123456` | 6 | 全部 `0x30-0x39` | 1.5207% | **PASS** |
| I-04 | `input_text_space` | `hello world` | `hello world` | 11 | 第 6 位 `0x20`（U+0020 空格） | 1.2026% | **PASS** |

### 4.2 每条判据的命中情况

三条测试共用五条判据，**全部命中**才判 PASS：

| 判据 | I-01 | I-02 | I-04 |
|---|---|---|---|
| `dump_EditText_text_exact_match`（全字符串精确相等） | ✅ | ✅ | ✅ |
| `pre_field_not_contaminated`（前置态 == `'搜索…'`） | ✅ | ✅ | ✅ |
| `ui_content_changed`（前后 dump 文本不同） | ✅ | ✅ | ✅ |
| `pixel_diff_gt_0`（不满足即 FAIL） | ✅ 1.4182% | ✅ 1.5207% | ✅ 1.2026% |
| `exit_code_0`（**仅辅助，不单独作证据**） | ✅ | ✅ | ✅ |

### 4.3 像素差旁证

| ID | 变化像素 | 占比 | 变化区 bbox |
|---|---|---|---|
| I-01 | 58,088 / 4,096,000 | 1.4182% | `[103,112,2431,906]` |
| I-02 | 62,289 / 4,096,000 | 1.5207% | `[104,17,2431,906]` |
| I-04 | 49,259 / 4,096,000 | 1.2026% | `[163,17,2471,901]` |

bbox 的 y 范围覆盖搜索栏（91~172）并向下延伸到 ~900，与「输入文本 + 联想列表刷新」的可解释区域吻合。**没有一条是 0.000%**，符合纪律 5。

> 说明：本机无 PIL / numpy / ImageMagick，我写了纯 stdlib 的 PNG 解码器 `tools/pngdiff.py`（约 150 行，支持 5 种 filter），单次比对 2560×1600 RGBA 约 5 秒。

### 4.4 测试独立性

| ID | 输入框状态获取方式 |
|---|---|
| I-01 | `SETTINGS_SEARCH` 首次拉起，dump 确认 `'搜索…'` |
| I-02 | BACK ×2 退出 → **重新 `am start` 拉起全新实例**（rootTaskId 124→125，Window 哈希 `20ab1c4`→`679320f`），dump 确认 `'搜索…'` |
| I-04 | 同上，BACK ×2 → 重新拉起，dump 确认 `'搜索…'` |

三次测试各用一个全新 Activity 实例，不存在上一条测试的残留文本。

---

## 5. I-04 的关键发现：空格不是「直接可输入」

这是本次唯一超出预期的地方，也是最有价值的发现。

### 5.1 字面形式失败

```
$ adb -s c484ae7 shell input text "hello world"
exit=0
Observed: 'hello'    (长度 5)
Expected: 'hello world'
→ 不匹配
```

**为什么**：`adb shell` 会把本地去掉引号后的参数用空格重新拼接成远端命令字符串，于是远端 shell 收到 `input text hello world`，`input text` 只取第一个参数，`world` 被丢弃。**`exit` 依然是 0** —— 这是 C2 陷阱的又一次现场重现：命令成功返回不代表期望效果达成。

### 5.2 转义形式成功

```
$ adb -s c484ae7 shell input text "hello%sworld"
exit=0
Observed: 'hello world'   (长度 11，第 6 位 0x20)
→ 精确匹配
```

Android 的 `input` 命令把 `%s` 转义为空格。这与上游测试文件里的注释互相印证：

```python
# tests/test_mobile_adb.py:630（工程根 tests/，不在 vendored 副本内）
"100%",       # % 在 input text 里有特殊含义
```

**结论**：`input text` 的字符串里，空格必须写 `%s`。任何含空格的输入（中文拼音、英文短语、搜索词）都必须走这条转义约定，否则会静默截断。

### 5.3 形态判定

- 字面形式：**FAIL**（只得到 `'hello'`）
- 转义形式：**PASS**（精确得到 `'hello world'`）
- 本测试的终态判决：**PASS**，但机制限制必须写入知识库 —— 「`input text` 支持空格，但需 `%s` 转义；不转义会被静默截断且 exit 仍为 0」

---

## 6. 状态不变性证明

执行前后各采一次，逐项比对：

| 项 | 执行前 | 执行后 | 结论 |
|---|---|---|---|
| `default_input_method` | 搜狗 `.../.SogouIME` | 搜狗 `.../.SogouIME` | **未变** |
| `enabled_input_methods` | 百度:讯飞:搜狗（3 个） | 百度:讯飞:搜狗（3 个） | **未变**，未新增 ADB Keyboard |
| `mWakefulness` | Awake | Awake | 测试未致休眠 |
| 前台窗口 | `com.miui.home` `354945e` | `com.miui.home` `354945e` | **已还原** |

**清理动作**：`keyevent 4` ×2 → `keyevent 3`，回到桌面。未做任何数据清理（因为未产生需清理的数据 —— 三次测试均只输入到搜索框、**从未回车提交**，不会写入搜索历史）。

---

## 7. 我明确没做的事

- ❌ 未输入中文（I-03 保持 `unknown`）
- ❌ 未测特殊字符（I-05）、未测换行（I-06）
- ❌ 未启动浏览器 / 微信 / 淘宝
- ❌ 未安装任何 APK，`enabled_input_methods` 仍为 3 个
- ❌ 未 `ime set` / 未改任何 `settings put`
- ❌ 未改 `mobile_world/` 下任何 knowledge / registry 文件
- ❌ 未碰 M0 `.iot/device_profile/` 任何文件
- ❌ 未在「锁屏设置」页点击任何开关

---

## 8. 能力状态建议（未落库，待批准）

| 能力 | 当前状态 | 建议状态 | 依据 |
|---|---|---|---|
| `input_text_english` | `unknown` | `verified` | I-01 PASS |
| `input_text_numeric` | `unknown` | `verified` | I-02 PASS |
| `input_text_space` | `unknown` | `verified`（附 `%s` 转义前置条件） | I-04 PASS |
| `input_text_chinese` | `unknown` | **保持 `unknown`** | 未测 |
| `input_text_special_characters` | `unknown` | **保持 `unknown`** | 未测 |
| `input_text_multiline` | `unknown` | **保持 `unknown`** | 未测 |

verdict 文件里已写入 `knowledge_base_updated: false` 与 `proposal_only: true`，防止被误读为已落库。

---

## 9. 遗留风险与新发现的坑

| 编号 | 内容 | 影响 |
|---|---|---|
| **C5**（新增） | `adb shell input text "a b"` 的空格会被远端 shell 吞掉，**只输入第一个词且 exit=0**；必须写 `%s` | 任何含空格输入都会静默截断 |
| **C6**（新增） | 空 `EditText` 的 `text` 属性读出的是 hint 占位符（此处为 `'搜索…'`），不是 `""` | 判「输入框是否干净」不能拿空串比 |
| **C7**（新增） | `am start -n com.android.settings/.Settings` 在本机 MIUI 13 上会落到「锁屏设置」子页（SubSettings），非设置首页 | 误入后页面上全是会改系统行为的开关，高风险 |
| C4 | Wi-Fi ADB 掉线第 6 次 | 每次真机任务前必须 `adb devices` 双通道自检 |

---

## 10. 交付物清单

```
.iot/mobile_world/
├── M15_EXECUTION_REPORT.md          ← 本文件
├── tools/pngdiff.py                 ← 新增：纯 stdlib PNG 像素差工具
└── m15_evidence/
    ├── I-01_english/   (9 个文件：probe×2, pre.png/xml, act_cmd, post.png/xml, diff.json, verdict.json)
    ├── I-02_numeric/   (7 个文件)
    └── I-04_space/     (9 个文件：含 literal/escaped 两形态 dump)
```

每条测试的 `05_verdict.json` 都包含：命令原文、期望/实测串、逐字符码点、前置态、IME 前后值、五条判据命中情况、像素差、证据文件清单。

---

**已按纪律 7 停止。I-01、I-02、I-04 完成，未扩大授权范围，等待你下一轮批准。**
