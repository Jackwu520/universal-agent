# system_knowledge / limitations

> 本文件是**手写事实源**，不由脚本渲染。记录的是"这台设备允许你怎么做、会怎么骗你"。
> 关联：`device_capabilities.json`（设备级能力手写源）、`README.md`（分层说明）、`DEVICE_CAPABILITIES.md`（派生视图）、`../../../device_profile/DEVICE_INIT_REPORT.md`（M0 只读上游）。

---

## 编号约定

| 编号 | 来源 | 主题 |
|---|---|---|
| C1 | M0 实测 | 休眠态采集"成功但接近空" |
| C2 | M0 实测 + M1.5 扩展 | `exit=0` 假成功；在 `input text` 场景下表现为**参数截断** |
| C3 | M0 实测 | 坐标系 2560x1600 ≠ `wm size` 1600x2560 |
| C4 | M0/M1/M1.5 实测 | 双 ADB server 互相顶掉 |
| C6 | M1.5 实测 | 空 EditText 的 `text` 返回 hint |
| C7 | M1.5 实测 | MIUI `com.android.settings/.Settings` 落到锁屏设置子页 |
| C8 | M1.5 实测 | 充电动画全屏覆盖层劫持 `uiautomator dump` 与截图 |

> **编号校正**：`M15_EXECUTION_REPORT.md` 曾把「空格必须写 `%s`」单独记为 C5。它与 C2 是同一个根因（命令返回成功但结果不符预期）在同一场景下的具体形态，本文件将其统一收进 **C2**，不再保留 C5 编号，避免两套编号并存。

---

## C2：ADB 文本输入参数截断

**这是本轮最重要的限制。**

### 实测事实

| 命令 | 实测 EditText.text | 长度 | 结论 |
|---|---|---|---|
| `input text "hello world"` | `hello` | 5 | ❌ 空格后的内容全部丢失 |
| `input text "hello%sworld"` | `hello world` | 11（第 6 位 `0x20`） | ✅ 完整 |

### 机制

三层转义，任何一层写错都会静默截断：

```
本地 shell 去引号
  → adb 把参数用空格重新拼成远端命令字符串
    → 远端 sh 再按空格切分成 argv
      → input text 只取第一个参数
        → KeyCharacterMap 把字符映射成 KeyEvent
```

`input text "hello world"` 在链路中变成远端命令 `input text hello world`，`input text` 只消费 `hello`，`world` 被丢弃。**全过程 `exit=0`。**

### 规则

1. **空格必须写 `%s`**：`input text "hello%sworld"`。
2. **`exit=0` 不代表文本完整输入**。这是 C2 原始定义（"命令成功 ≠ 操作生效"）在文本输入场景的具体表现。
3. **后续所有输入必须通过实际文本读取验证** —— 用 `uiautomator dump` 读 `EditText.text` 做**全字符串精确比对**，不能只看返回码，不能用"包含期望子串"代替。
4. **含 shell 元字符（`&` `;` `|` `<` `>` `$` 反引号）的字符串**，在远端 shell 层也会被解析。必须为远端 shell 单独加引号，例如把整条远端命令写成 `input text 'A&B-123'`，而不是 `input text "A&B-123"`（后者本地去引号后远端会把 `&` 当后台运算符）。
5. **含 `%` 的字符串不得用 `%s` 的结论去推断**。`%` 是转义引导符，其单独行为必须独立实测（见 `input_text_special_characters`）。

### 证据

- `.iot/mobile_world/m15_evidence/I-04_space/03_post_literal.xml`（失败形态）
- `.iot/mobile_world/m15_evidence/I-04_space/03_post_escaped.xml`（成功形态）
- 上游注释互证：`tests/test_mobile_adb.py:630`（工程根 tests/，不在 vendored 副本内） → `"100%",  # % 在 input text 里有特殊含义`

---

## C6：EditText hint 混淆

### 实测事实

Settings 搜索页在**完全空白**时，`uiautomator dump` 读到的 `android:id/search_src_text`：

```xml
<class=android.widget.EditText>
  resource-id = android:id/search_src_text
  text        = '搜索…'
  focused     = true
```

`text` 属性返回的是 **hint 占位符**，不是空字符串 `""`。

### 规则

1. **不能把 hint 当作实际输入内容**。看到 `text='搜索…'` 是"空"，不是"用户输入了『搜索…』"。
2. **判断输入框初始状态必须区分 text 与 hint**。本项目的做法是：把该输入框的 hint 字符串显式登记为常量，判据写成 `text == HINT` 而不是 `text == ""`。
3. **判"输入框是否被污染"**时，基准是 `text == hint`；判"输入是否成功"时，基准是 `text == 期望串`，两者不能混用同一个比较。
4. 若某输入框 hint 与用户期望输入恰好同形（例如期望输入"搜索"），必须先清空再输入，并在报告中说明该歧义。

### 证据

- `.iot/mobile_world/m15_evidence/I-01_english/00_probe_search.xml`
- `.iot/mobile_world/m15_evidence/I-02_numeric/01_pre.xml`

---

## C7：MIUI 设置入口

### 实测事实

| 命令 | 实际落到 | 风险 |
|---|---|---|
| `am start -n com.android.settings/.Settings` | `com.android.settings/.SubSettings`，页面为**「锁屏设置」** | 页面上全是「抬起亮屏」「双击亮屏与息屏」「锁屏来通知时亮屏」等**会改变系统行为**的开关 |
| `am start -a com.android.settings.action.SETTINGS_SEARCH` | `com.android.settings.intelligence/...search.SearchActivity` | 纯搜索页，只有一个搜索框 + 联想列表，**无任何设置开关** |
| `com.android.settings/.MainSettings` | 设置首页（M0 `raw/launcher.txt` 记录的启动 Activity） | 首页有设置项列表，需精确点击 |

### 规则

1. **禁止根据 Activity 名称直接推断页面功能**。`.Settings` 这个名字看起来像首页，实际落到锁屏设置子页。
2. 本项目的输入测试载体**固定使用** `com.android.settings.action.SETTINGS_SEARCH`，不用 `.Settings`。
3. 进入任何设置类页面后，**先 dump 确认页面内容再决定是否点击**；页面含开关类控件时，只允许点击搜索框，其余一律不点。
4. 需要设置首页时，用 M0 已记录的 `com.android.settings/.MainSettings`，不要猜。

### 证据

- `.iot/mobile_world/m15_evidence/I-01_english/00_probe_settings.xml`（误入锁屏设置页时的完整 dump）

---

## C8：充电动画全屏覆盖层劫持采集

### 实测事实

I-05-01 输入 `test@example.com` 后立即采集，得到：

| 指标 | 正常态 | 本例 |
|---|---|---|
| `uiautomator dump` 大小 | 8620 字节、23 个节点 | **5079 字节、1 个节点** |
| dump 中唯一文本 | `search_src_text = 'test@example.com'` | `com.android.systemui` 的 **`快速充电`** |
| 截图大小 | 344925 字节 | 472612 字节 |
| 像素差 | 1.3% 左右 | **99.6684%**（全屏变化） |

而 `mCurrentFocus` 始终是 `SearchActivity` —— **应用窗口没变，是上面叠了一层 SystemUI 的全屏充电动画**。

`dumpsys battery` 显示 `AC powered: true, level: 17`。设备正在充电，且电量低，触发了 MIUI 的充电动画。

### 为什么危险

1. **`uiautomator dump` 只返回最顶层窗口**。覆盖层存在时，dump 里完全没有应用节点，`search_src_text` 找不到 —— 会被误判成"输入框消失/应用崩溃"。
2. **像素差会给出 99.67% 的假阳性**，看起来像"界面剧烈变化"，实际与操作无关。
3. 两者都不会报错，`exit` 全是 0。

这与 C1（休眠态空壳）不同：C1 是**数据变空**，C8 是**数据被另一层替换**。C8 更隐蔽，因为 dump 非空、截图非黑。

### 规则

1. **输入后采集若找不到目标节点，先怀疑覆盖层，不要先怀疑操作失败**。重试采集（间隔 3~4 秒）通常即可恢复。
2. **判据里必须以"能否定位到目标节点"为先决条件**。定位不到就不判 PASS/FAIL，标为证据无效并重采。
3. **充电中的设备做真机测试要预期此问题**。本项目采用的重试策略：最多 4 次、每次间隔 4 秒，一旦采到目标节点即停。
4. **污染样本必须保留**，不要删。I-05-01 的污染 dump 存为 `03_post.xml`，干净重采存为 `03_post_retry.xml`，两者都在证据目录里。

### 证据

- `.iot/mobile_world/m15_evidence/I-05-01_at_dot/03_post.xml`（被覆盖层污染的 dump）
- `.iot/mobile_world/m15_evidence/I-05-01_at_dot/03_post_retry.xml`（重采后的干净 dump）

---

## C1：休眠态采集"成功但接近空"

- `mWakefulness=Asleep` 时 `screencap` 返回约 **19838 字节**近全黑图、`uiautomator dump` 返回约 **1129 字节**空壳 XML，**两者 `exit` 均为 0**。
- 亮屏态同界面为 2687832 字节 / 25406 字节。
- **规则**：任何采集前先读 `mWakefulness`；休眠态的一切截图/UI 证据链无效，不得据此判 PASS 或 FAIL。
- **规则**：不得为"让测试能跑"而自动唤醒设备。

## C3：坐标系是 2560x1600 而非 `wm size` 的 1600x2560

- `wm size` 返回自然竖屏 `1600x2560`，但 `mRotation=1` 时实际坐标系为 **2560x1600**，app 区 2560x1564。
- **规则**：所有坐标按 `dumpsys window displays` 的 `cur=` 值算，用 `wm size` 原值横向会溢出。

## C4：双 ADB server 互相顶掉

- 项目内 adb（37.0.3）与雷电 adb（34.0.4）共用 5037 端口，任一方启动会 kill 对方 server。
- 累计发生：M0 3 次、M1 1 次、M1.5 2 次（合计 **6 次**）。
- **规则**：每次真机任务前必须 `adb devices` 双通道自检；掉线只需 `adb connect <ip>:5555` 恢复，不要重启设备。

---

## 输入法相关的结构性限制

| 事实 | 实测值 | 结论 |
|---|---|---|
| 默认输入法 | `com.sohu.inputmethod.sogou.xiaomi/.SogouIME` | 搜狗，未变 |
| 启用输入法 | 百度 / 讯飞 / 搜狗，共 3 个 | **未安装 ADB Keyboard** |
| `ime list -s` 是否含 adbkeyboard | 否 | 上游 Open-AutoGLM 自检必然 FAILED |
| 上游 `type_text` 唯一实现 | `am broadcast -a ADB_INPUT_B64` | 依赖上述不存在的组件 |

**结论**：`adb shell input text` 与 Open-AutoGLM `type_text` 是**两条互不相通的路径**，前者不需要输入法，后者唯一依赖输入法。二者状态不得互相继承。

---

## 本阶段明确未解除的限制

- 不安装 APK（含 ADB Keyboard）
- 不修改默认输入法或输入法配置
- 不修改任何系统设置
- 不点击搜索结果、不提交搜索
- 不自动唤醒、不自动解锁
- 不进入 Browser / 淘宝 / 微信工作流

以上任一项若需解除，必须单独申请并由用户书面批准。
