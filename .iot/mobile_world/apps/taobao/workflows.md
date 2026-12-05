# 淘宝 · workflows

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 全部流程为**待验证**（status 均为 `unknown`），不得被上层当作可执行指令直接下发。

## `taobao.search_product`

- **目标**：在淘宝中搜索指定关键词的商品
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止启动或点击真实应用，本阶段无法执行

**前置条件**

- [ ] 淘宝已安装且可启动
- [ ] 设备 mWakefulness=Awake（C1）
- [ ] 用户已允许打开淘宝
- [ ] 当前设备处于可交互状态

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `launch_app` | com.taobao.taobao/com.taobao.tao.welcome.Welcome |
| 2 | `capture_state` | 截图 + uiautomator dump；先判 mWakefulness，避免 19838B 黑图（C1） |
| 3 | `locate_search_entry` | 搜索入口在欢迎页还是首页未确认；候选组件 com.taobao.search.MainSearchRouteActivity |
| 4 | `input_keyword` | 需点击搜索框使输入法就绪；input text 在设备侧仍为 unknown（M0 capabilities） |
| 5 | `submit_search` | 回车或点击搜索按钮 |
| 6 | `verify_result` | 判定依据必须是页面出现预期结果，不得用 exit=0（C2） |

**成功条件**

- 结果页出现与关键词相关的商品列表
- 截图与提交前相比有可解释的变化（不是 0.000%）

**失败模式**

- 登录弹窗拦截
- 网络错误或离线
- 搜索结果页改版导致结构变化
- 搜索入口无法识别
- 输入法未就绪导致关键词未输入

**验证证据**：无

---

## `taobao.open_cart`

- **目标**：进入淘宝购物车页面
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止启动或点击真实应用，本阶段无法执行

**前置条件**

- [ ] 淘宝已安装且可启动
- [ ] 可能要求已登录

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `launch_app` | com.taobao.taobao/com.taobao.tao.welcome.Welcome |
| 2 | `capture_state` |  |
| 3 | `locate_cart_tab` | 购物车通常为底部 Tab，但底部栏坐标未实测 |
| 4 | `verify_result` | 页面出现购物车内容或空车提示 |

**成功条件**

- 页面标题或内容符合购物车

**失败模式**

- 未登录被重定向
- 首次启动引导页
- 底部 Tab 被折叠

**验证证据**：无

---

