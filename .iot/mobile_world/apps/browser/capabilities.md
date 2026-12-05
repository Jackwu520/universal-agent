# 浏览器 · capabilities

> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。
> 状态词表：`discovered` 已发现入口 / `explored` 已探索操作 / `verified` 真机已验证 / `unknown` 尚未确认 / `stale` 已过期 / `invalid` 已失效。
> **本阶段（M1）不允许出现 `verified`**：任务书禁止启动/点击真实应用，没有任何能力具备真机执行证据。

## 总览

| # | capability_id | 能力 | status | 证据条数 | 最近验证 |
|---:|---|---|---|---:|---|
| 1 | `open_url` | 打开网址 | `discovered` | 2 | — |
| 2 | `web_search` | 网页搜索 | `discovered` | 2 | — |
| 3 | `bookmark` | 书签 | `discovered` | 1 | — |
| 4 | `scan_qr` | 扫码 | `discovered` | 1 | — |
| 5 | `tab_manage` | 多标签管理 | `unknown` | 0 | — |
| 6 | `download` | 下载文件 | `unknown` | 0 | — |

## `open_url` 打开网址

- **description**：以默认浏览器打开指定 http/https 链接
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 存在可用网络
  - 设备 mWakefulness=Awake（C1）
- **evidence**：
  - `pm_resolution` com.android.browser/.BrowserActivity 回应 VIEW + http scheme，isDefault=true ← cmd package resolve-activity（只读查询）
  - `manifest_component` com.android.browser.BrowserActivity exported=true ← apps/browser/static_manifest.json
- **notes**：这是本轮唯一有系统级证据（PM 解析 + isDefault）的能力，但依然没有真机执行记录，因此只能是 discovered。

## `web_search` 网页搜索

- **description**：在浏览器内输入关键词进行网页搜索
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 存在可用网络
  - 搜索引擎已配置
- **evidence**：
  - `manifest_component` com.android.browser.SearchActivity ← apps/browser/static_manifest.json
  - `manifest_component` com.android.browser.fullsearch.FullSearchActivity ← apps/browser/static_manifest.json
- **notes**：有搜索 Activity，不证明默认搜索引擎、也不证明搜索结果页结构稳定。

## `bookmark` 书签

- **description**：查看与搜索书签
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 存在已保存书签
- **evidence**：
  - `manifest_component` com.android.browser.bookmark.activity.BookmarkSearchActivity ← apps/browser/static_manifest.json

## `scan_qr` 扫码

- **description**：扫描二维码并跳转
- **status**：`discovered`（已发现入口）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 相机权限
- **evidence**：
  - `manifest_component` miui.browser.qrcode.ScannerActivity ← apps/browser/static_manifest.json

## `tab_manage` 多标签管理

- **description**：新建、切换、关闭标签页
- **status**：`unknown`（尚未确认）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - （未记录）
- **evidence**：
  - （空）无任何静态或实测证据
- **notes**：静态未定位到语义明确的标签管理组件。

## `download` 下载文件

- **description**：下载网页文件并管理下载列表
- **status**：`unknown`（尚未确认）
- **last_verified_at**：`null`（从未验证）
- **preconditions**：
  - 存储权限
  - 存在可用网络
- **evidence**：
  - （空）无任何静态或实测证据
- **notes**：未验证。下载会写入存储，属有副作用操作，需单独获批。

