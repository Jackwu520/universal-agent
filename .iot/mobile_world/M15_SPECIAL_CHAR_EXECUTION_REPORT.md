# M1.5 I-05 特殊字符输入执行报告

| 项 | 值 |
|---|---|
| 执行时间 | 2026-12-05 11:06 ~ 11:12 (+0800) |
| 设备 | `xiaomi-nabu-c484ae7`（Xiaomi Pad 5 / 21051182C / nabu） |
| 通道 | `192.168.191.2:5555`（Wi-Fi，USB 通道当时离线） |
| 结果 | **3 / 3 PASS** |
| 是否落库 | 是（`input_text_special_characters` → `verified`，范围受限，见 §6） |

---

## 1. 执行前检查

| 检查项 | 实测 | 判定 |
|---|---|---|
| ADB 版本 | `1.0.41 / 37.0.3-16887417` | ✅ |
| 设备清单（首次） | **空** —— daemon 被顶掉（C4 第 7 次） | ⚠️ 已恢复 |
| USB 通道 | **离线**（`adb devices -l` 无 `c484ae7`） | ⚠️ 记录 |
| Wi-Fi 通道 | `adb connect 192.168.191.2:5555` 后 `device` | ✅ |
| `ro.serialno` / `ro.boot.serialno` | `c484ae7` / `c484ae7` | ✅ 双源一致 |
| `ro.product.model` / `device` | `21051182C` / `nabu` | ✅ |
| `mWakefulness` | `Awake` | ✅ |
| `isKeyguardShowing` | `false` | ✅ |
| 前台窗口 | `com.miui.home` `354945e` | ✅ 同 M0 基线 |
| 默认输入法 | `com.sohu.inputmethod.sogou.xiaomi/.SogouIME` | ✅ |

**关于 USB 离线**：中止条件第 3 条是"两条通道**全**掉"，本例 Wi-Fi 可用、身份校验通过，故未中止。全程只用 Wi-Fi 通道执行。

---

## 2. 传输层预验证（零副作用）

在发第一条真实输入前，先用 `echo` 验证引号构造把载荷完整送到了远端 shell：

```
$ adb -s 192.168.191.2:5555 shell "echo 'test@example.com'"
test@example.com          ✅
$ adb -s 192.168.191.2:5555 shell "echo 'A&B-123'"
A&B-123                   ✅（& 未被当后台运算符）
$ adb -s 192.168.191.2:5555 shell "echo '100%test'"
100%test                  ✅
```

这一步把"命令构造错误"和"input 命令自身的字符限制"拆成两个独立失败原因。三条全过，说明 **①②③ 层（bash / adb / 远端 sh）已经正确**，剩下的唯一未知是第 ④ 层 `input` 自身对 `%` 的处理 —— 那正是 I-05-03 要测的。

> `echo` 验证不了第 ④ 层，这点必须说清楚，否则会误以为 `%` 已经安全。

---

## 3. 执行结果

| ID | 载荷 | 期望 | 实测 | 长度 | 码点 | 像素差 | 判决 |
|---|---|---|---|---|---|---|---|
| I-05-01 | `test@example.com` | 同左 | `test@example.com` | 16 | `74 65 73 74 40 65 78 61 6d 70 6c 65 2e 63 6f 6d` | 1.3222% | **PASS** |
| I-05-02 | `A&B-123` | 同左 | `A&B-123` | 7 | `41 26 42 2d 31 32 33` | 1.5070% | **PASS** |
| I-05-03 | `100%test` | 同左 | `100%test` | 8 | `31 30 30 25 74 65 73 74` | 1.1493% | **PASS** |

码点关键位：`40`=`@`、`2e`=`.`、`26`=`&`、`2d`=`-`、**`25`=`%`**。全部逐个对上。

### 五条判据命中情况

| 判据 | I-05-01 | I-05-02 | I-05-03 |
|---|---|---|---|
| `EditText_text_exact_match`（全串精确） | ✅ | ✅ | ✅ |
| `no_text_pollution`（输入前 `text == '搜索…'` hint） | ✅ | ✅ | ✅ |
| `ui_content_changed` | ✅ | ✅ | ✅ |
| `pixel_diff_gt_0` | ✅ | ✅ | ✅ |
| `exit_code_0`（**仅辅助**） | ✅ | ✅ | ✅ |

### 测试独立性

| ID | rootTaskId | Window 哈希 |
|---|---|---|
| I-05-01 | 128 | `ae2e5f9` |
| I-05-02 | 130 | `467fa21` |
| I-05-03 | 131 | `bfa55fc` |

每条用例都 BACK ×2 后重新 `am start`，拿到**全新 Activity 实例**，不靠"清空上一轮文本"复用输入框。

---

## 4. `%` 的结论

这是本阶段的核心问题，答案很干净：

**`%` 只在后面紧跟 `s` 时才特殊。`%` 后跟其他字符时完全字面通过。**

依据：
- `100%test` → `100%test`（码点 `25` 存在，长度 8 不变）→ `%t` 未被解释
- 已知 `hello%sworld` → `hello world` → `%s` 被替换成空格

即实现上是**精确替换 `%s`**，不是"把 `%` 当通用转义引导符"。

### 由此确定的两条边界（都是"不可达"，不是"未测"）

1. **字面 `%s` 无法输入**。任何 `%s` 都会被吃掉变成空格，没有找到转义回自身的方法。想在输入框里打出 `%s` 三个字符，当前路径做不到。
2. **结尾单独一个 `%` 未验证**。`100%` 这种末尾 `%` 后无字符的情形没有测，行为未知，不得推断。

这两条已写进 `limitations.md` 与能力前置条件，不允许后续被当成"已验证"使用。

---

## 5. 一次采集事故：C8 充电动画覆盖层

I-05-01 输入后**立即**采集，拿到的数据是错的：

| 指标 | 正常态 | 实际采到 |
|---|---|---|
| dump 大小 | 8620 B / 23 节点 | **5079 B / 1 节点** |
| dump 唯一文本 | `search_src_text='test@example.com'` | `com.android.systemui` 的 **`快速充电`** |
| 截图大小 | 344925 B | 472612 B |
| 像素差 | 1.3% 左右 | **99.6684%** |

但 `mCurrentFocus` 一直是 `SearchActivity` —— 应用窗口没变，是 SystemUI 在**上面叠了一层全屏充电动画**。`dumpsys battery` 显示 `AC powered: true, level: 17`。

### 为什么这是新陷阱而不是普通失败

- **不是 C1**：C1 是"数据变空"（1129 B 空壳），C8 是"数据被另一层替换"，dump 非空、截图非黑，更隐蔽。
- `uiautomator dump` 只返回最顶层窗口。覆盖层在时，`search_src_text` 根本不在 dump 里，容易被误判成"输入框消失 / 应用崩溃"。
- 像素差 99.67% 是个**假阳性**，看着像剧烈变化，其实与操作无关。
- 两者 `exit` 全是 0。

### 处置

1. 没有重复输入（会造成文本叠加），只重新观测。
2. 等 6 秒后重采 → `test@example.com` 精确命中。
3. 后续两条用例加了**抗覆盖层重试**：最多 4 次、每次间隔 4 秒，一旦定位到 `search_src_text` 即停。I-05-02 / I-05-03 均第一次即采到。
4. **污染样本保留**：`03_post.xml`（污染）与 `03_post_retry.xml`（干净）同时留在证据目录，不删不改。

已作为 **C8** 写入 `system_knowledge/limitations.md`。

---

## 6. 知识库回填

| capability_id | 回填前 | 回填后 |
|---|---|---|
| `input_text_special_characters` | `unknown` | **`verified`** |

**回填范围是受限的，这点必须明确**：

- `capability_name` 改为「特殊字符文本输入（**已验证 @ . & - %**）」
- `description` 首句即写明"已验证范围严格限定为 @ . & - % 五个字符"
- `preconditions` 显式列出**未验证**的字符：`; | $ " ' < > ` 空格 等，并注明"不得外推"
- `notes` 结尾写明"不构成『所有特殊字符都能输入』的结论"

其余三条仍为 `unknown`，未动：

| capability_id | 状态 |
|---|---|
| `open_auto_glm_type_text` | `unknown` |
| `input_text_chinese` | `unknown` |
| `input_text_multiline` | `unknown` |

---

## 7. 状态不变性

| 项 | 执行前 | 执行后 |
|---|---|---|
| `default_input_method` | 搜狗 | **搜狗** |
| `enabled_input_methods` | 百度:讯飞:搜狗（3 个） | **同（3 个）**，未新增 ADB Keyboard |
| `mWakefulness` | Awake | Awake |
| 前台窗口 | `com.miui.home` `354945e` | `com.miui.home` `354945e` |

**清理**：`keyevent 4` ×2 → `keyevent 3`，回桌面。三条用例均**只输入到搜索框、从未按 ENTER 提交**，不写搜索历史，无需清理数据。

---

## 8. 我明确没做的事

- ❌ 未安装 APK，`enabled_input_methods` 仍为 3 个
- ❌ 未 `ime set`、未改任何 `settings put`
- ❌ 未提交搜索、未点搜索结果（全程未发 `keyevent 66`）
- ❌ 未进入 Browser / 淘宝 / 微信
- ❌ 未唤醒 / 解锁设备
- ❌ 未修改 `.iot/device_profile/**`（M0 零写入，已用 `find -newermt` 验证）
- ❌ 未修改 `apps/*/knowledge.json`（应用级 verified 仍为 0/21）
- ❌ 未通过试错摸索命令（构造先在计划里算清，再用 `echo` 预验证）
- ❌ 未删除污染样本

---

## 9. 与计划的两处偏差

| 偏差 | 原因 | 处理 |
|---|---|---|
| 执行通道从 USB 改为 Wi-Fi | 执行前 `adb devices` 为空，USB 离线 | 未达中止条件（非"两条全掉"），全程单通道执行并记录 |
| I-05-01 增加了一次重采 | C8 充电动画覆盖层 | 未重复输入，仅重观测；污染样本保留 |

---

## 10. 证据清单

```
m15_evidence/
├── I-05-01_at_dot/     8 个文件（含 03_post.xml 污染样本 + 03_post_retry.xml 干净样本）
├── I-05-02_amp_dash/   7 个文件
├── I-05-03_percent/    7 个文件
├── validate_after_kb_update.txt   知识库更新后校验（56/56）
└── validate_after_i05.txt         I-05 回填后校验（56/56）
```

每条 `05_verdict.json` 含：命令原文、字符分析、期望/实测串、逐字符码点、前置 hint 态、IME 前后值、五条判据命中情况、像素差、证据文件清单。

---

**已按任务书要求停止，未进入 Browser / 淘宝 / 微信工作流。**
