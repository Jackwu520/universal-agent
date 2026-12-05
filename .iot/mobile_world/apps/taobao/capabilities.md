# 淘宝 · capabilities

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 状态词表：`discovered` 已发现入口 / `explored` 已探索操作 / `verified` 真机已验证 / `unknown` 尚未确认 / `stale` 已过期 / `invalid` 已失效。
> **本阶段（M1）不允许出现 `verified`**：任务书禁止启动/点击真实应用，没有任何能力具备真机执行证据。

## 总览

| # | capability_id | 能力 | status | 证据条数 | 最近验证 |
|---:|---|---|---|---:|---|
| 1 | `search_product` | 商品搜索 | `discovered` | 3 | — |
| 2 | `cart_view` | 购物车查看 | `discovered` | 1 | — |
| 3 | `add_to_cart` | 加入购物车 | `unknown` | 0 | — |
| 4 | `view_product_detail` | 商品详情查看 | `unknown` | 0 | — |
| 5 | `order_search` | 订单查询 | `discovered` | 1 | — |
| 6 | `login` | 登录 | `discovered` | 1 | — |
| 7 | `share_product` | 商品分享 | `discovered` | 2 | — |
| 8 | `scan_code` | 扫码 | `discovered` | 2 | — |

## `search_product` 商品搜索

- **description**：输入关键词并提交，进入搜索结果页
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 淘宝已安装且可启动（M0 launchable=true）
  - 设备 mWakefulness=Awake，否则截图/UI dump 会返回近空结果（known_traps C1）
  - 坐标空间按 2560x1600 计算（known_traps C3）
- **evidence**：
  - `manifest_component` com.taobao.search.MainSearchRouteActivity ← apps/taobao/static_manifest.json
  - `manifest_component` com.taobao.search.sf.MainSearchResultActivity ← apps/taobao/static_manifest.json
  - `manifest_component` com.taobao.search.sf.MainSearchTransparentActivity ← apps/taobao/static_manifest.json
- **notes**：只证明 manifest 声明了搜索路由与结果页组件，不证明搜索一定成功。搜索框在哪个页面、是否需要登录后才能搜索，均未确认。

## `cart_view` 购物车查看

- **description**：进入购物车页面查看已加入商品
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 淘宝已安装且可启动
- **evidence**：
  - `manifest_component` com.taobao.android.trade.cart.CartActivity ← apps/taobao/static_manifest.json
- **notes**：组件存在只说明有购物车页，不代表未登录也能进入，也不代表能加购。

## `add_to_cart` 加入购物车

- **description**：在商品详情页执行加购操作
- **status**：`unknown`（尚未确认）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 需要先进入商品详情页
  - 大概率需要登录
  - 可能需要选择规格
- **evidence**：
  - （空）无任何静态或实测证据
- **notes**：加购动作发生在商品详情页内部，静态 manifest 无法定位操作控件，故不标 discovered。

## `view_product_detail` 商品详情查看

- **description**：从搜索结果或首页进入单个商品详情
- **status**：`unknown`（尚未确认）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 需要先有搜索或推荐入口
- **evidence**：
  - （空）无任何静态或实测证据
- **notes**：APK 声明 465 个 activity，未命中语义明确的 detail 组件名，不能凭类名猜测。

## `order_search` 订单查询

- **description**：在订单页搜索或筛选订单
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 已登录账号且存在订单
- **evidence**：
  - `manifest_component` com.taobao.android.order.bundle.TBOrderSearchOrFilterActivity ← apps/taobao/static_manifest.json
- **notes**：有订单搜索/筛选页，不代表能读到订单内容（需要登录态）。

## `login` 登录

- **description**：账号登录入口
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 用户主动提供账号
  - 本阶段禁止执行登录（任务书第十节）
- **evidence**：
  - `manifest_component` com.taobao.login4android.activity.LoginProxyActivity ← apps/taobao/static_manifest.json
- **notes**：本阶段明确禁止执行登录操作，因此该能力不可能在本轮变为 verified。

## `share_product` 商品分享

- **description**：把商品分享到站外或好友
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 需要拿到商品链接或商品上下文
- **evidence**：
  - `manifest_component` com.taobao.taobao.apshare.ShareEntryActivity ← apps/taobao/static_manifest.json
  - `manifest_component` com.taobao.tao.adapter.biz.nav.TBShareTransitActivity ← apps/taobao/static_manifest.json
- **notes**：这是任务书示例场景（把商品链接发到微信）里最关键的一环，但分享结果是否可被其他应用接收，未验证。

## `scan_code` 扫码

- **description**：扫一扫识别二维码/条码
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 需要相机权限
- **evidence**：
  - `manifest_component` com.taobao.login4android.scan.QrScanActivity ← apps/taobao/static_manifest.json
  - `manifest_component` com.etao.feimagesearch.capture.CaptureActivity ← apps/taobao/static_manifest.json
- **notes**：需要相机权限，可能与设备权限策略冲突。

