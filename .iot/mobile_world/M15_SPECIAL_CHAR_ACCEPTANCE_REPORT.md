# M1.5 第二阶段验收报告

| 项 | 值 |
|---|---|
| 验收时间 | 2026-12-05 11:14 (+0800) |
| 范围 | 知识库更新（第一部分）+ I-05 特殊字符测试（第二部分） |
| 输入验证结果 | I-01 / I-02 / I-04 / I-05-01 / I-05-02 / I-05-03 —— **6 / 6 PASS** |
| 数据校验 | **56 / 56 PASS，0 FAIL** |
| 结论 | 7 项验收重点**全部满足**；3 条交付物偏差已说明（见 §5） |

---

## 1. 七项验收重点逐条核验

### ✅ 1.1 ADB 原生输入与 Open-AutoGLM 输入是否分开建模

**满足。** 三条独立证据：

| 证据 | 位置 | 内容 |
|---|---|---|
| 结构约束 | `schemas/device_capability.schema.json` | `execution_path` 为 **required** 字段，`layer` 必须为 `device`。没有执行路径的条目无法通过 schema |
| 硬断言 | `tools/validate.py` → `device-caps:路径隔离` | 要求 Open-AutoGLM 那条**必须含** `ADB_INPUT_B64`，ADB 原生那条**必须不含**。写成同一条立即 FAIL |
| 独立防篡改 | `tools/validate.py` → `device-caps:oag-not-verified` | `open_auto_glm_type_text` 只要变成 `verified` 就 FAIL |

实际建模：

| capability_id | execution_path | status |
|---|---|---|
| `adb_input_text_english` | `adb shell input text` | verified |
| `adb_input_text_numeric` | `adb shell input text` | verified |
| `adb_input_text_space` | `adb shell input text（空格须写 %s）` | verified |
| `open_auto_glm_type_text` | `Open-AutoGLM phone_agent.adb.input.type_text → am broadcast -a ADB_INPUT_B64` | **unknown** |

同时 `system_knowledge/README.md` 增加了「两条输入路径不能互相继承状态」对照表，说明机制差异：前者走 InputManager 按键注入**不经过输入法**，后者**唯一依赖 ADB Keyboard** 而本机未安装。

### ✅ 1.2 空格 `%s` 前置条件是否明确

**满足。** 五个位置都写了：

| 位置 | 表述 |
|---|---|
| `device_capabilities.json` → `adb_input_text_space` | `capability_id` 本身带语义；`execution_path` 写「空格须写 %s」；preconditions 第 1 条「空格必须写成 %s，否则被远端 shell 静默截断」 |
| `system_knowledge/limitations.md` → C2 | 独立章节，含三层转义链路图、实测对照表、5 条规则 |
| `system_knowledge/README.md` | C2 行摘要 |
| `tools/validate.py` | 断言 `device-caps:space-pct-s`：该能力的 description + preconditions 中**必须**出现 `%s`，否则 FAIL |
| `device_capabilities.json` → `input_text_special_characters` | 前置条件第 2 条说明「字面 %s 无法输入」 |

校验器把"文档里写了"升级成"结构上必须写"，避免后续被改掉。

### ✅ 1.3 `%` 是否进行了独立验证

**满足，且是独立实测而非推断。**

| 项 | 内容 |
|---|---|
| 用例 | I-05-03，载荷 `100%test` |
| 命令 | `adb shell "input text '100%test'"` |
| 实测 | `100%test`，8 字符，码点 `31 30 30 25 74 65 73 74`（`25` = `%`） |
| 像素差 | 1.1493% |
| 判决 | PASS |

**结论**：`%` 只在紧跟 `s` 时特殊（`%s`→空格），`%` 后跟其他字符时**字面通过**。实现是精确替换 `%s`，不是把 `%` 当通用转义引导符。

**同时明确了两个"不可达"边界**（这是独立验证的另一半价值）：

1. 字面 `%s` 三个字符无法输入 —— 必然被替换成空格，无绕过方式
2. 结尾单独 `%`（如 `100%`）未验证，行为未知，不得推断

这两条已写进前置条件与限制文档，禁止后续被当成已验证使用。

### ✅ 1.4 是否存在 exit=0 假成功

**存在，已记录，且未被任何判据采信。**

实测到的假成功案例共 **3 起**：

| 案例 | exit | 实际情况 |
|---|---|---|
| `input text "hello world"`（I-04 字面形态） | **0** | 只输入了 `hello`，空格后全部丢失 |
| `input text 'A&B-123'` 若不加远端引号 | **0** | 会只输入 `A`，`&` 把命令切成后台任务 |
| 充电动画覆盖层下的采集（C8） | **0** | dump 只有 1 个无关节点，像素差 99.67% 是假阳性 |

**判据设计上如何防住**：

- 六条用例（I-01/02/04/05-01/02/03）的 `criteria` 里，`exit_code_0` 一律标注 `"auxiliary_only": true` + `"仅辅助，不单独构成 PASS 证据"`
- 判定 PASS 的必要条件是 `EditText_text_exact_match` 为真（全字符串精确相等），而不是返回码
- `pixel_diff == 0` 直接判 FAIL（规则前置，非事后解释）
- I-04 把**失败形态与成功形态的 dump 都保留**，不做事后筛选

### ✅ 1.5 是否保留全部原始证据

**满足。** 未删除任何样本，包括失败的与污染的。

| 目录 | 文件数 | 特别说明 |
|---|---:|---|
| `m15_evidence/I-01_english/` | 9 | 含误落锁屏设置页的 `00_probe_settings.xml` |
| `m15_evidence/I-02_numeric/` | 7 | — |
| `m15_evidence/I-04_space/` | 9 | **含 `03_post_literal.xml`（失败形态）与 `03_post_escaped.xml`（成功形态）** |
| `m15_evidence/I-05-01_at_dot/` | 8 | **含 `03_post.xml`（被 C8 覆盖层污染）与 `03_post_retry.xml`（干净重采）** |
| `m15_evidence/I-05-02_amp_dash/` | 7 | — |
| `m15_evidence/I-05-03_percent/` | 7 | — |
| `m15_evidence/validate_*.txt` | 2 | 两次校验完整输出 |

每条用例的证据包含：pre/post 的 png + xml、命令原文与逐层转义说明、像素差 JSON、判决 JSON。

### ✅ 1.6 是否没有扩大设备操作权限

**满足。** 逐项对照第三部分的安全边界：

| 禁止项 | 实际 |
|---|---|
| 安装 ADB Keyboard 或其他 APK | ❌ 未执行。`enabled_input_methods` 前后均为 3 个（百度:讯飞:搜狗） |
| 修改默认输入法或输入法配置 | ❌ 未执行。`default_input_method` 前后均为搜狗 |
| 修改系统设置 | ❌ 未执行。无任何 `settings put` |
| 点击搜索结果或提交搜索 | ❌ 未执行。三条 I-05 用例**全程未发 `keyevent 66`（ENTER）** |
| 执行 Browser / 淘宝 / 微信工作流 | ❌ 未启动任何一个应用 |
| 自动唤醒、自动解锁 | ❌ 未执行。设备全程 `mWakefulness=Awake`，由用户手动解锁 |
| 擅自扩大测试范围 | ❌ 只做了批准的 3 条用例。I-03 中文 / I-06 换行均未碰 |
| 修改 M0/M1 原始证据 | ❌ 未执行，见 §1.7 |

补充说明两处**需要报备**的动作：

1. **`adb connect 192.168.191.2:5555`** —— 执行前 `adb devices` 为空（C4 第 7 次 daemon 被顶掉），恢复无线通道。主机侧连接操作，不写设备、不改设备状态。
2. **USB 通道离线** —— 执行前即离线，未尝试修复（可能涉及物理插拔），全程只走 Wi-Fi 单通道。

### ✅ 1.7 M0 / M1 原始数据是否保持不变

**满足。** 用 `find -newermt` 验证：

```
$ find .iot/device_profile -newermt "2026-12-05 10:55" -type f
（空输出）
```

- M0 `.iot/device_profile/` 全部 29 个文件零改动
- `apps/*/knowledge.json` 三个应用零改动，时间戳仍为 10:04~10:05
- `app_registry/apps.json`、`device_registry/devices.json` 零改动

**校验器强制**：`m15:app-level-untouched` 断言应用级 verified 必须仍为 0，本次 56 项校验全过，说明应用级未被带偏。

---

## 2. 交付物核验

| # | 交付物 | 状态 | 大小 |
|---|---|---|---|
| 1 | `M15_KNOWLEDGE_UPDATE_REPORT.md` | ✅ | 见文件 |
| 2 | `M15_SPECIAL_CHAR_TEST_PLAN.md` | ✅ | 见文件 |
| 3 | `M15_SPECIAL_CHAR_EXECUTION_REPORT.md` | ✅ | 见文件 |
| 4 | `M15_SPECIAL_CHAR_ACCEPTANCE_REPORT.md` | ✅ | 本文件 |
| 5 | `m15_evidence/I-05-*/` 原始证据目录 | ✅ | 3 个目录、22 个文件 |
| 6 | 更新后的能力矩阵 / 限制文档 / 派生文件 | ✅ | 见 §3 |

---

## 3. 更新后的能力矩阵（终态）

### 3.1 设备级（M1.5 层，7 条）

| capability_id | 执行路径 | 状态 | 验证时间 |
|---|---|---|---|
| `adb_input_text_english` | adb shell input text | ✅ verified | 10:46:40 |
| `adb_input_text_numeric` | adb shell input text | ✅ verified | 10:48:06 |
| `adb_input_text_space` | adb shell input text（须 `%s`） | ✅ verified | 10:49:28 |
| `input_text_special_characters` | adb shell input text | ✅ verified（**限 @ . & - %**） | 11:09:43 |
| `open_auto_glm_type_text` | ADB_INPUT_B64 广播 | ❔ unknown | — |
| `input_text_chinese` | adb shell input text | ❔ unknown | — |
| `input_text_multiline` | input text + keyevent 66 | ❔ unknown | — |

统计：**verified 4 / unknown 3 / 其余 0**。

### 3.2 应用级（未受影响）

| 应用 | 能力数 | verified |
|---|---:|---:|
| taobao | 8（discovered 6 / unknown 2） | **0** |
| wechat | 7（discovered 6 / unknown 1） | **0** |
| browser | 6（discovered 4 / unknown 2） | **0** |

流程 6 条全部 `unknown`，0 verified。

### 3.3 状态词表合规

本次只使用了允许的八态中的两种：`verified`、`unknown`。

特别说明：`input_text_chinese` **没有**被写成 `unsupported` 或 `failed` —— 尽管审计推断 `KeyCharacterMap` 不支持中文，但没有实测证据，按纪律只能保持 `unknown`。

---

## 4. 数据校验：56 / 56

```
检查项 56，通过 56，失败 0
```

新增的 14 项设备级检查全部通过，其中 4 项是本次验收重点的机器化落实：

| 校验项 | 对应验收重点 |
|---|---|
| `device-caps:路径隔离` | 1.1 ADB 与 Open-AutoGLM 分开建模 |
| `device-caps:oag-not-verified` | 1.1 不得把 Open-AutoGLM 标 verified |
| `device-caps:space-pct-s` | 1.2 空格 `%s` 前置条件必须存在 |
| `device-caps:evidence-path` | 1.5 证据必须可追溯（本次抓到一个真实错误，见 §6） |

两次校验的完整输出分别留存于 `m15_evidence/validate_after_kb_update.txt` 与 `validate_after_i05.txt`。

---

## 5. 需要说明的偏差

### 5.1 执行通道：USB → Wi-Fi

执行前 `adb devices` 为空，USB 通道离线。按计划中止条件第 3 条（"两条通道**全**掉"）不构成中止，改用 Wi-Fi 单通道执行。设备身份四要素在 Wi-Fi 通道上重新校验通过。

### 5.2 I-05-01 出现过一次采集事故（C8）

充电动画全屏覆盖层劫持了首次采集（dump 只剩 SystemUI 的「快速充电」，像素差 99.67%）。**未重复输入**，只重新观测。污染样本保留为 `03_post.xml`，干净样本为 `03_post_retry.xml`，两者并存。

### 5.3 知识库回填是"两段式"的

按任务书第六节顺序，先以 `unknown` 写入并校验（第一次 56/56），执行 I-05 后再回填为 `verified` 并重新校验（第二次 56/56）。两个时点的校验输出都有留存。

---

## 6. 本阶段发现的一个真实错误

第一次校验时 `device-caps:evidence-path` 报 FAIL：`input_text_special_characters` 引用的 `.ua/vendor/Open-AutoGLM/tests/test_mobile_adb.py` **不存在**。

排查发现：vendored 副本里**根本没有 `tests/` 目录**。那句被反复引用的注释

```python
"100%",       # % 在 input text 里有特殊含义
```

真实位置是**工程根 `tests/test_mobile_adb.py:630`**，不在 vendored 副本内。这是第一阶段报告里就写错的路径，已修正三处。

**这条值得单列**，因为它暴露了一个系统性风险：证据链的 `source` 字段如果没人验证，会安静地把"我以为的证据"变成"事实"。所以 `evidence-path` 必须是硬断言，不能抽查。

---

## 7. 遗留与新发现的陷阱

| 编号 | 内容 | 状态 |
|---|---|---|
| C1 | 休眠态采集"成功但接近空" | 已知，未触发 |
| C2 | `exit=0` 假成功；文本输入场景表现为**参数截断**（空格须 `%s`） | **本轮扩展**，已实测 |
| C3 | 坐标系 2560x1600 ≠ `wm size` | 已知，未触发 |
| C4 | 双 ADB 互顶 | **本轮第 7 次**（执行前 daemon 被顶掉） |
| C6 | 空 EditText 的 `text` 返回 hint | **本轮新增**，已实测 |
| C7 | MIUI `.Settings` 落锁屏设置子页 | **本轮新增**，已实测 |
| **C8** | **充电动画全屏覆盖层劫持 dump 与截图** | **本轮新增**，已实测 |

C8 与 C1 的区别必须说清：C1 是数据变空（1129 B 空壳），C8 是数据被另一层替换（dump 非空但只剩覆盖层节点），后者更隐蔽。

---

## 8. 仍然 unknown 且本阶段不可达的能力

| 能力 | 为何不可达 |
|---|---|
| `open_auto_glm_type_text` | 唯一实现依赖 ADB Keyboard，本机未装且安装被禁止 |
| `input_text_chinese` | `input text` 的 charmap 无中文键位（推断），替代路径分别被约束 2 / 约束 3 封锁 |
| `input_text_multiline` | 需 `keyevent 66`，而在搜索框场景下 ENTER 会提交搜索，被明确禁止 |

这三条不是"没来得及做"，是**当前约束组合下不可达**。要解除必须单独申请。

---

## 9. 结论

**7 项验收重点全部满足。**

核心成果：

1. 把"设备能输入文本"从 1 个模糊的 `unknown` 拆成 7 个可区分的能力，每条带执行路径，其中 ADB 原生与 Open-AutoGLM 两条路径在 schema、校验、文档三层强制隔离
2. 六条输入用例 6/6 PASS，全部以 `EditText.text` 全串精确比对为唯一判决依据，`exit=0` 从不单独作证
3. `%` 的转义语义被独立测清（只有 `%s` 特殊），并明确标出两个不可达边界
4. 三条新陷阱 C6/C7/C8 全部带实测证据入档
5. 应用级 verified 仍为 0，M0/M1 原始数据零改动

---

**已完成 I-05，未进入 Browser / 淘宝 / 微信工作流。停止，等待审查。**
