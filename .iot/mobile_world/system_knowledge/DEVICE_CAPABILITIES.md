# 设备级能力矩阵

> ⚠️ **本文件由 `tools/build_device_caps.py` 从 `system_knowledge/device_capabilities.json` 自动生成，请勿手改。**
> 手写事实源是 `device_capabilities.json`；修改后重新运行脚本。

| 项 | 值 |
|---|---|
| device_id | `xiaomi-nabu-c484ae7` |
| 层级 | `device`（设备级，**不是应用能力**） |
| 生成时间 | 2026-12-05T11:10:00+08:00 |
| 能力条数 | 7 |

## 为什么必须分开建模

> 不同的执行路径必须是不同的 capability_id，且 status 互不继承。adb 原生输入与 Open-AutoGLM type_text 是两条独立路径，后者不得因前者的验证结果而改变状态。

设备支持 `input text` ≠ Open-AutoGLM 的 `type_text` 可用。前者是 ADB 直接向 InputManager 注入按键，后者唯一实现是依赖一个本机不存在的输入法应用的广播。两者状态**互不继承**。

## 状态汇总

| 状态 | 数量 | 能力 |
|---|---:|---|
| ✅ verified | 4 | `adb_input_text_english`, `adb_input_text_numeric`, `adb_input_text_space`, `input_text_special_characters` |
| ❔ unknown | 3 | `open_auto_glm_type_text`, `input_text_chinese`, `input_text_multiline` |

## 按执行路径分组

| capability_id | 执行路径 | 状态 | 最后验证 |
|---|---|---|---|
| `adb_input_text_english` | adb shell input text | ✅ verified | 2026-12-05T10:46:40+08:00 |
| `adb_input_text_numeric` | adb shell input text | ✅ verified | 2026-12-05T10:48:06+08:00 |
| `adb_input_text_space` | adb shell input text（空格须写 %s） | ✅ verified | 2026-12-05T10:49:28+08:00 |
| `open_auto_glm_type_text` | Open-AutoGLM phone_agent.adb.input.type_text → am broadcast -a ADB_INPUT_B64 | ❔ unknown | — |
| `input_text_chinese` | adb shell input text | ❔ unknown | — |
| `input_text_special_characters` | adb shell input text | ✅ verified | 2026-12-05T11:09:43+08:00 |
| `input_text_multiline` | adb shell input text + input keyevent 66 | ❔ unknown | — |

## 明细

### `adb_input_text_english` ✅

| 字段 | 值 |
|---|---|
| 名称 | ADB 原生英文文本输入 |
| 状态 | `verified`（真机已验证） |
| 执行路径 | adb shell input text |
| 最后验证 | 2026-12-05T10:46:40+08:00 |

**说明**：通过 adb 向已聚焦的输入框注入纯英文小写字符串，不经过任何输入法应用。

**前置条件 / 限制**

- 设备 mWakefulness=Awake 且 isKeyguardShowing=false，否则 dump 返回空壳（known_traps C1）
- 目标输入框已聚焦（dump 中 focused=true），否则注入无落点
- 字符串内不得含空格；含空格必须改用 adb_input_text_space（%s 转义）
- 不得依赖 exit code 判定成功（known_traps C2）

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `ui_dump` | I-01：输入后 EditText.text 精确等于 'hello'（长度 5，码点 0x68 0x65 0x6c 0x6c 0x6f） | `m15_evidence/I-01_english/03_post.xml` |
| `pixel_diff` | I-01：与输入前相比像素差 1.4182%（58088/4096000），bbox [103,112,2431,906] | `m15_evidence/I-01_english/04_diff.json` |
| `file_compare` | I-01 五项判据全部命中，verdict=PASS | `m15_evidence/I-01_english/05_verdict.json` |

**备注**：测试载体为 com.android.settings.action.SETTINGS_SEARCH 纯搜索页的 android:id/search_src_text。全程未回车提交，未写搜索历史。

---

### `adb_input_text_numeric` ✅

| 字段 | 值 |
|---|---|
| 名称 | ADB 原生数字文本输入 |
| 状态 | `verified`（真机已验证） |
| 执行路径 | adb shell input text |
| 最后验证 | 2026-12-05T10:48:06+08:00 |

**说明**：通过 adb 向已聚焦的输入框注入纯数字字符串，不经过输入法应用。

**前置条件 / 限制**

- 设备 mWakefulness=Awake 且未锁屏（known_traps C1）
- 目标输入框已聚焦（focused=true）
- 输入框须为全新实例或已清空，否则文本会追加到既有内容（known_traps C6）
- 不得依赖 exit code 判定成功（known_traps C2）

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `ui_dump` | I-02：输入后 EditText.text 精确等于 '123456'（长度 6，码点全在 0x30-0x39） | `m15_evidence/I-02_numeric/03_post.xml` |
| `pixel_diff` | I-02：像素差 1.5207%（62289/4096000），bbox [104,17,2431,906] | `m15_evidence/I-02_numeric/04_diff.json` |
| `file_compare` | I-02 五项判据全部命中，verdict=PASS | `m15_evidence/I-02_numeric/05_verdict.json` |

**备注**：本次使用重新拉起的 SearchActivity 全新实例（rootTaskId 124→125），确保输入框独立。

---

### `adb_input_text_space` ✅

| 字段 | 值 |
|---|---|
| 名称 | ADB 原生含空格文本输入 |
| 状态 | `verified`（真机已验证） |
| 执行路径 | adb shell input text（空格须写 %s） |
| 最后验证 | 2026-12-05T10:49:28+08:00 |

**说明**：通过 adb 注入含空格的字符串。空格必须用 %s 转义，直接写空格会被远端 shell 当作参数分隔符丢弃。

**前置条件 / 限制**

- 空格必须写成 %s，否则被远端 shell 静默截断（known_traps C5）
- % 字符本身也是转义引导符，含 % 的字符串须单独评估，不得当作已验证（见 input_text_special_characters）
- 设备 Awake 且未锁屏（known_traps C1）
- 目标输入框已聚焦（focused=true）
- exit=0 不代表文本完整（known_traps C2 / C5）

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `ui_dump` | I-04：input text "hello%sworld" 后 EditText.text 精确等于 'hello world'（长度 11，第 6 位 0x20） | `m15_evidence/I-04_space/03_post_escaped.xml` |
| `ui_dump` | I-04 反证：input text "hello world" 后 EditText.text 仅为 'hello'（长度 5），空格与第二参数被丢弃 | `m15_evidence/I-04_space/03_post_literal.xml` |
| `pixel_diff` | I-04：转义形态像素差 1.2026%（49259/4096000），bbox [163,17,2471,901] | `m15_evidence/I-04_space/04_diff.json` |
| `file_compare` | I-04 判决 PASS（终态以 %s 转义形态为准） | `m15_evidence/I-04_space/05_verdict.json` |

**备注**：这是本轮唯一"一次失败后修正才通过"的能力。字面空格形态为 FAIL，%s 形态为 PASS；两者都保留在证据里，不做选择性留存。

---

### `open_auto_glm_type_text` ❔

| 字段 | 值 |
|---|---|
| 名称 | Open-AutoGLM type_text（ADB Keyboard 广播路径） |
| 状态 | `unknown`（未验证） |
| 执行路径 | Open-AutoGLM phone_agent.adb.input.type_text → am broadcast -a ADB_INPUT_B64 |
| 最后验证 | null（从未验证） |

**说明**：上游 Open-AutoGLM 的文本输入实现。完全依赖设备上安装并启用 ADB Keyboard（com.android.adbkeyboard/.AdbIME），通过 base64 广播投递文本。本机未安装该输入法。

**前置条件 / 限制**

- 设备需安装 ADB Keyboard（com.android.adbkeyboard/.AdbIME）—— 本机未安装，且安装行为被本阶段约束 2 禁止
- 需把默认输入法切到 ADB Keyboard —— 被本阶段约束 3 禁止
- 即使装上，上游也不校验 returncode，仍需用 UI dump 独立验证
- 本能力不得因 adb_input_text_* 的 verified 结果而改变状态

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `source_code_review` | type_text() 仅有一个实现：base64 后 am broadcast -a ADB_INPUT_B64，函数体无 except、无兜底、不检查 returncode | `.ua/vendor/Open-AutoGLM/phone_agent/adb/input.py` |
| `source_code_review` | _handle_type 无条件 detect_and_set_adb_keyboard() 后恒返回 ActionResult(True)，静默失败 | `.ua/vendor/Open-AutoGLM/phone_agent/actions/handler.py` |
| `m0_inventory` | ime list -s 只有 baidu/iflytek/sogou 三个输入法，无 com.android.adbkeyboard；pm list packages 亦无该包 | `M15_INPUT_AUDIT.md` |

**备注**：从未在本机执行过。审计已确认其唯一实现路径依赖一个不存在的组件，属结构性不可用，但在未实测前状态只能是 unknown，不得写 unsupported。

---

### `input_text_chinese` ❔

| 字段 | 值 |
|---|---|
| 名称 | 中文文本输入 |
| 状态 | `unknown`（未验证） |
| 执行路径 | adb shell input text |
| 最后验证 | null（从未验证） |

**说明**：向输入框注入中文。理论障碍：KeyCharacterMap.VIRTUAL_KEYBOARD 只覆盖 ASCII 可打印字符，中文无键位可映射。

**前置条件 / 限制**

- 未实测。断言"不支持"属推断，必须以真机执行结果才能落定为 unsupported 或 failed
- ALTERNATIVE 路径（ADB Keyboard 广播 / 点拼音键盘）分别受约束 2 / 约束 3 限制，均未批准

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `source_code_review` | Android InputShellCommand 经 KeyCharacterMap.load(VIRTUAL_KEYBOARD).getEvents() 映射字符，非 ASCII 无对应键位 | `M15_INPUT_AUDIT.md` |

**备注**：本阶段明确未执行。它的存在使 wechat.search_contact（需输入「文件传输助手」）无法绕开。

---

### `input_text_special_characters` ✅

| 字段 | 值 |
|---|---|
| 名称 | 特殊字符文本输入（已验证 @ . & - %） |
| 状态 | `verified`（真机已验证） |
| 执行路径 | adb shell input text |
| 最后验证 | 2026-12-05T11:09:43+08:00 |

**说明**：通过 adb 向已聚焦输入框注入特殊字符。**已验证范围严格限定为 @ . & - % 五个字符**（即 I-05-01/02/03 三条用例的字符集合）。其中 % 已独立验证：% 后跟非 s 字符时字面通过，只有 %s 才会被替换成空格。

**前置条件 / 限制**

- 已验证字符集仅限 @ . & - %（% 限后跟非 s 字符）。其余字符（; | $ " ' < > ` 空格 等）未验证，不得外推
- 字面 %s 无法通过 input text 输入 —— %s 会被替换成空格，这是已知转义语义，未找到绕过方式
- 结尾单独一个 % 未验证，行为未知
- 含 & 等 sh 元字符时，必须为远端 shell 单独加引号：整条远端命令写成 input text 'A&B-123'
- 设备 Awake 且未锁屏（known_traps C1）
- 目标输入框已聚焦且为 hint 态（known_traps C6）
- exit=0 不代表成功，必须读 EditText.text 精确比对（known_traps C2）

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `ui_dump` | I-05-01：EditText.text 精确等于 'test@example.com'（16 字符，码点 74 65 73 74 40 65 78 61 6d 70 6c 65 2e 63 6f 6d），验证 @ 与 . | `m15_evidence/I-05-01_at_dot/03_post_retry.xml` |
| `ui_dump` | I-05-02：EditText.text 精确等于 'A&B-123'（7 字符，码点 41 26 42 2d 31 32 33），验证 & 与 - | `m15_evidence/I-05-02_amp_dash/03_post.xml` |
| `ui_dump` | I-05-03：EditText.text 精确等于 '100%test'（8 字符，码点 31 30 30 25 74 65 73 74），验证 % 后跟非 s 字符时字面通过 | `m15_evidence/I-05-03_percent/03_post.xml` |
| `pixel_diff` | 三条用例像素差 1.3222% / 1.5070% / 1.1493%，均 > 0 | `m15_evidence/I-05-03_percent/04_diff.json` |
| `file_compare` | 三条用例五条判据全部命中，verdict 均为 PASS | `m15_evidence/I-05-02_amp_dash/05_verdict.json` |

**备注**：三条用例各用全新 Activity 实例（rootTaskId 128/130/131）。I-05-01 首次采集撞上小米充电动画全屏覆盖层（dump 只剩 SystemUI『快速充电』、像素差 99.67%），等待 6 秒重采后精确命中；污染 dump 保留为 03_post.xml 作为 C8 证据。本能力的 verified 仅覆盖上述五字符，不构成"所有特殊字符都能输入"的结论。

---

### `input_text_multiline` ❔

| 字段 | 值 |
|---|---|
| 名称 | 多行/换行文本输入 |
| 状态 | `unknown`（未验证） |
| 执行路径 | adb shell input text + input keyevent 66 |
| 最后验证 | null（从未验证） |

**说明**：向输入框注入含换行的多行文本。input text 无法直接传换行，需用 keyevent 66 (ENTER) 补。

**前置条件 / 限制**

- 在搜索框场景下 ENTER 会触发提交/导航，不可用 ENTER 验证换行
- 本阶段禁止提交搜索，故本能力不具可测条件

**证据**

| 类型 | 内容 | 来源 |
|---|---|---|
| `source_code_review` | input text 的参数是单个字符串，换行符无对应键位；需 keyevent 66 另发 | `M15_TEST_PLAN.md` |

**备注**：本阶段明确未执行，且在当前「不得提交搜索」约束下无合适载体。

---

## 与应用级能力的分层

| 层级 | 存在位置 | 查询接口 | 能否跨层推断 |
|---|---|---|---|
| 设备级 | `system_knowledge/device_capabilities.json` + M0 `device_profile.json` | `get_device_capabilities()` | ❌ |
| 应用级 | `apps/<app_id>/knowledge.json` | `get_capabilities(app_id)` | ❌ |

两边都是 `verified` 也不代表组合起来能跑通 —— 设备能输入、应用能搜索，不等于「在应用里搜索成功」，那属于 `workflows` 的范畴。
