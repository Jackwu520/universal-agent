# M1.5 知识库更新报告（第一部分）

| 项 | 值 |
|---|---|
| 更新时间 | 2026-12-05 10:58 ~ 11:05 (+0800) |
| 更新依据 | M1.5 第一阶段执行报告（I-01/I-02/I-04 三份 verdict.json） |
| 校验结果 | **56 / 56 PASS，0 FAIL** |
| M0 是否改动 | **否**（`.iot/device_profile/` 零写入） |
| 应用级是否改动 | **否**（verified 仍为 0/21） |

---

## 1. 一句话结论

把「ADB 原生文本输入」作为**设备级**能力建档，与「Open-AutoGLM `type_text`」**分开建模**，三条已验证能力写入 `verified`，四条未测能力保持 `unknown`，并把 C2（参数截断）/ C6（hint 混淆）/ C7（MIUI 入口）三条约束落进手写限制文档。

---

## 2. 为什么不能写进 `apps/*/knowledge.json`

这是本次更新最关键的设计判断。

`adb_input_text_english` 描述的是"**这台设备**能不能把一段英文字符串注入到任意聚焦输入框"，与淘宝、微信、浏览器**没有任何关系**。若写进某个应用的 `knowledge.json`，就会重演 `system_knowledge/README.md` 警告过的那种误读：

> ❌ "设备支持 `input tap`，所以淘宝搜索已验证。"

因此本次新增了**设备级能力层**，与应用级严格分离：

| 层级 | 手写源 | 派生件 | 查询接口 |
|---|---|---|---|
| 设备级（M0 基础） | `.iot/device_profile/device_profile.json`（只读上游） | — | `get_device_capabilities()["verified"]` |
| 设备级（M1.5 增量） | `system_knowledge/device_capabilities.json` | `system_knowledge/DEVICE_CAPABILITIES.md` | `get_device_capabilities()["m15_capabilities"]` / `get_device_capability(id)` |
| 应用级 | `apps/<id>/knowledge.json` + `limitations.md` | `app_profile.md` / `capabilities.md` / `workflows.md` / `verification.json` | `get_capabilities(app_id)` |

---

## 3. 能力矩阵变化

### 3.1 设备级（M1.5 层）

| capability_id | 执行路径 | 更新前 | 更新后 | 依据 |
|---|---|---|---|---|
| `adb_input_text_english` | `adb shell input text` | 不存在 | ✅ **verified** | I-01 PASS，`03_post.xml` 精确 `hello` |
| `adb_input_text_numeric` | `adb shell input text` | 不存在 | ✅ **verified** | I-02 PASS，精确 `123456` |
| `adb_input_text_space` | `adb shell input text`（须 `%s`） | 不存在 | ✅ **verified** | I-04 PASS，精确 `hello world`（11 字符） |
| `open_auto_glm_type_text` | `am broadcast -a ADB_INPUT_B64` | 不存在 | ❔ **unknown** | 未执行，本机无 ADB Keyboard |
| `input_text_chinese` | `adb shell input text` | 不存在 | ❔ **unknown** | 未执行 |
| `input_text_special_characters` | `adb shell input text` | 不存在 | ❔ **unknown** | 待 I-05 回填 |
| `input_text_multiline` | `input text` + `keyevent 66` | 不存在 | ❔ **unknown** | 未执行 |

统计：**verified 3 / unknown 4 / 其余 0**。

### 3.2 应用级（未受影响）

| 应用 | 更新前 | 更新后 |
|---|---|---|
| taobao | 8 caps（discovered 6 / unknown 2），0 verified | **完全相同** |
| wechat | 7 caps（discovered 6 / unknown 1），0 verified | **完全相同** |
| browser | 6 caps（discovered 4 / unknown 2），0 verified | **完全相同** |

校验项 `m15:app-level-untouched` 专门断言这一点。

---

## 4. 路径隔离是怎么保证的

不是靠文档口头约定，而是三处硬约束：

### 4.1 结构上：`execution_path` 是必填字段

`schemas/device_capability.schema.json` 把 `execution_path` 列为 `required`，并且 `layer` 必须是 `device`。没有执行路径的能力条目无法通过 schema。

### 4.2 校验上：专门一条断言

```python
separated = ("adb_input_text_english" in paths
             and "open_auto_glm_type_text" in paths
             and "ADB_INPUT_B64" in paths["open_auto_glm_type_text"]
             and "ADB_INPUT_B64" not in paths["adb_input_text_english"])
```

即：Open-AutoGLM 那条必须含 `ADB_INPUT_B64`，ADB 原生那条必须**不含**。两者一旦被写成同一条路径，校验直接 FAIL。

### 4.3 纪律上：`open_auto_glm_type_text` 永不 verified

独立断言 `device-caps:oag-not-verified`：只要该条状态变成 `verified` 就 FAIL。本机没有 ADB Keyboard，它在本环境中结构性不可用，但在真正实测之前状态只能是 `unknown`（不能写 `unsupported`，那也需要实测支撑）。

---

## 5. 改动的文件清单

### 5.1 新增

| 文件 | 大小 | 性质 |
|---|---|---|
| `schemas/device_capability.schema.json` | 2.2 KB | Schema（单条设备能力） |
| `system_knowledge/device_capabilities.json` | 11.1 KB | **手写事实源** |
| `system_knowledge/DEVICE_CAPABILITIES.md` | 11.4 KB | 派生视图（脚本生成） |
| `system_knowledge/limitations.md` | 8.1 KB | **手写事实源**（C1~C7 + 输入法限制） |
| `tools/build_device_caps.py` | 5.1 KB | 渲染器 |

### 5.2 修改

| 文件 | 改动 |
|---|---|
| `schemas/capability.schema.json` | status 枚举 6 态 → **8 态**（补 `unsupported` / `failed`） |
| `tools/validate.py` | 新增第 15、16 组共 14 项设备级检查；`PROJECT` 根路径修正 |
| `mobile_world_knowledge.py` | `get_device_capabilities()` 增加 M1.5 层合并；新增 `get_device_capability(id)`；`STATUSES` 补 2 态 |
| `system_knowledge/README.md` | 分层表更新、新增路径区分表、C1~C7 摘要表 |

### 5.3 未改动

- `.iot/device_profile/**`（M0 全部 29 个文件）
- `apps/*/knowledge.json`、`apps/*/limitations.md`、`apps/*/verification.json`
- `app_registry/apps.json`、`device_registry/devices.json`

---

## 6. 校验结果：56 / 56

| 组 | 项数 | 说明 |
|---|---:|---|
| Schema（应用级） | 15 | 3 应用 × (profile + capabilities + workflows + verification) + registry |
| 文件齐备 | 3 | 每应用 7 个文件 |
| M0 一致性 | 6 | name / version / version_code / launchable / launch_activity |
| 可信度纪律（应用级） | 3 | 应用级 verified 必须为 0 |
| 结构自洽 | 9 | 时间戳 / 唯一性 / 对齐 / 证据可追溯 |
| 汇总 | 3 | registry 计数、全量清单数量、M0 关键文件 |
| **设备级（M1.5 新增）** | **14** | 见下 |
| 应用级未被带偏 | 1 | `m15:app-level-untouched` |

新增的 14 项设备级检查：

```
PASS schema:device_capabilities(容器)                       7 条
PASS schema:device_capability(逐项) 全部通过                  7 条
PASS device-caps:unique capability_id 无重复                7 个
PASS device-caps:device_id 与 M0 一致                       xiaomi-nabu-c484ae7
PASS device-caps:路径隔离 adb 原生输入与 Open-AutoGLM type_text 分开建模
PASS device-caps:oag-not-verified open_auto_glm_type_text 未被标为 verified
PASS device-caps:space-pct-s 空格能力已声明 %s 转义前置条件
PASS device-caps:time 非 verified 项时间戳均为 null
PASS device-caps:time2 verified 项均有验证时间
PASS device-caps:evidence verified 项均有证据
PASS device-caps:evidence-path 全部证据 source 可解析
PASS device-caps:derived 派生 md 已生成且不旧于手写源
PASS device-caps:limitations system_knowledge/limitations.md 在位
PASS m15:app-level-untouched 应用级 verified 仍为 0
```

完整输出留存于 `m15_evidence/validate_after_kb_update.txt`。

---

## 7. 校验器抓到的一个真实错误（必须记录）

第一次运行校验时，`device-caps:evidence-path` 报 FAIL：

```
input_text_special_characters → .ua/vendor/Open-AutoGLM/tests/test_mobile_adb.py
```

排查后发现：**vendored 副本 `.ua/vendor/Open-AutoGLM/` 里根本没有 `tests/` 目录**。那句被反复引用的注释

```python
"100%",       # % 在 input text 里有特殊含义
```

真实位置是**工程根的 `tests/test_mobile_adb.py:630`**（另有一份在 `.ua/split/final/test_mobile_adb.py:630`），不在 vendored 副本内。

这是 M1.5 第一阶段报告里就写错的路径，一直被当作"上游互证"引用。已修正三处：

- `M15_EXECUTION_REPORT.md`
- `system_knowledge/device_capabilities.json`
- `system_knowledge/limitations.md`

**意义**：证据链的 `source` 字段如果没人验证，会安静地把"我以为的证据"变成"事实"。这次是校验器把它拦下来的 —— 这也是为什么 `evidence-path` 必须做成硬断言而不是抽查。

---

## 8. 限制文档写了什么

`system_knowledge/limitations.md` 是本次新增的手写限制文档，按任务书要求收录：

| 编号 | 主题 | 核心规则 |
|---|---|---|
| **C2** | ADB 文本输入参数截断 | 空格必须写 `%s`；`exit=0` 不代表文本完整；含 shell 元字符须为远端 shell 单独加引号；含 `%` 的串不得用 `%s` 结论推断 |
| **C6** | EditText hint 混淆 | 空输入框的 `text` 返回 hint 不是 `""`；判"干净"基准是 `text == hint`，判"成功"基准是 `text == 期望串`，两者不能混用 |
| **C7** | MIUI 设置入口 | `.Settings` 落锁屏设置子页；禁止按 Activity 名推断页面功能；输入测试固定用 `SETTINGS_SEARCH` |
| C1 / C3 / C4 | M0 原有 | 休眠态空数据 / 坐标系 / 双 ADB 互顶 |

关于编号：第一阶段报告曾把空格问题单独记为 C5。它与 C2 是同一根因（命令返回成功但结果不符预期）在同一场景下的形态，本文件统一收进 **C2**，不再保留 C5，避免两套编号并存。文档里已显式写明这次归并。

---

## 9. 待回填

`input_text_special_characters` 当前为 `unknown`。I-05-01 / I-05-02 / I-05-03 执行后按实测结果回填，并重新生成派生件、重跑校验。回填结果追加在本文件 §10。

---

## 10. 回填记录（I-05 执行后补写）

回填时间：2026-12-05 11:11 (+0800)

### 10.1 变化

| capability_id | 更新前 | 更新后 | 依据 |
|---|---|---|---|
| `input_text_special_characters` | `unknown` | **`verified`** | I-05-01/02/03 三条 PASS |

其余三条未动：`open_auto_glm_type_text` / `input_text_chinese` / `input_text_multiline` 仍为 `unknown`。

### 10.2 回填范围受限（重要）

`verified` **只覆盖 @ . & - % 五个字符**，这是三条用例的字符集合，不代表"所有特殊字符都能输入"。

具体做法：

- `capability_name` 改为「特殊字符文本输入（**已验证 @ . & - %**）」
- `description` 首句即写"已验证范围严格限定为 @ . & - % 五个字符"
- `preconditions` 显式列出**未验证**字符：`; | $ " ' < > ` 空格 等，并注明"不得外推"
- `notes` 结尾写明"不构成『所有特殊字符都能输入』的结论"

### 10.3 `%` 的结论

`%` 只在紧跟 `s` 时特殊（`%s` → 空格），后跟其他字符时字面通过。实现是**精确替换 `%s`**，不是把 `%` 当通用转义引导符。

由此确定两个**不可达**边界（写入前置条件，防止被误用）：

1. 字面 `%s` 三个字符无法输入 —— 必然被替换成空格
2. 结尾单独 `%`（如 `100%`）未验证，行为未知

### 10.4 派生件与校验

- `python tools/build_device_caps.py` → 重新生成 `DEVICE_CAPABILITIES.md`（12765 字节）
- `python tools/validate.py` → **56 / 56 PASS，0 FAIL**（输出留存 `m15_evidence/validate_after_i05.txt`）

### 10.5 顺带补入的新陷阱

执行中发现**充电动画全屏覆盖层**会劫持 `uiautomator dump` 与截图（dump 只剩 SystemUI 的「快速充电」、像素差假阳性 99.67%、`mCurrentFocus` 却仍是目标应用）。已作为 **C8** 写入 `system_knowledge/limitations.md`，污染样本保留在 `m15_evidence/I-05-01_at_dot/03_post.xml`。

### 10.6 终态能力统计

| 层级 | 总数 | verified | unknown |
|---|---:|---:|---:|
| 设备级 M0 | 22 | 11 | 11 |
| 设备级 M1.5 | 7 | **4** | **3** |
| 应用级 | 21 | **0** | 5（另 discovered 16） |
