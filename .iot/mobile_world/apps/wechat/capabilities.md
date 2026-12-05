# 微信 · capabilities

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 状态词表：`discovered` 已发现入口 / `explored` 已探索操作 / `verified` 真机已验证 / `unknown` 尚未确认 / `stale` 已过期 / `invalid` 已失效。
> **本阶段（M1）不允许出现 `verified`**：任务书禁止启动/点击真实应用，没有任何能力具备真机执行证据。

## 总览

| # | capability_id | 能力 | status | 证据条数 | 最近验证 |
|---:|---|---|---|---:|---|
| 1 | `search_contact` | 联系人搜索 | `discovered` | 2 | — |
| 2 | `send_message` | 发送消息 | `discovered` | 2 | — |
| 3 | `accept_incoming_share` | 接收外部分享 | `discovered` | 3 | — |
| 4 | `scan_qr` | 扫一扫 | `discovered` | 1 | — |
| 5 | `publish_moments` | 发朋友圈 | `discovered` | 1 | — |
| 6 | `pay` | 支付 | `discovered` | 1 | — |
| 7 | `mini_program` | 小程序 | `unknown` | 0 | — |

## `search_contact` 联系人搜索

- **description**：在通讯录或全局搜索中按名称找到联系人
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 微信已安装且可启动
  - 已登录且通讯录中存在目标联系人
  - 设备 mWakefulness=Awake（C1）
- **evidence**：
  - `manifest_component` com.tencent.mm.ui.contact.AddressUI ← apps/wechat/static_manifest.json
  - `manifest_component` com.tencent.mm.ui.voicesearch.SearchConversationResultUI ← apps/wechat/static_manifest.json
- **notes**：有通讯录页与会话搜索结果页，但不证明搜索框位置、也不证明搜索结果第一项就是目标联系人。

## `send_message` 发送消息

- **description**：在单聊窗口输入并发送文本消息
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已登录
  - 已打开与目标联系人的会话
  - 输入法可用；input text 在设备侧仍为 unknown（M0 capabilities.unknown）
- **evidence**：
  - `manifest_component` com.tencent.mm.ui.chatting.variants.ChattingMainUI ← apps/wechat/static_manifest.json
  - `manifest_component` com.tencent.mm.ui.transmit.SendAppMessageWrapperUI ← apps/wechat/static_manifest.json
- **notes**：有聊天主界面组件，不代表能可靠定位输入框与发送按钮；发送属于不可逆外发操作，本阶段严禁执行。

## `accept_incoming_share` 接收外部分享

- **description**：接收来自其他应用的图片/链接分享并进入分享面板
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已在系统中注册对应 intent-filter
  - 目标应用发起标准 ACTION_SEND
- **evidence**：
  - `manifest_component` com.tencent.mm.ui.tools.ShareImgUI ← apps/wechat/static_manifest.json
  - `manifest_component` com.tencent.mm.ui.tools.ShareToTimeLineUI ← apps/wechat/static_manifest.json
  - `manifest_component` com.tencent.mm.ui.transmit.ShareImageSelectorUI ← apps/wechat/static_manifest.json
- **notes**：这是任务书示例场景（淘宝商品链接 -> 微信联系人）的接收侧。已确认存在 Share* 组件，但接收 URL 分享的具体组件与流程未确认。

## `scan_qr` 扫一扫

- **description**：相机扫码识别二维码
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 相机权限
- **evidence**：
  - `manifest_component` com.tencent.mm.plugin.scanner.ui.BaseScanUI ← apps/wechat/static_manifest.json
- **notes**：需要相机权限。

## `publish_moments` 发朋友圈

- **description**：发布图文到朋友圈
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已登录
  - 相机/存储权限
- **evidence**：
  - `manifest_component` com.tencent.mm.ui.tools.ShareToTimeLineUI ← apps/wechat/static_manifest.json
- **notes**：外发内容，本阶段严禁执行。

## `pay` 支付

- **description**：微信支付收银台入口
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已登录
  - 已绑定支付方式
- **evidence**：
  - `manifest_component` com.tencent.mm.plugin.base.stub.WXPayEntryActivity ← apps/wechat/static_manifest.json
- **notes**：该组件是第三方 App 拉起微信支付的入口，不等于用户可主动发起支付。支付属任务书明令禁止操作，永不进入本阶段验证范围。

## `mini_program` 小程序

- **description**：打开并运行小程序
- **status**：`unknown`（尚未确认）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已登录
- **evidence**：
  - （空）无任何静态或实测证据
- **notes**：manifest 中未定位到语义明确的小程序入口组件，未标 discovered。

