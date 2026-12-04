# Mobile M1 第二阶段实施报告：Swipe

> 提交：`feat(mobile): M1 第二阶段 —— swipe，用内容位移而不是界面变化判断滚动`
> 基线：`bcb2f8b`　设备：SEA-AL10 / Android 10 / 1080×2340 / density 480 / USB
> 设计依据：`MOBILE_M1_SWIPE_DESIGN_REVIEW.md`（含 D1–D5 决策记录）

---

## 0. 结论先行

| 项 | 结果 |
|---|---|
| 全量测试 | **368 通过 / 4 跳过 / 0 失败**（基线 338，新增 30 例） |
| 是否动了公共契约 | **没有**。`ActionStatus` / `ActionResult` / `Runtime` / `config` / Home / Policy 一个字没改 |
| 新增 `Verification` 值 | `no_movement`、`insufficient_evidence`（D1 批准，Mobile 包内 Literal） |
| 三轴分离 | 送达 / 位移 / 结论分行表达，各自独立（正文 ①②③ + `SwipeSnapshot.movement`） |
| 真机方向符号 | **正确**：向上滑 px 全为负，向下滑 px 全为正 |
| 真机边界语义 | **修过一个真 bug**：24px 地板把边界残位移 41–71px 判成 `confirmed`；已按真机数据校正为"视口 5%" |
| 真机手势带拦截 | 顶部/底部/左边缘三处全部 `FAILED`，且没有碰到设备 |
| 断连 / 超时 | `UNREACHABLE` / `TIMEOUT` 均正确（模拟，见 §5） |
| 未验证 | 纯图片网格、物理拔线、横屏、多厂商 ROM、Wi-Fi ADB（§5 逐条说明） |

---

## 1. 改了什么

| 文件 | 改动 |
|---|---|
| `worlds/mobile/model.py` | `Verification` +2 值；新增 `ContentMovement`、`SwipeDelivery`、`SwipeSnapshot`（继承 `ActionSnapshot`） |
| `worlds/mobile/verify.py` | `Shift`、`content_shift()`、`scrollable_at()`、`shift_phrase()`、`verify_swipe()`（9 支判定树） |
| `worlds/mobile/caps.py` | `SwipeArgs`、`_check_swipe()`（四边手势带 + dp 折算 + 保守兜底）、`swipe` handler、`_swipe_outcome()`、`mobile_swipe` 工具 |
| `worlds/mobile/adb.py` | `swipe() -> SwipeDelivery`、`_settle_content()`、`_dump_xml_safely()` |
| `worlds/mobile/fake.py` | 分页列表屏、`swipe()`、`set_scroll_behavior/use_page/set_unstable/set_scrollable` |
| `tests/*` | verify +17、caps +10、adb +4、wiring 1 处工具清单 |
| `scripts/mobile_swipe_accept.py` | 真机验收脚本（12 步） |

**没碰**：`runtime.py`、`config.py`、`policy/`、`worlds/home/`、`kernel/`、`tools/types.py`、前端。

### 三轴怎么落地的

```
已从 (540, 1800) 滑到 (540, 900)，手势 300ms（距离 900px）。
① 送达：已送达（adb 接受了命令，未报错）
② 位移：测得内容上移 168px（列表往下翻）；5 个可匹配节点参与测量
③ 结论：内容上移 168px（列表往下翻），方向与手势一致；5 个可匹配节点参与测量。

当前界面：前台 com.android.settings/...，可见节点 25 个；界面已静止
```

`SwipeSnapshot` 里对应 `stable` / `movement{measurable,moved,px,direction,matched,threshold_px}` / `verification`。
三轴可以出现"不直觉但正确"的组合：**测到位移 200px 但 `stable=False`** → 结论仍是
`insufficient_evidence`（惯性没停，快照不可信）。这条有专门用例守着。

---

## 2. 判定树（实施后的真实形态）

| # | 条件 | status | verification |
|---|---|---|---|
| ① | 前台变了 | `MISMATCH` | `unexpected_screen` |
| ② | 界面没静止 | `MISMATCH` | `insufficient_evidence` |
| ③ | 可测 且 位移≥阈值 且 方向对 | `SUCCEEDED` | `confirmed` |
| ④ | 可测 且 位移≥阈值 但方向反 | `MISMATCH` | `insufficient_evidence`（`reverse_shift`） |
| ⑤ | 可测 且 位移<阈值 | `MISMATCH` | `no_movement` |
| ⑥ | 不可测 + 没变化 + 起点不在可滚动容器 | `SUCCEEDED` | `inert_target` |
| ⑦ | 不可测 + 没变化 + 起点在可滚动容器 | `MISMATCH` | `insufficient_evidence` |
| ⑧ | 不可测 + 整屏替换 | `SUCCEEDED` | `confirmed`（`content_replaced`） |
| ⑨ | 不可测 + 有变化但非整屏 | `MISMATCH` | `insufficient_evidence` |

**"测了没动"（⑤）与"根本测不出"（⑦）落在不同分支、不同值**，这是 D1 的硬要求，
用例 `test_unmeasurable_screen_is_not_reported_as_no_movement` 直接锁死。

---

## 3. 真机结果（分三栏，不互相折算）

### 3.1 自动测量成功

| 步骤 | 手势 | status | verification | 位移 | 可匹配节点 |
|---|---|---|---|---|---|
| 进入设置 | tap 设置 | succeeded | confirmed | — | — |
| 回顶部 | 下滑 500ms | succeeded | confirmed | **+394px**（向下） | 17 |
| 向上滑 | 300ms / 900px | succeeded | confirmed | **−168px**（向上） | 5 |
| 回归 | press home | succeeded | already_satisfied | — | — |

同一次会话里（校准前，位移测量代码相同）还测到 **−1621 / −416 / +235 / +169 / +129 / +122px**，
方向全部与手势同号。**方向符号在真机上成立。**

### 3.2 无法自动测量 / 测了没动

| 步骤 | 结果 | 说明 |
|---|---|---|
| 到底后再滑 ×2 | `no_movement`，px = **0**，可匹配节点 25 | 期望行为：测过、没动 |
| 边界附近连续滑 | `no_movement`，px = **−25 / −52 / +55 / −73 / −75** | 残位移全部低于阈值 98px，未报成功 |
| 桌面横划 | `no_movement`，px = 0 | 这台机器桌面只有一页（可匹配节点 7），翻不动是正常结果 |
| 相册列表页滑动 | `no_movement`，px = −86，可匹配节点 35 | 截图人工核对：**确实没滚动**（见 3.3） |

### 3.3 人工观察（只作证据，不折算成自动通过）

- 相册页滑动前后两张截图：`.ua/attachments/shot-386f7a30ab43fb1a.png` →
  `shot-61028746aa279e5a.png`。逐项比对：顶部"相册"标题、底部"更多相册 / 图片 / 其他相册 /
  最近删除"区块位置**完全一致**。结论：这次滑动**没有产生滚动**，与自动判定的
  `no_movement` 一致（不是"测不出"）。
- 另有一次 `mobile_observe` 的节点表显示可见项从「存储」到「关于手机」（最后一项），
  用以确认"页面已在底部"——这是"到底后 0 位移"判定的旁证。

### 3.4 拒绝 / 故障路径

| 步骤 | 结果 | 详情 |
|---|---|---|
| 起点 y=6（顶部） | `FAILED` | 落在顶部手势区 0–71px |
| 起点 y=2334（底部） | `FAILED` | 落在底部手势区 2196–2339px |
| 起点 x=6（左边缘） | `FAILED` | 落在左侧返回区 0–59px |
| 不存在的 serial | `UNREACHABLE` | 消息列出当前已连接设备 |
| `timeout_s=0.01` | `TIMEOUT` | 消息"结果未知"，未折叠成 FAILED |

三处手势带拒绝都发生在**发命令之前**（`_check_swipe` 在 `store.swipe` 之前），设备一次都没被碰。

---

## 4. 真机暴露的问题（这是本阶段最有价值的部分）

### 4.1 边界残位移被误判成"滚动成功"（已修）

第一轮真机验收（阈值 24px）里，列表已在底部，同方向继续滑：

```
4.2 到底再滑   status=succeeded  verification=confirmed  px=-80  matched=25
```

而紧接着的人工观察显示页面根本没动。**80px 的位移来自橡皮筋/局部重排，不是滚动。**

数据把界线画得很清楚：

| 类别 | 实测位移 |
|---|---|
| 边界残位移 | 25 / 41 / 52 / 55 / 59 / 60 / 64 / 71 / 73 / 75 / 86 px |
| 真实滚动 | 122 / 129 / 168 / 169 / 235 / 394 / 416 / 1621 px |

24px 的地板落在残位移区间里，必然假阳性。修法（D5 预留的"用真机数据校正"）：

```
阈值 = max(24px, 5% × 视口)      # 设置页容器高 1970px → 98px
```

橡皮筋随视口缩放，固定像素挡不住它。校正后同一批数据：41–86px 全部 `no_movement`，
122px 以上全部 `confirmed`。用例 `test_boundary_residual_movement_is_not_confirmed` 锁死这条。

> 代价要说清：**真实但很小的滚动（<5% 视口）会报 `no_movement`**。对 `input swipe`
> 这种"一划一屏"的动作，这是可接受的取舍；要精确到小步滚动，需要滚动位置或截图比对，不在本阶段。

### 4.2 设置首页的可滚动范围比预期小

`+394`（一次）→ `−168`（一次）→ `−75` 就到边界，之后稳定 0–86px。
即**两三次滑动就能从一端到另一端**。这不是 bug，但会影响模型：它可能划两下就到头，
然后连续收到 `no_movement`。工具描述已写"到底了不要重发"。

### 4.3 同参数手势偶发"什么都没发生"（未定位）

多次相同参数（300ms / 1100px）在同一页面得到完全不同的结果（−1621 vs −75 vs 0）。
已排除：屏幕休眠（`mWakefulness=Awake`）、前台错误（`mCurrentFocus` 正确）、
设备离线（`devices` 正常）。最可能的解释是那段步骤里页面本来就已到边界，
但**我没有做到每次都核对滚动位置**，所以只能说"可能是边界，未证实"。
记为未验证项，不写成结论。

---

## 5. 未做 / 未验证（不折算）

| 项 | 状态 | 原因 |
|---|---|---|
| **纯图片网格**（"所有照片"里的九宫格） | **未验证** | 第一次只进到"相册"列表页（有 35 个文字节点，不算纯网格）；第二次进图库时页面被系统回收回到桌面，没拿到纯网格数据 |
| 物理拔线 | 未做 | 用"不存在的 serial"（`UNREACHABLE`）与 `timeout_s=0.01`（`TIMEOUT`）覆盖了映射路径，但不是真拔线 |
| Agent 端到端 | 未做 | 本次真机走 handler 直调（与 M1 第一阶段 accept 脚本同法）；Policy 覆盖在离线用例（`mobile_swipe` 的 `danger=WRITE`） |
| 横屏 | 未验证 | 手势带按当前 `wm size` 算，横屏未测 |
| 多厂商 ROM | 未验证 | `scrollable` 标记、橡皮筋幅度、手势带宽度都可能不同 |
| Wi-Fi ADB | 未验证 | 缺第二台设备 |

---

## 6. 测试

```
368 passed, 4 skipped, 1 warning in 65.01s
```

新增 30 例分布：

| 层 | 例数 | 守什么 |
|---|---|---|
| `test_mobile_verify.py` | 17 | 判定树 9 支 + 方向符号 + 位移测量（index 不进 key、重复节点跳过、中位数抗离群）+ 阈值校准 |
| `test_mobile_caps.py` | 10 | 三轴字段、边界/网格/未静止、几何拦截（太短/越界/无分辨率）、四边手势带、保守密度、故障映射、参数校验 |
| `test_mobile_adb.py` | 4 | argv 精确、`int()` 归一（300.0→"300"）、settle 采样两次、断连 |
| `test_mobile_wiring.py` | 1 处 | 工具清单加入 `mobile_swipe` |

`1 warning` 是 Windows ProactorEventLoop 的 `ResourceWarning`（GC 时机问题，M1 第一阶段就存在，与本次改动无关）。

---

## 7. 下一步建议（未实施）

1. **纯图片网格**：换一台机器或换路径（"所有照片"入口）补测；若确实测不出，考虑
   `insufficient_evidence` 之外再加"截图对比"作为 M1.3，但要先解决依赖（无 Pillow）。
2. **小步滚动**：当前 5% 阈值会把 90px 的真实滚动判成没动。若产品需要"精确滚一行"，
   需要滚动位置或像素差，属于新能力，不在现有 scope。
3. **4.3 的偶发无效**：下次验收时每步都记录滚动位置（首项文本），把"边界"与"手势丢失"分开。
