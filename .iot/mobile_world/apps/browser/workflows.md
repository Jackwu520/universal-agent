# 浏览器 · workflows

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 全部流程为**待验证**（status 均为 `unknown`），不得被上层当作可执行指令直接下发。

## `browser.open_url`

- **目标**：用默认浏览器打开一个指定 URL 并确认页面加载
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止启动或点击真实应用，本阶段无法执行

**前置条件**

- [ ] com.android.browser 为默认浏览器（已通过 PM 解析确认）
- [ ] 设备 mWakefulness=Awake（C1）
- [ ] 存在可用网络

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `resolve_default_browser` | cmd package resolve-activity -a VIEW -d <url>，确认 handler 仍是 com.android.browser |
| 2 | `launch_app` | com.android.browser/com.android.browser.launch.SplashActivity |
| 3 | `capture_state` | 先判 mWakefulness（C1） |
| 4 | `locate_address_bar` | 地址栏坐标未实测；横屏 2560x1600 下位置需现场确认 |
| 5 | `input_url` | input text 在设备侧仍为 unknown |
| 6 | `submit` | 回车 |
| 7 | `verify_result` | 页面标题或可见文本包含目标站点特征，且与提交前截图有非零差异（C2） |

**成功条件**

- 页面加载完成且 URL 与目标一致
- 截图显示目标站点内容而非错误页

**失败模式**

- 网络不可用
- 首次启动引导/隐私弹窗
- 地址栏未识别
- 默认浏览器被其他应用抢占导致 handler 变化
- 页面重定向到 App 唤起页

**验证证据**：无

---

## `browser.web_search`

- **目标**：在浏览器内搜索关键词
- **status**：`unknown`
- **坐标系**：`2560x1600 (landscape, mRotation=1)`
- **当前阻断原因**：任务书第十节禁止启动或点击真实应用，本阶段无法执行

**前置条件**

- [ ] 默认浏览器已确认
- [ ] 存在可用网络

**步骤**

| # | action | 目标/说明 |
|---:|---|---|
| 1 | `launch_app` | com.android.browser/com.android.browser.launch.SplashActivity |
| 2 | `capture_state` |  |
| 3 | `locate_search_entry` | 候选组件 com.android.browser.SearchActivity / fullsearch.FullSearchActivity |
| 4 | `input_keyword` |  |
| 5 | `submit` |  |
| 6 | `verify_result` | 结果页出现关键词相关条目 |

**成功条件**

- 搜索结果页正常渲染且包含关键词

**失败模式**

- 搜索引擎未配置
- 引导页拦截
- 结果页广告/推荐干扰判定

**验证证据**：无

---

