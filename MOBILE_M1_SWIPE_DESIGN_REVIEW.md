# Mobile M1 第二阶段：Swipe 设计审查

> 状态：**设计已批准（2026-12-04），按 §10 决策记录实施**。前文若与 §10 冲突，以 §10 为准。
> 基线：`bcb2f8b`（M1 第一写操作完成，SEA-AL10 / Android 10 / 1080×2340 / USB）。
> 本阶段范围：只加 `mobile_swipe` 一个工具。不做 `input_text`、`launch_app`、多指/曲线手势。

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 要改 Runtime / config / Policy 吗 | **都不用，一行不改**。`build_mobile_tools()` 已是装配入口，加一个 `ToolDefinition` 即可 |
| 要改 `ActionStatus` 吗 | **不用**。五态够用，理由见 §4.6；三轴表达见 §4.7 |
| 会不会动到共享类型 | `Verification` 加两个值 `no_movement` / `insufficient_evidence`（**已批准**，D1）。它是 Mobile 包内 Literal，`ActionStatus` 与 `ActionResult` 一个字不改 |
| 新增文件 | 无新模块；`verify.py` 加判定函数、`adb.py` 加一条 argv、`caps.py` 加参数模型与工具、`fake.py` 加可滚动样本；另加验收脚本 |
| 核心难点 | 不是"怎么划"，是**"划完凭什么说是滚动成功"**——`mobile_observe` 只有 UI 树，没有滚动容器状态、没有滚动位置、没有像素 |
| 最大的认知风险 | **UI 树变化 ≠ 滚动**。通知栏被拉下来、Toast 弹出、图片网格加载新图，都会让树变化，但都不是滚动 |
| 最大的能力空洞 | **纯图片网格（相册）可能根本没有可比较的节点**，这时无论怎么划，UI 树都给不出证据（§9 R4） |
| 一个必须提前说的诚实结论 | **"已到底部"无法从 UI 树证明**。能证明的只有"内容没有位移"，原因至少两种（已到边界 / 手势未被识别）。我不打算把猜测写成结论（§4.5） |

---

## 1. 现有代码事实核对

不是按文件名猜的，逐处读过：

| 事实 | 位置 | 对 swipe 的影响 |
|---|---|---|
| `MobileStore` 已有 `tap` / `press_key`，都只"送达"不判断 | `caps.py:57` | 加 `swipe` 遵循同一形状，不发明第四种 |
| 写操作的统一流程是 `observe → 动作 → observe → verify → ActionResult` | `caps.py:294` `tap()` | swipe 照抄，只换判定函数 |
| `_settle()` 靠**前台连续两次相同**判断界面稳定 | `adb.py:244` | **对滑动无效**：滚列表时前台根本不变，它会提前返回，抓到 fling 中途的画面（§3.2） |
| `UiNode` 有 `scrollable` 字段 | `model.py:91` | 可以判断"这一划到底落在可滚动容器里没有" |
| `dump.py` 会把**没有文字但 `scrollable=true`** 的容器保留下来 | `dump.py:147` `_is_worth_keeping` | 关键：`RecyclerView` 这类容器虽然没文字，但会进 `nodes`，否则连"这里能滚"都判断不了 |
| 节点有 `bounds`，`index` 是过滤后的序号 | `model.py:86` | 位移测量只能靠 bounds；`index` 会随滚动整体后移，绝不能进指纹 |
| `node_fingerprint` 已按 `(text, desc, resource_id, class, bounds)` 排序哈希 | `verify.py:53` | 可以直接复用：滑动的"内容变了没有"就是它 |
| `hit_test` 取**面积最小**的最内层可点控件 | `verify.py:67` | 与 swipe 无关，但"取最内层"的思路对"取最具体的可滚动容器"同样适用 |
| `ActionStatus` 是闭集五态，被 Home/Computer 共用 | `tools/types.py:29` | 不能加第六态 |
| `_action_outcome` 输出三段：做了什么 / 凭什么这么判 / 现在什么样 | `caps.py:218` | swipe 复用，模型不需要学新格式 |
| `adb input swipe` 的 argv 完全静态可行 | — | `["shell","input","swipe","x1","y1","x2","y2","ms"]`，7 个固定元素 |
| `_probe()` 已在每个动作前确认设备在线 | `adb.py:270` | swipe 直接复用，断连在动作前就报 `UNREACHABLE` |

一句话：**能力层已经有一套"执行 → 验证 → ActionResult"的成熟形态，swipe 要做的是换一个判定函数，不是新造一套。**

---

## 2. 建议接口与参数

### 2.1 Store 侧

```python
class MobileStore(Protocol):
    # ... 现有方法不变 ...
    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int
    ) -> SwipeDelivery: ...
```

**为什么不返回 `None`（D2 决定的）**：`input swipe` 之后内容可能还在惯性滚动，
而 capability 只拿到一个 `after` 快照，无法分辨"这是最终画面"还是"这是 fling 中途"。
所以 store 返回一个只说事实的小对象：

```python
class SwipeDelivery(BaseModel):
    stable: bool        # 内容是否已静止（连续两次 dump 一致）
    waited_ms: int      # 实际等了多久
    samples: int        # 采了几次 dump
```

注意它**仍然不判断成败**：`stable=True` 只是"我看到了静止"，不是"滑动成功"。
它能做的唯一判断——`stable=False` 时该说"证据不可信"——由 capability/verify 做。
除此之外的验证逻辑仍全在 capability 层，不会被劈到适配器里。

### 2.2 Capability 侧参数

```python
class SwipeArgs(BaseModel):
    start_x: int = Field(ge=0, le=20_000, description="滑动起点 x（像素）；先 mobile_observe 拿分辨率和 bounds")
    start_y: int = Field(ge=0, le=20_000, description="滑动起点 y（像素）")
    end_x:   int = Field(ge=0, le=20_000, description="滑动终点 x（像素）")
    end_y:   int = Field(ge=0, le=20_000, description="滑动终点 y（像素）")
    duration_ms: int = Field(default=300, ge=100, le=1500, description="手势时长（毫秒），100–1500，默认 300")
```

**为什么 `duration_ms` 必须有上下限（不只是"合理"）**

| 取值 | 实际行为 | 后果 |
|---|---|---|
| 省略 duration | Android 的 `input swipe` 把时长当 0ms，等价一次**高速 fling** | 位移由惯性决定，模型无法预测自己划了多远。所以我们**永远显式传值**，不让它走默认 |
| < 100ms | 速度极快，惯性巨大（一次能滚过整屏） | 模型以为"划一屏"，实际滚了五屏；验证里的位移也会远超预期 |
| 100–1500ms | 可控拖拽 | 正常区间 |
| > 1500ms | 手势持续过久 | 位移变慢、用户可感知卡顿；部分 ROM / 列表（可拖拽排序）会把它当成长按拖动 |

上限 1500 还有第二个作用：**它保证 `input swipe` 自己不会撑爆工具超时**。
`_run` 的默认超时是 10s，1500ms 的滑动 + 一次 dump 仍在预算内，所以 swipe 不会"自己把自己超时"。

默认 300ms 是 Android `input` 的常见取值，也是"一次自然的快速滑动"。真机上我会用 300 和 600
各跑一次对比惯性长度，必要时再调默认值（§8 步骤 2）。

### 2.3 为什么坐标是 4 个 int 而不是 (x, y, dx, dy) 或方向枚举

- `(dx, dy)` 看不出落点，而落点决定"这一划落在哪个容器里"，验证必须知道它；
- 方向枚举（`up/down/left/right`）会逼代码自己算起点终点（从容器中心？从屏幕中心？），
  模型反而失去了"从这一行的位置往上划"的能力。

四个绝对坐标最笨，但信息最全。

### 2.4 工具声明

| 项 | 值 |
|---|---|
| name | `mobile_swipe` |
| danger | `DangerLevel.WRITE`（与 tap 同级；`READONLY` 模式下被现有 `_by_mode` 自动拒绝，零代码） |
| world | `"mobile"` |
| timeout_s | `120.0`（实际耗时约 4–6s，余量给慢设备） |
| output_model | `SwipeSnapshot`（`ActionSnapshot` 的子类，多两个字段：`stable`、`movement`；tap/press_key 仍用 `ActionSnapshot`，不受影响） |
| concurrency_safe | 默认 `False`（对同一台设备并发滑动的结果不可解释） |

---

## 3. ADB 层设计

### 3.1 命令构造：仍然"在表达能力上就没有那个形状"

```python
async def swipe(self, start_x, start_y, end_x, end_y, duration_ms) -> None:
    await self._probe()
    await self._run([
        "shell", "input", "swipe",
        str(int(start_x)), str(int(start_y)),
        str(int(end_x)), str(int(end_y)),
        str(int(duration_ms)),
    ])
    await self._settle_content()
```

- `create_subprocess_exec(*argv)`，全程无 shell，无 `shell=True`；
- 五个数字都先 `int()` 再 `str()`：即便运行时被塞进 `300.0`，也不会变成 `"300.0"`
  （`input` 会把 `300.0` 当非法参数，而这是一个**只有到真机才暴露**的坑）；
- 没有任何参数是"一段命令"，argv 长度恒为 7；
- 负坐标在参数层就被 `ge=0` 拦住；即便绕过，`input` 会把 `-1` 当选项解析——所以 store 里
  再加一道 `int()` + 断言非负是必要的第二层（我倾向在 `_check_swipe` 里已经挡住，store 只做类型归一）。

**为什么不考虑 `input roll`**：它是轨迹球事件，不是触摸事件，绝大多数应用（含系统设置）不响应。
**为什么不考虑 `input motionevent DOWN/MOVE/UP` 组合**：需要多次 adb 往返，
每次往返 100–300ms，拼出来的"手势"时间是断的，速度曲线完全失真，比 `input swipe` 更不可控。
多指/曲线手势同样不在本阶段。

### 3.2 滑动后的等待：**必须换一套，不能复用 `_settle()`**

这是本阶段最容易写错的一处。

`_settle()` 的判据是"前台连续两次相同"。滚动列表时前台**一次都不会变**，
所以它会在 0.35s（起步）+ 0.35s（第一次比较）后直接返回——而 `input swipe` 的**惯性**
在这台机器上可以持续 1–2s。结果是 `after` 快照抓在 fling 中途：

- 位移量测出个半截（比真实值小）；
- 更糟的是紧接着一次 `mobile_observe` 会看到不同的内容，模型会以为"界面自己又动了"。

所以给 swipe 单独一个"内容稳定"等待：

```python
_SCROLL_SETTLE_STEP_S = 0.25
_SCROLL_SETTLE_MAX_S  = 3.0

async def _settle_content(self) -> None:
    """滑动后等内容停住：惯性期间前台不变，只能看内容本身。"""
    deadline = time.monotonic() + _SCROLL_SETTLE_MAX_S
    previous: str | None = None
    while True:
        xml = await self._dump_xml_safely()      # 失败返回 None，不抛
        if xml is not None:
            if previous is not None and xml == previous:
                return                            # 连续两次内容一致 → 停住了
            previous = xml
        if time.monotonic() >= deadline:
            return                                # 到点也返回：交给后面的判定说实话
        await asyncio.sleep(_SCROLL_SETTLE_STEP_S)
```

比较的是**原始 XML 字符串**，不是解析后的节点列表：滚动时 `bounds` 变、文本不变，
XML 一定能反映出来；而解析 60 个节点纯属浪费（一次 dump 1~2s，解析也要几十毫秒）。

**代价要如实说**：一次 swipe 的真实耗时 ≈ `before dump(1.2s) + 手势(0.3s) + settle(2 次 dump ≈ 2.4s) + after dump(1.2s)` ≈ **5s**，
比 tap 的 3s 更慢。所以工具描述里必须写"滑动较慢（约 5 秒）"，否则模型会连发十次划动，
一个 50 秒的回合就这么没了。

> D2 会让你选"内容稳定等待"还是"固定 sleep 500ms"。我推荐前者，理由在 §9 R1。

### 3.3 超时与断连

| 情况 | 路径 | 结果 |
|---|---|---|
| 动作前设备不在 | `_probe()` | `UNREACHABLE`，消息里带当前已连接设备列表 |
| 滑动中断线 | `_classify` 命中 `error: closed` | `UNREACHABLE`（不是 FAILED） |
| 滑动卡住 | `_run` 的 `wait_for` 超时 | `TIMEOUT`，"结果未知"，不假设成功也不假设失败 |
| 滑动成功但之后观察失败 | 第二次 `observe()` 抛错 | 整个工具报 `UNREACHABLE`/`TIMEOUT`，**不返回半真半假的 ActionSnapshot** |
| `uiautomator dump` 在动画中失败 | `_dump_xml_safely` | settle 期间吞掉（继续等）；`observe()` 期间正常抛出（这是真错误） |

最后一行值得单独说：`uiautomator dump` 内部会等界面 idle，界面在 fling 中时它可能返回
`null root node` 或超时。**在 settle 期间这是预期内的**，不该把一次成功的滑动变成错误。

---

## 4. 验证语义（本阶段的核心）

### 4.1 为什么"UI 树变了"不能算滑动成功

现有 `verify_tap` 的第一条判据是"界面变了 → confirmed"。这条规则对滑动是**错的**，因为：

| 现象 | 树变了？ | 是滑动吗 |
|---|---|---|
| 列表向上滚了 400px | 是 | 是 |
| 从顶部边缘下拉，通知栏弹出 | 是（整屏换掉） | 不是，是系统手势 |
| 列表滑动时恰好来了一条通知 / Toast | 是（多一个节点） | 不是 |
| 图片网格滚了一屏，但所有 item 都没有文字 | **否** | **是** |
| 列表到底，再滑一次，回弹 | 通常否（回弹后还原） | 划了，但没滚动 |

第二行是最危险的：如果沿用 tap 的规则，**拉下通知栏会被判成"滑动成功"**。

所以要引入一个 tap 用不到的判据：**内容位移（displacement）**。

### 4.2 三个信号

| 信号 | 怎么算 | 回答什么问题 |
|---|---|---|
| `fg_changed` | 前台组件变了 | 这一划是不是把界面**换掉**了（系统手势、页面跳转） |
| `shift` | 同一批节点在前后两次快照里的 **bounds 位移中位数** | 内容是不是**整体挪了**，朝哪个方向、挪了多少 |
| `scrollable_at_start` | 起点落在某个 `scrollable=True` 节点的 bounds 内 | 这一划**有没有落在能滚的东西上** |

第三个信号依赖 `dump.py` 保留无文字的 `scrollable` 容器（已确认，`dump.py:147`）。
判断用**起点包含**而不是"手势包围盒相交"：触摸事件是派发给按下位置的那个 view 的，
用包围盒会让"屏幕被一个全屏 RecyclerView 铺满"变成永远为真。

### 4.3 位移测量算法（纯函数，~40 行）

```python
def content_shift(before: MobileSnapshot, after: MobileSnapshot) -> Shift:
    """把两次快照里"还是同一个东西"的节点配对，求位移中位数。"""
    def key(node: UiNode) -> tuple[str, str, str]:
        # bounds 会随滚动改变、index 会整体后移，两者都不能进 key。
        return (node.resource_id, node.text, node.desc or node.class_name)

    before_map: dict[key, list[tuple[int, int]]] = defaultdict(list)   # key → [(x1, y1)]
    after_map:  dict[key, list[tuple[int, int]]] = defaultdict(list)
    ...

    shifts: list[tuple[int, int]] = []
    for k, bv in before_map.items():
        av = after_map.get(k)
        if av is None or len(av) != len(bv):
            continue          # 数量不一致 = 有同名的进出，配对不可靠，放弃这一组
        for (bx, by), (ax, ay) in zip(sorted(bv), sorted(av)):
            shifts.append((ax - bx, ay - by))

    matched = len(shifts)
    dx = median(s[0] for s in shifts) if matched else 0
    dy = median(s[1] for s in shifts) if matched else 0
    return Shift(matched=matched, dx=dx, dy=dy)
```

三个设计选择，每个都有代价：

1. **用中位数不用均值**：列表顶部进来一个新行时，配对会整体错位一位，
   均值会被一两个离谱值带偏，中位数不会。
2. **数量不等就放弃这一组**：同名节点（比如两个"WLAN"）在滚动中进出时，
   按 y 排序配对会得到两个方向相反的位移，这种"证据"不如不要。
3. **要求 `matched >= 2`**：只有一个节点位移 400px，可能是某一行自己重排了；
   两个以上节点同向同幅位移，才是"整块内容在动"。

阈值：`_MIN_SHIFT_PX = 24`（约 8dp）。低于它视为噪声——回弹、布局重排、滚动条出现都会产生几像素位移。

**这个算法有一个硬限制**：它只能测"还是同一个东西"的节点。整屏换掉（翻页）时
`matched` 会是 0，测不出位移——那种情况走"内容替换"分支（§4.4 第 3 行）。

### 4.4 判定树（按 §10 D1/D2 定稿）

```
gesture: (sx,sy) → (ex,ey)
finger_delta  = (ex-sx, ey-sy)                         # 手指方向
axis          = "x" if |dx| > |dy| else "y"            # 主方向
expected_sign = +1 if finger_delta[axis] > 0 else -1   # 内容跟着手指走（直接操纵）
shift         = content_shift(before, after)
measurable    = shift.matched >= 2                     # 能不能"测"，与"动没动"是两件事

① fg_changed
      → MISMATCH / unexpected_screen
        "滑动后前台变成 X：这一划被系统当成了返回/切页手势，不是滚动"

② not stable（settle 到点仍未静止，D2）
      → MISMATCH / insufficient_evidence
        "界面在 3.0s 内没有静止（测得中途位移 412px，可能仍在惯性滚动）：
         这份快照不能当作最终状态"

③ measurable 且 |shift| >= 24 且 sign(shift) == expected_sign
      → SUCCEEDED / confirmed / evidence="content_shift"
        "内容沿 y 轴移动 412px，方向与手势一致（列表向下翻了一屏）"

④ measurable 且 |shift| >= 24 但 sign(shift) != expected_sign
      → MISMATCH / insufficient_evidence / evidence="reverse_shift"
        "内容朝反方向移动 120px：通常是回弹或页面自身刷新，方向对不上，不能算滚动"

⑤ measurable 且 |shift| < 24（含恰好 0）
      → MISMATCH / no_movement / evidence="no_movement"
        "内容测过、没动：① 已到列表边界（正常结果）② 手势未被识别。
         不要连续重发同方向滑动，先 mobile_observe 看首尾项"

⑥ 不 measurable（matched < 2），且指纹未变、起点不在可滚动容器内
      → SUCCEEDED / inert_target / evidence="inert_target"
        "起点区域没有标记为可滚动的容器，界面也没变，与"本来就滚不动"一致"

⑦ 不 measurable，且指纹未变、起点在可滚动容器内
      → MISMATCH / insufficient_evidence / evidence="insufficient_evidence"
        "**无法测量**：只有 1 个可匹配节点，判断不了内容有没有移动。
         这不是"没动"，是"测不出""

⑧ 不 measurable，但整屏内容被换掉（前后无共同节点）
      → SUCCEEDED / confirmed / evidence="content_replaced"
        "整屏内容被替换（翻页或大跨度滚动）；位移测不出，但变化量级是"整屏""

⑨ 不 measurable，指纹变了但不是整屏替换
      → MISMATCH / insufficient_evidence / evidence="inconclusive_change"
        "界面有变化，但既测不出位移、也不是整屏替换：变化可能来自 Toast/刷新"
```

⑦ 与 ⑤ 的分界是本次实施最要紧的一条：**"测了没动"与"根本测不出"必须分开**。
把后者写成 `no_movement`，就是在没有测量的情况下断言"没动"——这正是 D1 禁止的事。

**方向约定要说死，这是最容易写反的一处**：手指往上划（`sy > ey`），内容**跟着手指往上走**，
所以节点的 `y` 变小 —— 位移与手势**同号**。写反的后果很隐蔽：真机上"往上划"会被判成
"内容朝反方向移动"，于是每一次正常滚动都报 `insufficient`，而离线测试如果也按同一个错约定写，
两边一起错、测试全绿。所以纯函数用例里我会专门有一条 `test_swipe_direction_matches_finger`，
断言"手指上移 → dy 为负 → confirmed"，并**故意**留一条反方向用例证明反向会被拒。

（容易混淆的是"滚动偏移量"：它和内容位移符号相反。我们只测内容位移，不测偏移量。）

⑤ 与 ⑦ 是整棵树里最容易混淆的两支，也是最容易"看起来都对"的两支，单独列出判据：
**⑤ 的前提是"测过"（`matched >= 2`），⑦ 的前提是"没测成"（`matched < 2`）。**

### 4.5 六种场景逐个对照（对应你列的清单）

| 你列的场景 | 观察到的证据 | status | verification | 对模型意味着什么 |
|---|---|---|---|---|
| 列表成功滚动，内容变化 | 共享节点整体位移、方向对 | `SUCCEEDED` | `confirmed` | 继续下一步 |
| 已到底部，再滑内容不变 | **测过**、位移 0；起点在可滚动容器内 | `MISMATCH` | `no_movement` | **不是故障**：大概率到底了，先看首尾项 |
| 在不可滚动区域滑动 | 无位移；起点不在可滚动容器内 | `SUCCEEDED` | `inert_target` | 这里本来就不滚，换个地方划 |
| 图片网格（节点太少） | **测不出**位移 | `MISMATCH` | `insufficient_evidence` | **不是失败**：拿截图人工确认 |
| 滑动期间设备断连 | adb `error: closed` | `UNREACHABLE` | —（无判定） | 去插线，重试同样动作没用 |
| 命令执行超时 | `wait_for` 到期 | `TIMEOUT` | —（无判定） | **结果未知**，先 observe 再决定，别盲目重发 |
| 界面变化，但非本次滑动导致 | 指纹变、位移不足、非整屏替换 | `MISMATCH` | `insufficient_evidence` | 变化不能归因，别把它当成功 |
| 惯性未停（settle 超时） | 3.0s 内两次 dump 不一致 | `MISMATCH` | `insufficient_evidence` | 快照不可信，先 observe 再看 |

**关于"已到底部"我要说清楚一件事**：UI 树里**没有**任何信息能证明"到底了"。
`scrollable` 只说明容器可滚，不说明滚到哪；`uiautomator dump` 不输出滚动位置；
回弹动画结束后内容与原来一模一样。所以：

- 我不会写 `at_boundary` 这个结论——那是把猜测写成事实；
- `no_movement` 陈述的是**事实**（测过、没有位移），detail 里列出**两种可能**并给出下一步；
- 它不是"失败"，在文案上禁止出现"失败"二字（与 M1 第一阶段 `insufficient` 同一规矩）。

### 4.6 为什么不加 `ActionStatus` 第六态

`ActionStatus` 是 Home / Computer / Mobile 共用的**公共契约**，它的五个值分别对应
"五种不同的下一步"。swipe 的所有结局都能映射到现有五态：

| 结局 | 现有五态 | 是否够用 |
|---|---|---|
| 确认滚动 | `SUCCEEDED` | 够 |
| 送达但没位移 | `MISMATCH`（"执行了，观察到的状态不是期望的"） | 够，定义完全吻合 |
| 界面不可滚（本就 no-op） | `SUCCEEDED` | 够，与 tap 点空白同源 |
| 被系统手势截走 | `MISMATCH` | 够 |
| 测不出位移 / 未静止 | `MISMATCH` | 够，与 `verify_back` 的"无法确认"同编码 |
| 断连 / 超时 | `UNREACHABLE` / `TIMEOUT` | 够 |

真正缺的不是"第五态之外的状态"，而是**"凭什么这么判"的标签**——那是 `Verification`
（Mobile 包内类型）的职责。§4.4 只用现有五态，新增的只有两个 `Verification` 值：
`no_movement`（测过、没动）与 `insufficient_evidence`（测不出 / 不可信）。

**一个必须说清的取舍**：`insufficient_evidence` 仍然落在 `MISMATCH` 上，
所以 `is_error=True`。这不是"判定滑动失败"，而是沿用 M1 第一阶段定下的规矩——
**"无法确认"用 MISMATCH 编码，文案禁止说"失败"**。若把它报成 `SUCCEEDED`，
等于把"不知道"当"成功"，正是 M1 D1 明确否掉的选项 B。

### 4.7 三个正交的结论轴（本次实施的硬要求）

过去 `status` 一个字段被迫同时回答三个问题，这是语义混淆的根源。swipe 起把它们拆开，
**任何一轴都不许由另一轴推导**：

| 轴 | 问的问题 | 载体 | 取值 |
|---|---|---|---|
| **① Action Delivery** | 命令送达了吗 | `ActionResult.status` + 工具正文首行 | 已送达 / 送达未知（TIMEOUT）/ 未送达（UNREACHABLE、参数错误） |
| **② Content Movement** | 观察到可测量的内容位移了吗 | `SwipeSnapshot.movement` | `measurable` + `moved` + `axis` + `px` + `direction` + `matched` |
| **③ Task Achievement** | 这次滑动达到目的了吗 | `verification` + 工具正文结论行 | confirmed / no_movement / insufficient_evidence / inert_target / unexpected_screen |

三轴可以出现"反直觉但正确"的组合，例如：

| 组合 | 含义 |
|---|---|
| 送达 ✓ / 位移**测不出** / 结论 `insufficient_evidence` | 图片网格：命令肯定到了，但没证据 |
| 送达 ✓ / 位移 **412px** / 结论 `insufficient_evidence` | 惯性未停：测到位移了，但这份快照不可信 |
| 送达 ✓ / 位移 **0px** / 结论 `no_movement` | 到底了：测过，确实没动 |
| 送达 ✓ / 位移 **0px** / 结论 `inert_target` | 这里本来就不滚 |
| 送达 **未知** / 位移 — / 结论 — | 超时：既不能说动也不能说没动 |

为了让模型一次看明白，工具正文固定成三段（与 `_action_outcome` 的三段式同源）：

```
已从 (540,1800) 滑到 (540,900)，手势 300ms。
① 送达：已送达（adb 接受命令，未报错）
② 位移：测得内容沿 y 轴向上移动 412px（可匹配节点 5 个，阈值 24px，界面已静止）
③ 结论：滚动已确认 —— 方向与手势一致
```

"移动距离"与"位移量"是**两个不同指标**，代码里也必须是两个不同的常量
（`_MIN_GESTURE_DISTANCE_PX = 60` 管手势，`_MIN_CONTENT_SHIFT_PX = 24` 管内容），
绝不共用一个名字——两者量纲相同、语义无关，混用会让"划了 200px 只滚了 10px"被误判成无效手势。

---

## 5. 安全边界

### 5.1 命令注入

不存在。理由与 M1 第一阶段相同：**在类型上没有那个形状**。

| 输入 | 类型 | 到达 adb 的方式 |
|---|---|---|
| 四个坐标 | `int` | 逐个 `str(int(x))` 填进固定 argv |
| 时长 | `int`，`100 ≤ ms ≤ 1500` | 同上 |

`"540; reboot"` 在 pydantic 转 `int` 时就被拒（422，`TOOL_INVALID_ARGUMENTS`），
进不到执行层。测试会直接打这一条。

### 5.2 坐标与几何校验（三层，缺一层就有一次误操作）

1. **类型层**：`int`；
2. **范围层**：`ge=0, le=20_000`；
3. **设备层**（`_check_swipe`，拿 `before.device`）：
   - 分辨率未知 → `FAILED`（"不敢划：坐标可能落在屏幕外"，绝不猜）；
   - 起点/终点任一越界 → `FAILED` + 写出真实分辨率与**是端点还是起点**越界；
   - **距离 < 60px** → `FAILED`：这么短的一划在 Android 里更接近一次点击/长按
     （touch slop ≈ 8dp），可能直接**误触**界面元素。这是"滑动"与"点击"之间的一道闸。
   - **起点落在系统手势带** → `FAILED`（见 D3）。

### 5.3 系统手势带（D3 已批准：拦截，且四边都要查）

滑动比点击多一类风险：**它的起点会参与系统手势仲裁**。四边都要拦，不能只看顶部和左右：

| 区域 | dp 带宽 | 触发 | 后果 |
|---|---|---|---|
| 顶部状态栏 | `24dp` | 通知栏/快捷开关下拉 | 整屏被遮住，模型随后看到的是通知栏而不是列表 |
| 底部导航/手势区 | `48dp` | 三键导航被点中 / 手势导航回桌面、最近任务 | **直接离开当前页面**，Agent 无法撤销 |
| 左边缘 | `20dp` | Android 10 边缘返回手势 | 同上 |
| 右边缘 | `20dp` | 同上 | 同上 |

底部取 `48dp` 而不是 `24dp`：三键导航栏本身就有 48dp 高，手势导航的"上滑回家"热区
也在最底部一段。宁可多拦一点——**误拦的代价是一次 `FAILED`，漏拦的代价是页面被带走且不可逆。**

折算与兜底：

```python
def _dp(px_per_dp: float, dp: int) -> int:      # 物理像素 = dp × density / 160
    return int(round(dp * px_per_dp / 160))

# density 拿不到时**不能猜 1x**——1x 会把带算小，等于漏拦。
# 按 4x（640dpi）折算：带宽最大，拒绝最多，属于保守方向的错。
_UNKNOWN_DENSITY_ASSUMPTION = 4.0
```

拒绝时的 detail 必须写清三件事，否则模型只会看到一个莫名失败：

```
滑动起点 (540, 12) 落在顶部系统手势区（0–72px，状态栏）。
从这里起手会拉下通知栏，而不是滚动内容。请从内容区开始，例如 y 在 72–2268 之间。
（density 未知，按 4x 保守折算；本机分辨率 1080x2340）
```

只限制**起点**，不限制终点——正常滚动本来就常常滑到屏幕边缘。

### 5.4 隐私

`mobile_swipe` 自身不返回任何屏幕内容（只返回动作后的 `SwipeSnapshot`，与 tap 同构）。
但要注意：**滚动会把新内容带进视野**，随后的 `mobile_observe` 可能读到更多文本。
这不是新风险（M0 就有），但滚动是"主动扩大可见范围"的动作，值得在文档里记一笔。

### 5.5 权限

沿用现有机制，不加白名单、不加旁路、不用 `always_confirm`：

- `WRITE` → `PermissionMode.READONLY` 下自动 DENY（零代码）；
- `ASK` 下第一次调用问一次，`remember_approvals` 生效；
- 真机验收仍用 `UA_PERMISSION=allow`（在策略允许范围内选更宽的档，不是绕过）。

---

## 6. 涉及修改的文件

| 文件 | 改动 | 行数量级 |
|---|---|---|
| `worlds/mobile/model.py` | `Verification` 加 `"no_movement"` / `"insufficient_evidence"`；新增 `ContentMovement`、`SwipeDelivery`、`SwipeSnapshot` | ~45 行 |
| `worlds/mobile/adb.py` | `swipe() -> SwipeDelivery` + `_settle_content()` + `_dump_xml_safely()` + 常量 | ~60 行 |
| `worlds/mobile/verify.py` | `Shift`、`content_shift()`、`verify_swipe()`、`_scrollable_at()` | ~120 行 |
| `worlds/mobile/caps.py` | `SwipeArgs`、`_check_swipe()`（四边手势带 + dp 折算）、`swipe` handler、1 个 `ToolDefinition`、`MobileStore` +1 方法 | ~110 行 |
| `worlds/mobile/fake.py` | `swipe()` 实现 + 可滚动分页样本 + 可注入 `unstable` | ~60 行 |
| `tests/test_mobile_verify.py` | +12 例（判定树 9 支 + 位移算法 + 方向符号） | ~170 行 |
| `tests/test_mobile_caps.py` | +10 例（三轴、参数、几何、边缘带、故障） | ~140 行 |
| `tests/test_mobile_adb.py` | +4 例（argv 固定、int 归一、settle 采样、断连/超时） | ~55 行 |
| `scripts/mobile_swipe_accept.py` | 新验收脚本（方向 / 边界 / 网格 / 边缘拒绝 / 断连 / 超时） | ~220 行 |
| `test_mobile_caps.py` 现有集合断言 | `set(tools)` 里加 `"mobile_swipe"` | 1 行 |

**明确不改**：`runtime.py`、`config.py`、`policy/`、`worlds/home/`、`kernel/`、`tools/types.py`、前端。
没有任何新配置项（坐标/时长/阈值都是常量）。

---

## 7. 测试方案（四层，标清哪些必须真机）

### 7.1 纯函数层（`test_mobile_verify.py`，离线，不需要手机/adb）

| 用例 | 断言 |
|---|---|
| 向上滑动（手指 y 变小），5 个共享节点 dy=-300 | `SUCCEEDED` / `confirmed` / `content_shift`，`movement.px == -300`、`direction == "up"` |
| 向下滑动，dy=+300 | 同上，`direction == "down"`（方向符号专用用例） |
| 横向翻页，前后节点不重合 | `SUCCEEDED` / `confirmed` / `content_replaced`，且 `movement.measurable is False` |
| 只多一个 Toast 节点、共享节点位移 0 | `MISMATCH` / `no_movement`（测过就是没动） |
| 可匹配节点 5 个、位移 5px（低于阈值） | `MISMATCH` / `no_movement` |
| 可匹配节点 1 个 + 界面没变 + 起点在 scrollable 内 | `MISMATCH` / **`insufficient_evidence`**，detail 含"无法测量"，且**不含**"没动" |
| 起点不可滚 + 没变化 | `SUCCEEDED` / `inert_target` |
| 前台变了（通知栏/返回） | `MISMATCH` / `unexpected_screen`，文案不许出现"滚动成功" |
| 内容反方向移动 120px | `MISMATCH` / `insufficient_evidence` / `reverse_shift`，detail 写清"反方向" |
| 未静止（`stable=False`）但位移 412px | `MISMATCH` / `insufficient_evidence`，detail 含"没有静止"，**不许**报 confirmed |
| `content_shift` 单元测试：index 不影响、bounds 不进 key、重复文本数量不等时跳过、一个离谱值不污染中位数 | 直接断言 `matched/dx/dy` |

这一层**必须离线覆盖到每一条分支**——真机只能证明"链路通"，证明不了"9 条分支都对"。

### 7.2 适配器层（`test_mobile_adb.py`，离线，用真的假 adb 可执行文件）

| 用例 | 断言 |
|---|---|
| argv 精确 | `["-s","SERIAL","shell","input","swipe","540","1800","540","900","300"]` |
| int 归一 | 传 `300.0` 时 argv 里是 `"300"` 不是 `"300.0"` |
| 断连 | 假 adb 输出 `error: closed` → `UNREACHABLE`，消息含"断开" |
| 超时 | 假 adb 睡住 → `TIMEOUT`（不是 `FAILED`） |
| settle 期间 dump 失败不抛 | 假 adb 在 settle 阶段返回空/坏 XML，`swipe()` 仍正常返回 |

### 7.3 Capability 层（`test_mobile_caps.py`，离线，`FakeMobileStore`）

`FakeMobileStore` 要能表达"这一划有没有滚动"，所以加三个小开关：

```python
def set_scroll_pages(self, pages: list[list[UiNode]]) -> None:
    """当前屏的滚动页：swipe 每次前进一页；最后一页再滑就不动（= 到边界）。"""
def set_scroll_behavior(self, mode: Literal["advance", "none", "reverse"]) -> None
def set_scrollable(self, value: bool) -> None   # 控制样本里容器是否带 scrollable=True
def set_unstable(self, value: bool = True) -> None   # swipe 返回 stable=False（模拟惯性未停）
```

样本用"行式列表"：`项目1..项目12`，行高 200px，每页显示 6 行、相邻页位移 200px
→ 相邻两页必然共享 5 个节点、dy 恒定，位移测量能被稳定命中。

| 用例 | 断言 |
|---|---|
| 工具集合与危险等级 | 含 `mobile_swipe`；`WRITE`；`world="mobile"` |
| 成功滑动 | `is_error=False`，`SwipeSnapshot.verification == "confirmed"`，`snapshot` 是**动作之后**的屏幕 |
| 三轴齐全 | `SwipeSnapshot.delivered is True`、`stable is True`、`movement.moved is True`、正文含 ①②③ 三行 |
| 到底再滑 | `is_error=True`，`MISMATCH`，`verification=="no_movement"`，`movement.measurable is True`、`px == 0`，文案含"边界"、**不含"失败"** |
| 图片网格（节点太少） | `MISMATCH`，`verification=="insufficient_evidence"`，`movement.measurable is False`，文案含"无法测量" |
| 惯性未停 | `MISMATCH`，`verification=="insufficient_evidence"`，`stable is False` |
| 距离 20px | `FAILED`，且 `fake.calls` 里**没有** `swipe`（根本没下发） |
| 终点越界 | `FAILED`，消息含 `1080x2400` |
| 分辨率未知 | `FAILED`，消息含"无法确定屏幕分辨率" |
| 起点在顶部/底部/左边缘手势带 | 三个参数化用例，均 `FAILED`，消息含"手势区"与"内容区" |
| density 未知时按 4x 保守折算 | 拒绝带变宽（同一起点在不保守策略下本可放行），消息含"4x" |
| 断连 / 超时 | `UNREACHABLE` / `TIMEOUT`，与 tap 完全一致 |
| 参数校验 | `duration_ms=50`、`duration_ms=5000`、`start_x="540; reboot"`、`start_x=540.5` 全部 `ValidationError` |

### 7.4 真机层（SEA-AL10，**必须插线**）

见 §8。清单里我会明确标出"这一步离线测不了"的原因。

### 7.5 离线能证明什么、不能证明什么（这张表会写进报告）

| 结论 | 离线能证明 | 必须真机 |
|---|---|---|
| argv 正确、无 shell | ✅ | — |
| 判定树 6 条分支（10 个用例） | ✅ | — |
| 几何/参数拦截 | ✅ | — |
| **这台设备的 fling 持续多久** | ❌ | ✅ |
| **设置页的列表容器是否带 `scrollable=true`** | ❌ | ✅ |
| **相册图片网格能否产生节点位移证据** | ❌ | ✅ |
| **`input swipe` 是否被系统手势截走** | ❌ | ✅ |
| **`uiautomator dump` 在 fling 中会不会失败** | ❌ | ✅ |

---

## 8. 真机验收步骤（预注册，先写判据再看结果）

`scripts/mobile_swipe_accept.py`，不经过 Agent，坐标全部从 `mobile_observe` 的 bounds 现算。

| 步 | 动作 | 判据 | 证据 |
|---|---|---|---|
| 1 | `mobile_observe`，找 `scrollable=True` 的节点 | 设置页**至少有一个** scrollable 节点；没有则记录并按 §9 R5 降级 | 快照 JSON |
| 2 | 在该容器内**向上**划（`y` 0.75H → 0.35H，300ms） | `SUCCEEDED` / `content_shift`，`movement.direction == "up"`、`px < 0` | 前后快照 + 截图 |
| 3 | 同一手势 **600ms** 再划一次 | 位移量更小（惯性更少）；记录两组数据用于调默认时长 | 前后快照 |
| 4 | 向下划（回滚） | `SUCCEEDED` / `content_shift`，`direction == "down"`、`px > 0`（**方向符号验收**） | 前后快照 |
| 5 | 连续划到列表底部，**再划一次** | `MISMATCH` / `no_movement`，`movement.measurable is True`、`px` 接近 0，文案含"边界"、不含"失败" | 判定文本 |
| 6 | 桌面横向划一页 | `content_replaced` 或 `content_shift`，不应报 `unexpected_screen` | 快照 |
| 7 | 进入相册/图库（桌面上找"图库"图标 → tap），滚动图片网格 | 允许 `insufficient_evidence`；必须记 `measurable=False`，并**另存截图**作为人工证据 | 判定文本 + 截图 |
| 8 | 从 `y=10`（状态栏）往下划 | **被拒**（`FAILED`，顶部手势带） | 判定文本 |
| 9 | 从底部导航区（`y = H-20`）往上划 | **被拒**（`FAILED`，底部手势带） | 判定文本 |
| 10 | 不存在 serial 的设备上划 | `UNREACHABLE`，消息含"不在线/已连接" | 错误文本 |
| 11 | `timeout_s=0.01` 强制超时后划 | `TIMEOUT`（**不是 FAILED**），文案"结果未知" | 错误文本 |
| 12 | 恢复后回桌面 | `mobile_press_key(home)` 仍 `SUCCEEDED`（回归：没弄坏 M1 第一阶段） | 快照 |

第 8/9 步是我特意加的：它们验证的是**起点手势带拦截**真的生效（只查顶部不查底部是不够的）。
第 7 步的截图不参与自动判定，只作为人工证据——报告里必须与"自动验证成功"分开记。

---

## 9. 风险与未验证项

**R1（高）fling 惯性导致 `after` 抓在半路。**
`input swipe` 是高速手势，惯性可续 1–2s。缓解：§3.2 的内容稳定等待。
**未验证**：这台设备上惯性到底多长、300ms 与 600ms 差多少 —— 验收步骤 2/3 专门量它。
若发现 3s 上限仍不够（长列表大 fling），我会调大上限而不是默默接受错数据。

**R2（中）`uiautomator dump` 在动画中失败。**
已知会返回 null root 或超时。缓解：settle 期间的失败被吞掉并重试；`observe()` 期间的失败照常抛出。
**未验证**：EMUI 10 上具体表现。

**R3（中）`scrollable` 标记不可靠。**
Flutter / Compose / WebView 自绘列表经常不标 `scrollable`。
后果：判定树第 ⑤ 支（inert_target）会把"其实能滚但我没看到标记"说成"本来就不滚"。
缓解：文案只陈述事实（"UI 树里没有标记为可滚动的容器"），并附一句"若你认为这里该能滚，
可能是自绘列表未标记，请复核"。**这一支的结论强度天然弱于 tap 的 inert_target，我不会把它写成"确认"。**

**R4（高，能力空洞）纯图片网格无法验证。**
相册一屏都是 `ImageView`：无文字、不 clickable、不 scrollable → 被 `dump.py` 过滤掉，
`nodes` 里可能只剩标题栏。此时**滚了也测不出位移**，走判定树第 ⑦ 支报
`insufficient_evidence`（D1 定稿后不再误报 `no_movement`）。
这是**假阴性**（划成功了却说测不出）。三个选项：

- A（本阶段批准，D4）：接受它，验收时用 `mobile_screenshot` 人工比对，工具描述明说"图片网格可能无法确认"；
- B：加截图像素差对比 —— 需要解码 PNG，当前 `pyproject.toml` **没有 Pillow**，等于引新依赖；
- C：按"文本节点数 < 2"猜网格 —— **这也是一次猜测，已否决**，不做。

所以最终只做 A：`insufficient_evidence` + 截图人工确认，报告里单列一类"无法自动测量"。

**R5（中）判定树第 ⑤ 支依赖 `scrollable` 出现在快照里。**
`dump_max_nodes=60` 截断时，容器通常排在前部（文档序），一般不会被截掉；但不保证。
验收步骤 1 会直接确认这一点。

**R6（低）反方向位移。**
回弹、下拉刷新都会造成与手势同向或反向的小位移。阈值 24px + 中位数能挡掉大部分；
挡不掉时走 `insufficient_evidence`（`reverse_shift`），不会误报成功。

**R7（低）耗时。**
一次 swipe ≈ 5s（tap 是 3s）。连续划十次 = 50s。
缓解：工具描述明写"滑动较慢"，并建议模型用"一次划到位"而不是"小步快滑"。
真机上若发现惯性超过 3s，我会调大 `_SCROLL_SETTLE_MAX_S` 并记进报告，而不是默认接受中途快照。

**R8 未验证（沿用 M1）**：物理拔线（真机验收用"不存在的 serial"与强制超时替代，
报告中会标明这是模拟而非拔线）、横屏、多厂商 ROM、Wi-Fi ADB（缺第二台设备）。

---

## 10. 决策记录（2026-12-04 已批准）

本节是施工依据。前文若与本节的表述有出入，**以本节为准**。

### D1 —— 零位移判定：批准新增两个 `Verification` 值

`ActionStatus` 不动（仍五态），只在 Mobile 包内的 `Verification` Literal 增加：

| 值 | 何时用 | status |
|---|---|---|
| `no_movement` | **有足够的可匹配节点（`matched >= 2`）**，测得的位移小于阈值 | `MISMATCH` |
| `insufficient_evidence` | **没有足够的可匹配节点**，无法测量位移；或界面未静止、快照不可信 | `MISMATCH` |

**硬约束：不得把"无法测量"写成"零位移"。** 代码里这两个值由不同分支产生，
不允许任何一处 `if not moved: no_movement` 的写法——必须先过 `measurable` 这一道门。

### D2 —— 滑动后的等待：独立 `_settle_content()`

- 判据：**连续两次 UI Tree 内容一致**（比较原始 XML，不解析）；
- 必须有最大等待时间：`_SCROLL_SETTLE_MAX_S = 3.0`，步长 `0.25s`；
- **超时不等于稳定**：到点仍不一致 → `SwipeDelivery(stable=False)`；此时把中途快照当最终状态
  是错的，`verify_swipe` 直接走"未静止"分支返回 `insufficient_evidence`，
  即便位移量看起来很大也不认（"测得 412px，但可能还在动"）；
- **不用固定 sleep 替代**。固定 500ms 在长列表 fling 上一定抓在半路，
  而且它把"我等到什么时候"变成不可知，出问题时无法解释。

### D3 —— 系统手势区：拒绝，四边都查，dp 定义

| 区域 | dp | 说明 |
|---|---|---|
| 顶部 | 24 | 状态栏下拉 |
| 底部 | 48 | 三键导航栏 / 手势导航"上滑回家"热区 |
| 左 / 右 | 各 20 | Android 10 边缘返回手势 |

- 判定只针对**起点**；终点不限制；
- `px = round(dp × density / 160)`，执行前按 `before.device.density` 现算；
- **density 拿不到时按 4.0x（640dpi）保守折算**——1x 会把带算小，属于漏拦方向的错；
- 拒绝返回 `FAILED`，detail 必须写：起点坐标、落在哪个带、带的像素范围、
  density 是否用了假定值、建议的安全区间。模型要能据此自己改参数。

### D4 —— 图片网格：不引入像素差，但必须区分两种"没有位移"

- 不新增 Pillow 或任何图像依赖；
- 截图继续作为**人工验收证据**`mobile_screenshot`，不参与自动判定；
- 网格类页面（UI 树里可匹配节点 < 2）→ `insufficient_evidence`，**不是** `no_movement`，
  **也不是**"滑动失败"（文案禁止出现"失败"）；
- 报告的"真机结果"一节必须把这一类单独列成"无法自动测量（人工截图确认）"，
  不允许混进"成功"的计数里。

### D5 —— 默认参数（两个距离指标分开）

| 常量 | 值 | 管什么 |
|---|---|---|
| `duration_ms` 默认 | `300` | 手势时长 |
| `duration_ms` 范围 | `[100, 1500]` | 同上；<100 变 fling，>1500 拖沓且可能触发拖拽排序 |
| `_MIN_GESTURE_DISTANCE_PX` | `60` | **手指**移动距离：低于它就接近点击，会误触 |
| `_MIN_CONTENT_SHIFT_PX` | `24` | **内容**位移的绝对地板 |
| `_MIN_CONTENT_SHIFT_RATIO` | `0.05` | **内容**位移阈值随视口缩放：`max(24, 5% × 视口)`。**真机校正后新增**，见下方说明 |

两个距离是不同指标，代码里必须是两个名字、两处判断，**不许共用一个常量**。

**真机校正（2026-12-04，SEA-AL10 实测后追加）**：只用 24px 地板是错的。设置页在边界上
每次滑动会留下 **41–71px** 的残位移（橡皮筋 + 局部重排），而且连划两次会来回抵消、净位移为 0；
真实滚动则是 **122 / 129 / 169 / 235 / 394 / 416 / 1621px**。24px 把前者判成"滚动成功"，
是**假阳性**——模型会以为滚动了，实际停在原地。
因此阈值改为 `max(24px, 5% × 视口长度)`：橡皮筋随视口缩放，固定像素挡不住。
校正后同一批真机数据里，41–86px 全部落到 `no_movement`，122px 以上仍然 `confirmed`。

**真机校正（2026-12-04，SEA-AL10 实测后追加）**：只用 24px 地板是错的。设置页在边界上
每次滑动会留下 **41–71px** 的残位移（橡皮筋 + 局部重排），而且连划两次会来回抵消、净位移为 0；
真实滚动则是 **122 / 129 / 169 / 235 / 394 / 416 / 1621px**。24px 把前者判成"滚动成功"，
是**假阳性**——模型会以为滚动了，实际停在原地。
因此阈值改为 `max(24px, 5% × 视口长度)`：橡皮筋随视口缩放，固定像素挡不住。
校正后同一批真机数据里，41–86px 全部落到 `no_movement`，122px 以上仍然 `confirmed`。
"手指划了 200px，内容只动了 10px" 是合法且常见的结果（阻尼、列表到边界），
不该因为 10 < 60 就判成手势无效。

### 额外原则 —— 三轴分离（落实在 §4.7）

| 轴 | 载体 |
|---|---|
| Action Delivery | `ActionResult.status` + 正文首行 |
| Content Movement | `SwipeSnapshot.movement`（`measurable/moved/axis/px/direction/matched`） |
| Task Achievement | `verification` + 正文结论行 |

任何一轴都不得由另一轴推导：`delivered=True` 不代表 `moved=True`；
`moved=True` 不代表 `confirmed`（惯性未停时就不是）。

---

## 11. 实施顺序与边界（已批准）

```
model.py（Verification 两值 + ContentMovement / SwipeDelivery / SwipeSnapshot）
  → verify.py（content_shift + verify_swipe，纯函数 + 12 例）
  → caps.py（SwipeArgs + _check_swipe 四边手势带 + handler + ToolDefinition）
  → adb.py（swipe + _settle_content）
  → fake.py（可滚动假手机 + unstable 注入）
  → 适配器 4 例 + capability 10 例
  → 全量 pytest（基线 338 例）
  → 真机 12 步验收（SEA-AL10）
  → 实施报告（成功 / 无法测量 / 人工观察 三类分开记录）
  → 单次 Git commit
```

边界：只改 Mobile World + 测试 + 验收脚本 + 文档。
不动 Agent Core、Runtime、`tools/types.py`（`ActionStatus`）、Home World、Policy、前端。

**报工规则（写进报告）**：自动验证成功 / 无法自动测量（人工截图） / 失败或未做，三栏分列，
不允许把人工观察折算成自动通过。
