# 浏览器 · limitations

> 本文件是**人工判断**文档，不由脚本渲染。
> **重要前提**：本机的"浏览器"指 `com.android.browser`（MIUI 自带），**不是 Chrome** —— 该机未安装 `com.android.chrome`（M0 350 条清单中不存在该包）。

## 1. 默认浏览器身份（已确认）

| 项 | 值 | 证据 |
|---|---|---|
| 默认浏览器包 | `com.android.browser` | `cmd package resolve-activity -a VIEW -c BROWSABLE -d https://example.com` → `isDefault=true` |
| 处理器组件 | `com.android.browser/.BrowserActivity` | 同上，且 `exported=true` |
| 是否唯一 | 是（同一查询只返回 1 个 activity） | `query-activities` 返回 `1 activities found` |
| Chrome | **未安装** | M0 350 条清单中无 `com.android.chrome` |

另一款浏览器 `com.tencent.mtt`（QQ浏览器 19.1.5.5085）已安装，但：

- 它**没有**在系统里注册为 http VIEW 处理器（`query-activities -a VIEW -c BROWSABLE -d http://example.com` 结果中不出现）；
- 这不等于它不能浏览网页，只说明它不是系统层面的默认链接处理器。

**这条差异对自动化很关键**：如果上层假定"默认浏览器 = Chrome"，在这个设备上会直接失败。

## 2. 登录要求

- **无账号登录要求**（浏览器本身不需要登录）。
- 但存在 `com.xiaomi.passport.ui.page.AccountLoginActivity`，浏览器云同步/书签同步需要小米账号。
- **未确认**：不登录是否影响基础浏览。按常识不应影响，但未验证，故不写成结论。

## 3. 权限要求

- manifest 声明**86 项权限**；硬件特性含相机（含前置、自动对焦、闪光灯）。
- `scan_qr` 依赖相机。
- `download` 依赖存储权限（未验证）。
- 存在 `com.android.captiveportallogin.CaptivePortalLoginActivity` —— 说明会处理公共 WiFi 认证页，这类页面会**劫持前台**，是自动化中的常见干扰源。

## 4. 网络依赖

- 所有能力依赖网络。
- **特殊风险**：无网时浏览器可能显示"网页无法打开"的**内置错误页**，该错误页本身是正常渲染的界面。如果成功判据只写"页面已加载 / 有内容"，会把错误页误判为成功。判据必须检查页面内容与目标 URL 的关联。

## 5. 版本限制

- 当前 `14.6.74`（versionCode `200610600`），minSdk `28`，targetSdk `34`。
- 系统浏览器可能随 MIUI OTA 更新，且**更新不由用户主动触发**。这类"被动升级"比用户主动升级的应用更容易让知识静默过期。

## 6. 页面变化风险

- 178 个 activity，26 个 exported。
- 首页是信息流（`homepage.infoflow.InfoFlowWebActivity`、`homepage.premium.PremiumWebActivity`），**首屏不是空白页而是推荐内容** —— 这意味着"启动后截图"不能作为地址栏位置的稳定依据。
- 内置了 `com.xunlei.xcloud.*`、`com.byted.live.lite.*` 等第三方页面，说明浏览器内嵌了合作方模块，页面构成不完全是标准 WebView。

## 7. 可能触发的安全操作

| 操作 | 风险 |
|---|---|
| 打开任意 URL | 可能触发外部 App 唤起（deeplink），**前台会切走** |
| 下载 | 写入存储、可能触发安装包下载 |
| 扫码 | 相机隐私 |
| 登录小米账号 | 账号凭证 |

**deeplink 唤起**是本应用最需要防的副作用：打开 `taobao://` 或 `weixin://` 这类链接会直接把前台切到对应 App，导致后续所有坐标操作落在错误的界面上。

## 8. 已知异常

- **无运行时异常记录**（本阶段未启动浏览器）。
- 但有一处**静态层面的观察**：`BrowserActivity` 与启动器入口 `launch.SplashActivity` 不是同一个组件。从桌面点图标走的是 `SplashActivity`，从外部 intent 打开走的是 `BrowserActivity`。两条入口的初始界面**可能不同**（一个经过启动页，一个直接进页面），工作流里必须区分这两条路径。

## 9. 本阶段结论

可信度等级 **`static_only`**，但它是三个试点中**证据最硬**的一个：默认浏览器身份来自系统级意图解析（`isDefault=true`），不是从包名或应用名推断的。
