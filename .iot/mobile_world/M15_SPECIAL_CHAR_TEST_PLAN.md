# M1.5 I-05 特殊字符输入测试计划

| 项 | 值 |
|---|---|
| 计划版本 | v1.0 |
| 编制时间 | 2026-12-05 11:06 (+0800) |
| 被测设备 | `xiaomi-nabu-c484ae7`（Xiaomi Pad 5 / 21051182C / nabu） |
| 测试载体 | `com.android.settings.action.SETTINGS_SEARCH` 纯搜索页 |
| 用例数 | 3（I-05-01 / I-05-02 / I-05-03） |
| 关联 | `M15_KNOWLEDGE_UPDATE_REPORT.md`、`system_knowledge/limitations.md` |

---

## 1. 为什么这三条用例不能"拼个命令就发"

`adb shell input text` 的字符串要穿过**四层**，每层的转义规则都不同：

```
① 本地 bash      去引号、展开变量
② adb           把 argv 用空格重新拼成一个远端命令字符串
③ 远端 sh       按空格切 argv、解释 & ; | < > $ ` ' "
④ input text    把 %s 替换成空格，其余字符交 KeyCharacterMap 映射成 KeyEvent
```

`input text "hello world"` 就是死在第 ②③ 层 —— 空格被当成参数分隔符，只到 `input` 手里一个 `hello`。**而且 exit=0**（C2）。

所以每条用例必须先算清楚"这个字符在哪一层有特殊含义"，再决定怎么引。**不允许试错**：任务书明确禁止通过反复执行来碰运气污染测试环境。

---

## 2. 逐用例转义分析

### 2.1 I-05-01 —— `test@example.com`

| 字符 | bash 特殊？ | adb 重拼后 | 远端 sh 特殊？ | input 特殊？ |
|---|---|---|---|---|
| `t e s t` | 否 | 保持 | 否 | 否（ASCII 可映射） |
| `@` | 否 | 保持 | 否 | 否 |
| `.` | 否 | 保持 | 否 | 否 |

**结论**：四个字符在任何层都不特殊。理论上单引号包一层就够。

**命令构造**：
```bash
adb -s c484ae7 shell "input text 'test@example.com'"
```

预期 `EditText.text == "test@example.com"`（16 字符）。

### 2.2 I-05-02 —— `A&B-123`

| 字符 | bash 特殊？ | adb 重拼后 | 远端 sh 特殊？ | input 特殊？ |
|---|---|---|---|---|
| `A` | 否 | 保持 | 否 | 否 |
| **`&`** | 否（但在引号外会被 bash 当后台运算符） | 保持 | **是** —— `&` 把命令切成后台任务 | 否 |
| `B` | 否 | 保持 | 否 | 否 |
| `-` | 否 | 保持 | 否 | 否 |
| `123` | 否 | 保持 | 否 | 否 |

**这是最危险的一条。** 如果写成 `adb shell input text "A&B-123"`：

- 本地 bash 去引号 → adb argv 得到 `A&B-123` 一个参数
- adb 重拼成远端命令 → `input text A&B-123`
- **远端 sh 看到 `&`** → 变成 `input text A` 后台执行，再执行命令 `B-123`（command not found）
- 结果：输入 `A`，退出码仍可能是 0

**正确做法**：为**远端 sh** 单独加引号 —— 把整条远端命令作为一个字符串传给 adb，内部用单引号包住载荷：

```bash
adb -s c484ae7 shell "input text 'A&B-123'"
```

预期 `EditText.text == "A&B-123"`（7 字符）。

### 2.3 I-05-03 —— `100%test`

| 字符 | bash 特殊？ | adb 重拼后 | 远端 sh 特殊？ | input 特殊？ |
|---|---|---|---|---|
| `1 0 0` | 否 | 保持 | 否 | 否 |
| **`%`** | 否（bash 中 `%` 是字面量；Windows cmd 才需 `%%`） | 保持 | 否 | **是** —— `%s` 会被替换成空格 |
| `t e s t` | 否 | 保持 | 否 | 否 |

**关键点**：`%` 本身在 shell 层完全无害，问题只在第 ④ 层。而 `%t` 并不是 `%s`，所以按现有已观测行为（只有 `%s` → 空格）推断，`100%test` 应该原样通过。

**但这条不能靠推断。** 因为：

1. 我们只知道 `%s` 会被替换，**不知道**实现是"精确替换 `%s`"还是"把 `%` 当通用转义引导符"。
2. 若是前者，`%t` 原样保留 → 实测应为 `100%test`。
3. 若是后者，`%t` 可能被吃掉或报错 → 会是 `100test` 或空。
4. 两种可能都合理，必须实测。

**命令构造**：
```bash
adb -s c484ae7 shell "input text '100%test'"
```

预期 `EditText.text == "100%test"`（8 字符）。

---

## 3. 执行前的传输层预验证（零副作用）

在发第一条真实输入前，先用 `echo` 验证**①②③ 层**的引号构造是否正确。`echo` 不碰 UI、不碰输入框、不写任何数据，且与 `input` 走完全相同的远端 shell。

```bash
adb -s c484ae7 shell "echo 'A&B-123'"
adb -s c484ae7 shell "echo '100%test'"
adb -s c484ae7 shell "echo 'test@example.com'"
```

**判据**：`echo` 输出必须与载荷逐字节相同。若 `A&B-123` 的输出不是 `A&B-123`，说明引号构造有问题，**立即停止，修正后重来**，不得带着坏构造去跑真实用例。

这一步把"命令构造错误"和"input 命令本身的字符限制"分成两个独立的失败原因 —— 否则一旦 I-05-02 失败，无法判断是引号没加对还是 input 不支持 `&`。

> ⚠️ 注意：`echo` 能验证 ①②③，**验证不了 ④**。`%` 在 input 层的真实行为仍然未知，这正是 I-05-03 要测的。

---

## 4. 每条用例的执行链（O → A → V）

```
[O-0] dumpsys power | grep mWakefulness        → 必须 Awake
[O-0] settings get secure default_input_method  → 记录 IME 基线
[O-0] rootTaskId / Window 哈希                  → 记录，证明是全新实例

[A-1] input keyevent 4  ×2                      → 退出上一页
[A-2] am start -a com.android.settings.action.SETTINGS_SEARCH
[W]   sleep 3

[O-1] uiautomator dump → 断言 search_src_text.text == '搜索…'（C6：hint 不等于空）
[O-1] screencap → 01_pre.png

[A-3] input text '<payload>'
[W]   sleep 2

[O-2] uiautomator dump → 读 search_src_text.text
[O-2] screencap → 03_post.png
[V]   逐字符比对；pngdiff

[O-3] settings get secure default_input_method  → 必须 == 基线
```

**每条用例都用全新 Activity 实例**（BACK ×2 后重新 `am start`），不用"清空上一轮文本"的方式复用输入框。理由：清空本身依赖 `keyevent 67` 的删除行为，若删除不全，下一条用例的"污染"判据就失效了。重新拉起可以完全绕开这个不确定因素。

---

## 5. 判定标准

只有**同时**满足以下五条才判 PASS：

| # | 判据 | 说明 |
|---|---|---|
| 1 | `EditText.text` 与预期字符串**完全一致** | 逐字符比对 + 码点核对，不用"包含"、不用"长度相等" |
| 2 | 输入框无其他文本污染 | 输入前 `text == '搜索…'`（hint），输入后 `text == 预期串` |
| 3 | UI 内容确实变化 | 前后 dump 的 `text` 不同 |
| 4 | 像素差 > 0 | `tools/pngdiff.py` 计算，`0.0000%` 直接 FAIL |
| 5 | exit code 记录但**不作独立依据** | 仅辅助，若 exit=0 但内容不匹配 → **判 FAIL** |

---

## 6. 证据留存要求

每条用例一个目录 `.iot/mobile_world/m15_evidence/I-05-0N_<slug>/`：

| 文件 | 内容 |
|---|---|
| `01_pre.xml` / `01_pre.png` | 输入前 dump 与截图 |
| `02_act_cmd.txt` | **完整命令原文 + 四层转义说明**（可直接复现） |
| `03_post.xml` / `03_post.png` | 输入后 dump 与截图 |
| `04_diff.json` | 像素差与变化区 bbox |
| `05_verdict.json` | 五条判据命中情况、逐字符码点、最终判决 |

---

## 7. 中止条件（任一命中立即停）

1. 设备 `mWakefulness=Asleep` 或 `isKeyguardShowing=true`
2. 设备身份与 `c484ae7 / 21051182C / nabu` 不符
3. `adb devices` 两条通道全掉
4. 默认输入法不是搜狗（说明被改过）
5. 进入任何非搜索页的设置页面
6. 出现登录/权限/风控弹窗
7. `echo` 预验证输出与载荷不符（说明引号构造有误）
8. 用户中途叫停

**中止后动作**：`keyevent 4` ×2 → `keyevent 3` → 写中止记录 → 报告，不自行重试。

---

## 8. 本计划不做的事

- ❌ 不提交搜索、不点搜索结果（ENTER 一律不发）
- ❌ 不安装 APK、不切 IME、不改设置
- ❌ 不自动唤醒/解锁
- ❌ 不进入 Browser / 淘宝 / 微信
- ❌ 不修改 M0 / M1 原始证据
- ❌ 不通过反复试错摸索正确命令（构造先在文档里算清楚，再用 echo 预验证）
