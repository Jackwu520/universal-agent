# Mobile M1 第一阶段：最小写操作设计审查

> 状态：**只读审查，未改一行代码**。实施需你批准（文末 3 个决策点）。
> 基线：`94d513a`（M0 真机验收完成，SEA-AL10 / Android 10 / 1080×2340 / USB）。

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 要改 Runtime 吗 | **不用，一行都不改**。`build_mobile_tools()` 已是装配入口，加两个 ToolDefinition 即可 |
| 要改 config 吗 | **不用**。没有新的环境相关字符串（坐标/键名都不是配置） |
| 新增文件 | `worlds/mobile/verify.py`（判定逻辑，纯函数）+ 2 个测试文件；其余在 `caps.py`/`adb.py`/`fake.py` 内扩展 |
| 核心难点 | 不是"怎么点"，是**"点了之后凭什么说成功了"**——下面 §4 给出判定树 |
| 最大的风险 | `press_key(home)` 的验证需要一个"桌面组件"基准，本机 `resolve-activity` **尚未验证**（探测时手机已断开），见 §8 R1 |

---

## 1. 现有代码事实核对（不是按文件名猜的）

| 事实 | 位置 | 对 M1 的影响 |
|---|---|---|
| `MobileStore` 只有三个 async 只读方法 | `caps.py` `class MobileStore` | 需要加 `tap` / `press_key` 两个方法 |
| 观察是 async 现场抓，**没有缓存** | `adb.py` `observe()` | 前后对比必须各抓一次真实快照，不能用缓存冒充 |
| 动作有统一的三段式（执行→校验期望→ActionResult） | `home/caps.py` `act()` | 直接照搬这个模式，写操作不发明第二种结果形态 |
| `ActionStatus` 是**闭集五态** | `tools/types.py` | 不能加第 6 态；"验证不足"必须用现有五态 + 字段表达 |
| `Policy.check(tool, arguments, danger)`，规则只匹配**工具名与参数** | `policy/permission.py` | 无法按"当前前台包名"做规则匹配（那不在参数里）→ §6 |
| `READONLY` 拒绝非 READ；`ASK` 下非 READ 逐个问 | `policy/permission.py` `_by_mode` | 写操作标 `WRITE` 后，只读模式自动拦住，不需要额外代码 |
| `always_confirm=True` 会绕过"本 turn 内记住批准" | `tools/executor.py` | 本批动作**不用**它（tap 不该每次重问） |
| `Rule` 支持 `argument` + `value_pattern` 的 glob | `policy/permission.py` `Rule.matches` | 将来可做"特定参数值才问"，但包名不在参数里 |

**一句话**：能力层已经有一套"执行→验证→ActionResult"的成熟形态，M1 要做的是**把"验证"从设备的回报换成屏幕的对比**，而不是新造一套。

---

## 2. Q1：三个动作如何定义 Capability 与 Tool

### 2.1 Store 侧（只做动作，不做判断）

```python
class MobileStore(Protocol):
    # ... M0 的三个只读方法保持不变 ...
    async def tap(self, x: int, y: int) -> None: ...
    async def press_key(self, key: KeyName) -> None: ...   # KeyName = Literal["back", "home"]
```

两个方法都**只负责"把命令送达"**，不返回状态、不做验证。理由与 Home 一致：
store 不知道"成功"是什么意思，它只知道 adb 有没有接受这条命令。

### 2.2 Capability 侧（组合 + 校验）

```python
class TapArgs(BaseModel):
    x: int = Field(ge=0, le=20_000, description="屏幕像素 x；先 mobile_observe 拿分辨率")
    y: int = Field(ge=0, le=20_000, description="屏幕像素 y")

class KeyArgs(BaseModel):
    key: Literal["back", "home"] = Field(description="back=返回，home=回桌面")
```

| Tool | danger | 说明 |
|---|---|---|
| `mobile_tap` | `WRITE` | 点一处坐标。参数只有两个整数 |
| `mobile_press_key` | `WRITE` | `key` 是**枚举**，不是字符串键码 |

`world="mobile"`、`output_model=MobileSnapshot`（与 `mobile_observe` 同构：动作后的世界长什么样）。
`target_type=None`——手机没有"实体"概念，硬塞一个 `target_type` 只会让它看起来像 Home。

### 2.3 为什么不做 `tap_node(index)`

scope 里只批了 `tap(x, y)`，我按 scope 执行。但要说清楚代价：
坐标由模型从 `bounds` 自己算中心点，算错就是点歪——**这是 M1 最可能出问题的地方**。
建议 M1.1 加一个 `mobile_tap(index=…)`（用快照里的序号），坐标换算交给代码。见决策点 **D2**。

---

## 3. Q2：如何复用现有 ActionResult 五态与 ToolOutcome

不新增任何结果类型，映射如下（与 Home 完全同构，模型不需要学第二套）：

| 场景 | status | is_error | code | value |
|---|---|---|---|---|
| 观察到界面变化（前台变 / 节点变） | `SUCCEEDED` | false | None | 动作后的快照 |
| 命令送达但界面无变化，且命中可点控件 | `MISMATCH` | true | `TOOL_FAILED` | 动作后的快照 |
| 按 home 后前台不是桌面 | `MISMATCH` | true | `TOOL_FAILED` | 动作后的快照 |
| 点在空白处（本就不该有反应） | `SUCCEEDED` | false | None | 动作后的快照 |
| 坐标越界 / 屏幕尺寸未知 | `FAILED` | true | `TOOL_FAILED` | None |
| 设备断开 / 未授权 | `UNREACHABLE` | true | `TOOL_FAILED` | None |
| adb 超时 | `TIMEOUT` | true | `TOOL_FAILED` | None |
| adb 其它错误 | `FAILED` | true | `TOOL_FAILED` | None |

后四行直接复用 `adb.py` 已有的 `MobileError(status, message)` → `_failure()` 翻译，
**M0 写的映射一行不改**。

`action.target` 用 `"mobile:<serial>"`（不是坐标）——模型可能同时管着两台设备，
target 要能回答"是哪台机器上发生的"。

---

## 4. Q3 + Q4：如何验证，以及如何避免假的 MISMATCH

### 4.1 三段式 + 一段等待

```
before = store.observe()          # 真实快照（含节点 bounds）
store.tap(x, y)                   # 只送达
await settle()                    # 250ms 起步、最多 2.5s，前台变了就提前结束
after = store.observe()           # 再抓一次真实快照
→ verify(before, after, action, target) → ActionStatus
```

`settle()` 的关键是**不能只 sleep 一个固定值**：慢机器上 300ms 不够，快机器上白等 2s。
实现：每 250ms 看一次前台（`dumpsys window`，约 200ms），变了就停；上限 2.5s。
但 `observe()` 是唯一观察者（不新增 `foreground()` 到 Protocol），所以 settle 用
"轻量前台探测"这一步只能由 **store 内部**做，capability 只拿到 `after`。

> 折中方案（我选这个）：settle 在 store 里做——`tap()` 返回时保证"界面已经稳定下来"
> （前台连续两次相同，或 2.5s 到期）。capability 不需要知道 settle 的存在，
> 它只做 before/after 对比。这样 Protocol 仍然只有 `observe` 一个观察者。

### 4.2 判定树（Q4 的核心）

三个信号：

- `fg_changed`：`before.foreground.component != after.foreground.component`
- `nodes_changed`：节点指纹变化（`(text, resource_id, bounds)` 多重集排序后的哈希）
- `hit`：`(x, y)` 落在 **before** 快照里某个 `clickable=True and enabled=True` 节点的 bounds 内

**tap**

```
if fg_changed or nodes_changed        → SUCCEEDED  (evidence = "screen_changed")
elif hit is not None                  → MISMATCH   ("命中可点控件「WLAN」，但界面没有变化")
else                                  → SUCCEEDED  (evidence = "inert_target")
                                        detail: 该位置没有可交互控件，未变化与预期一致
```

这就是"避免错误 MISMATCH"的答案：**用"这一点本来该不该有反应"来区分**，
而不是一律当成失败，也不是一律当成成功。点在空白处的 no-op 是**可验证的预期状态**，
不是"无法判断"。

**press_key(home)** —— 有明确的期望状态（前台应该是桌面），所以判定更强：

```
if after.fg.package == home_package        → SUCCEEDED  (evidence = "home_reached")
elif fg_changed                            → MISMATCH   ("按了 home，前台是 X 不是桌面")
elif before.fg.package == home_package     → SUCCEEDED  ("已在桌面，无变化符合预期")
else                                       → 验证不足（见 4.3）
```

`home_package` 由 `cmd package resolve-activity --brief -a android.intent.action.MAIN
-c android.intent.category.HOME` 解析（固定 argv，只读），结果缓存在 store 里。
这是通用做法：不硬编码 `com.huawei.android.launcher`（换台机器就失效）。

**press_key(back)** —— 期望"离开当前界面"，但没有一个可命名的目标：

```
if fg_changed or nodes_changed   → SUCCEEDED  (evidence = "screen_changed")
elif before.fg.package == home_package → SUCCEEDED ("已在桌面，返回无操作")
else                             → 验证不足（见 4.3）
```

### 4.3 "验证不足"怎么表达（需要你定，D1）

闭集五态里没有一个叫"我不知道"。三个候选：

| 方案 | 语义 | 风险 |
|---|---|---|
| **A. `MISMATCH` + `detail="命令已执行，但无法确认效果：…"`**（我推荐） | 宁可让模型怀疑，也不谎报成功 | 语义略重（实际可能是成功的 no-op） |
| B. `SUCCEEDED` + `detail="未观察到变化"` | 不误报失败 | **违反"不得伪装成功"** |
| C. `SUCCEEDED` + `verification="insufficient"` 字段 | 信息最全 | 模型很可能只读 status，等于 B |

我倾向 **A**，并在 `value` 里加 `verification: "insufficient"` 让前端/日志可区分。
理由是这条分支本来就罕见（只在桌面组件解析失败时出现），而**谎报成功比误报失败更贵**：
模型会继续往下走，用户看到的是"点了但没反应"。

---

## 5. Q5：坐标校验

三层，缺一层就会有一次点歪：

1. **类型层**：`x: int`（pydantic 会把 `"540; rm -rf /"` 直接判成 422，进不到执行层）；
2. **范围层**：`ge=0, le=20_000`——挡住负数与天文数字，避免把 `-1` 当成"屏幕外一点"；
3. **设备层**：拿 `before.device.width/height` 比对，越界 → `FAILED` + 明确写出实际分辨率。
   同时挡掉"屏幕尺寸未知"的情况（`width is None` → `FAILED`，不猜）。

错误信息要能自纠：

```
坐标 (1200, 400) 超出屏幕范围 1080x2340。请先用 mobile_observe 确认分辨率与控件 bounds。
```

**`FAILED` 而不是 `UNREACHABLE`**：坐标错了重试同样的调用没用，模型应该改参数，不是等设备。

---

## 6. Q6：写操作是否接入 Policy

**接入，方式是"声明等级"，不加任何旁路代码。**

- 两个工具标 `DangerLevel.WRITE`：
  - `PermissionMode.READONLY` → 自动 DENY（`_by_mode` 现有逻辑，零代码）；
  - `PermissionMode.ASK` → 每个新工具名第一次调用问一次（`remember_approvals=True` 时同 turn 内复用）；
  - `ALLOW` → 直接执行。
- **不用 `always_confirm`**：tap 是"人按屏幕"，每次重问会让三步任务弹三次窗。
- 不加默认 allow 规则：那等于给 `mobile_*` 开白名单，违背"不绕过现有 Policy"。

真机验收我会用 `PermissionMode.ALLOW`（`UA_PERMISSION=allow`）。这是**在策略允许的范围内
选择更宽的档位**，不是绕过——工具本身仍然带着 WRITE，谁把它放进 READONLY 就会被拦。

**M2 的遗留问题（现在不做）**：想实现"支付类 App 里的点击强制审批"，
需要把当前前台包名放进 arguments 才能被 `Rule` 匹配（`Rule` 只看参数）。
那是一次接口改动，等真有需求再说。

---

## 7. Q7：如何保证 Agent 传不了任意 shell 命令

不是靠过滤，是靠**类型上就不存在那个形状**：

| 输入 | 类型 | 到达 adb 的方式 |
|---|---|---|
| 坐标 | `int` | `["shell", "input", "tap", str(x), str(y)]`，两个元素由 int 格式化 |
| 键名 | `Literal["back","home"]` | 查表 `{"back": "4", "home": "3"}`，得到固定字符串 |

- 没有任何参数是"一段命令"；
- `create_subprocess_exec(*argv)`，全程无 shell；
- `input tap` / `input keyevent` 的 argv 长度固定，不存在拼接；
- 即便模型传 `"540 && reboot"`，pydantic 在 `int` 转换时就会拒绝（422，`TOOL_INVALID_ARGUMENTS`）。

测试会用 `x="540; reboot"` 直接打工具层，断言得到参数错误而不是执行。

---

## 8. Q8：是否需要改 Runtime

**不需要。** 具体核对：

- `runtime.py` 的 mobile 分支现在调 `build_mobile_tools(store)`；
- M1 只是在 `build_mobile_tools()` 返回的列表里多两个 `ToolDefinition`；
- 装配点、store 构造、`Runtime.__init__` 签名、`close()` 全部不动；
- 不需要新配置项（坐标/键名不是环境相关的东西，settle 超时是常量）。

**唯一"动到现有文件"的地方**：`caps.py`（加 Protocol 方法 + 两个工具）、`adb.py`（加两条 argv 构造）、
`fake.py`（加两个方法 + 让假手机能"点击后换屏"）。这三处都在 Mobile World 内部。

---

## 9. 新增 `verify.py`：为什么值得单独一个文件

判定树是**纯函数**（输入两个快照 + 目标，输出 `(status, evidence, detail)`），
和 `dump.py` 一样的理由：它是唯一能穷举测试的部分，不该埋在 handler 里。

```python
def verify_tap(before, after, x, y) -> Verdict
def verify_home(before, after, home_package) -> Verdict
def verify_back(before, after, home_package) -> Verdict
def node_fingerprint(nodes) -> str
def hit_test(nodes, x, y) -> UiNode | None
```

这样"点到空白 / 点到可点控件 / 前台变化 / 节点变化 / 已在桌面"这 5 种组合
可以不用真机、不用 adb 全部覆盖——真机只负责证明"整条链路通"，不负责证明"每条分支对"。

---

## 10. 测试计划（预计 +14 例）

| 层 | 文件 | 用例 |
|---|---|---|
| 纯函数 | `test_mobile_verify.py`（新，约 8 例） | 前台变 / 节点变 / 命中可点但无变化 / 点空白 / home 到达 / home 到错 App / 已在桌面 / 桌面未知 |
| 契约 | `test_mobile_caps.py`（+4） | 越界坐标 → FAILED 含分辨率；设备断开 → UNREACHABLE；超时 → TIMEOUT；`x="540; reboot"` → 参数错误 |
| 适配器 | `test_mobile_adb.py`（+2） | argv 精确等于 `["shell","input","tap","540","1200"]` / `["shell","input","keyevent","4"]`；无效键名无法构造 |

真机（`scripts/mobile_probe.py` 加 `--write` 分支，或单独脚本）：
桌面 → tap 设置 → 观察 → back → 观察 → 拔线 → UNREACHABLE，附截图。

---

## 11. 真机验收步骤（你说手机断开了，需要重新插上）

| 步 | 动作 | 判据 | 证据 |
|---|---|---|---|
| 1 | `mobile_observe` | 前台是桌面，节点里含"设置" | 快照 + 截图 |
| 2 | `mobile_tap` 设置图标中心 | `SUCCEEDED`，`evidence=screen_changed` | 动作前后快照 |
| 3 | `mobile_observe` | 前台 = `com.android.settings/...` | 快照 |
| 4 | `mobile_press_key(back)` | `SUCCEEDED` | 快照 |
| 5 | `mobile_observe` | 前台回到桌面 | 快照 |
| 6 | 拔线后 `mobile_tap` | `UNREACHABLE`，不崩溃不超时 | 错误文本 |

第 2 步的坐标从第 1 步快照里"设置"节点的 bounds 算中心——**不硬编码 540/1200**。

---

## 12. 风险与未决

**R1（最高）**：`press_key(home)` 的验证依赖 `cmd package resolve-activity`。这是 Android 7+
的标准命令，但**本机 EMUI 10 上还没验证过**（探测时手机已断开）。
若它失效，home 只能退化成"前台是否变化"，判定强度下降，并且"已在桌面"分支无法确认。
→ 实施后第一步就是插上手机跑这条命令，跑不通我会回来报告而不是硬套。

**R2**：`uiautomator dump` 本身要 1~1.5s，一次 tap 的验证要抓两次快照 → 单次操作约 3s。
三步任务 ≈ 10s。可接受，但要写进工具描述，避免模型以为"点了立刻就好"。

**R3**：Toast、涟漪、输入法弹起这类"瞬时或局部变化"可能抓不到 → 会被判成
"命中可点控件但无变化"（MISMATCH）。缓解：settle 最长 2.5s + 节点指纹包含 `class`，
但仍不完美。这一点必须在工具描述里写清楚。

**R4**：坐标由模型计算，可能点偏。缓解：错误信息里回传"你点的是什么位置、那里有什么"，
让模型能自我纠正（而不是只回一个 failed）。

---

## 13. 需要你拍板的三个点

**D1 — "验证不足"用哪种编码？**
A. `MISMATCH` + `detail` 明说无法确认（推荐，宁可误报失败不谎报成功）
B. `SUCCEEDED` + `detail` 说明未观察到变化
C. 加 `verification` 字段但仍报 `SUCCEEDED`

**D2 — 要不要同时提供 `mobile_tap(index=…)`？**
scope 只有 `tap(x, y)`。但坐标由模型算是 M1 最易错的环节。
建议：**本批不加**，先按 scope 跑通；如果真机上出现点歪，再作为 M1.1 加（不动架构）。

**D3 — 验收时的权限档位**
建议用 `PermissionMode.ALLOW` 跑（避免三步任务弹三次窗）。
若你希望看到审批流的效果，我就用 `ASK`，并在报告里贴出审批事件。

---

批准后我按这个顺序实施：
`verify.py`（纯函数 + 8 例）→ `caps.py` 两个工具 → `adb.py` 两条 argv → `fake.py` 可换屏
→ 适配器用例 → 真机 6 步验收 → 报告 + commit。
