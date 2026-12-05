# 淘宝 · limitations

> 本文件是**人工判断**文档，不由脚本渲染。凡是"未确认"的地方一律写明未确认，不写成结论。
> 关联：`capabilities.md`（能力清单）、`workflows.md`（待验证流程）、`/../device_profile/DEVICE_INIT_REPORT.md`（设备级约束）。

## 1. 登录要求

- **状态：未确认（unknown）**。静态无法判断哪些功能必须登录。
- 已知事实：manifest 声明了登录入口 `com.taobao.login4android.activity.LoginProxyActivity`，说明登录是独立流程。
- 已知事实：存在 `com.taobao.login4android.membercenter.account.MultiAccountActivity`，说明支持多账号，登录态可能不是单一账号。
- **影响**：`add_to_cart`、`order_search`、`cart_view` 三个能力几乎必然受登录态影响，但影响程度未验证。

## 2. 权限要求

- manifest 声明**96 项权限**（静态统计，`apps/taobao/static_manifest.json`）。
- 声明硬件特性：相机（含前置）、位置（GPS/网络）、WiFi、麦克风、蓝牙 LE。
- **影响**：`scan_code` 依赖相机权限；若系统权限被收紧，该能力会直接失效。
- **未确认**：当前设备上淘宝实际被授予了哪些运行时权限。本阶段不做 `pm grant` / `appops` 读取，以免被误认为在改设备设置。

## 3. 网络依赖

- 电商应用，搜索、详情、购物车、订单**全部依赖在线数据**。
- **影响**：离线或弱网时，失败表现与"操作错误"难以区分（页面可能是缓存的旧内容）。工作流的成功判据必须包含"内容与关键词相关"，不能只看页面结构是否完整。

## 4. 版本限制

- 当前版本 `10.50.0`（versionCode `731`），minSdk `21`，targetSdk `33`。
- **升级即过期**：本文件所有 `discovered` 结论都绑定在 `10.50.0` 上。升级后应把 `capabilities` 全部改为 `stale` 并重新评估（任务书第六步要求）。

## 5. 页面变化风险

- APK 声明 **465 个 activity**，其中 64 个 exported —— 说明内部页面数量极大且高度动态。
- 淘宝大量页面由 Weex / 动态容器渲染（manifest 中出现 `com.taobao.android.lightvane.activity.LVWebViewActivity`、`com.taobao.taobao.setting.WeexSettingContainerActivity`）。
- **影响**：**UIAutomator 树可能拿不到稳定控件**，页面可能无原生控件可点。这是本应用最大的自动化风险，比"按钮位置变了"严重得多。

## 6. 可能触发的安全操作

以下操作在做真机验证时必须先获得用户明确授权：

| 操作 | 风险 |
|---|---|
| 登录 | 涉及账号凭证，本阶段明令禁止 |
| 下单 / 支付 | 产生真实资金流，明令禁止 |
| 加购 | 会改变账号内购物车状态 |
| 收藏 | 会改变账号数据 |
| 分享到站外 | 会把商品链接外发到其他应用，可能被第三方读取 |
| 扫码 | 会调用相机，产生隐私数据 |

## 7. 已知异常

- **无**。本阶段未启动过淘宝，没有任何运行时异常记录。此处不写入任何推测性异常（例如"可能会弹窗"），因为那是猜测而非记录。

## 8. 与其他应用的耦合

- 任务书示例场景「淘宝搜商品 → 发链接给微信联系人」跨两个应用，链路中间的"分享"环节依赖 `capability_id=share_product`，其接收侧在 `wechat` 的 `accept_incoming_share`。
- **两侧都只有 `discovered`，中间链路完全未验证**。当前不具备端到端可行性判断依据。

## 9. 本阶段结论

淘宝在知识库中的可信度等级为 **`static_only`**：基本信息（名称/包名/版本/启动入口）有 M0 与 APK 双重来源，可放心使用；能力与工作流**全部不可当作可执行指令**。
