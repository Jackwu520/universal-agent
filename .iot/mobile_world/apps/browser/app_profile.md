# 浏览器 · app_profile

> 本文件由 `knowledge.json` + M0 数据渲染生成，**请勿手工编辑**（改源后重跑 `tools/build_knowledge.py`）。

## 基本信息

| 字段 | 值 | 来源 |
|---|---|---|
| 应用显示名称 | `浏览器` | M0 `device_profile.json#/apps/items`（源自 APK 的 ARSC/manifest，非包名推测） |
| 包名 | `com.android.browser` | M0 `device_profile.json#/apps/items` |
| 当前安装版本 | `14.6.74` | M0 `apps.items.version_name` |
| versionCode | `200610600` | M0 `apps.items.version_code` |
| 是否可启动 | `true`（launchable） | M0 `apps.items.launchable` |
| 启动 Activity | `com.android.browser.launch.SplashActivity` | M0 `raw/launcher.txt`（LAUNCHER 意图清单） |
| 应用类型 | 浏览器 | 人工归类（基于用途，非系统字段） |
| 主要用途 | 网页浏览、网页搜索、书签与下载 | 人工归类 |

## 支持的系统环境（静态声明）

| 字段 | 值 | 来源 |
|---|---|---|
| 当前设备 | `xiaomi-nabu-c484ae7` | M0 `device_id` |
| Android / API | 11 / 30 | M0 `system` |
| minSdkVersion | `28` | APK `AndroidManifest.xml` 静态解包 |
| targetSdkVersion | `34` | APK `AndroidManifest.xml` 静态解包 |
| 屏幕形态 | tablet | M0 `ro.build.characteristics` |
| APK 路径 | `/data/app/~~CS-oRV0gZqXiuyzrPe_7uw==/com.android.browser-7OPhFGyEtGdhp8cVJxJGvQ==/base.apk` | M0 `labels.json` |

## APK 组件画像（静态）

| 组件类型 | 声明数 | 其中 exported |
|---|---:|---:|
| activity | 178 | 26 |
| activity-alias | 1 | 1 |
| service | 29 | 11 |
| receiver | 18 | 10 |
| provider | 30 | 12 |

- 声明权限数：**86**
- 声明硬件特性：`android.hardware.camera`, `android.hardware.camera.front`, `android.hardware.camera.autofocus`, `android.hardware.camera.flash`, `android.hardware.screen.landscape`, `android.hardware.wifi`

## 信息来源

- `inventory`：.iot/device_profile/device_profile.json -> apps.items[package=com.android.browser]
- `launch_activity`：.iot/device_profile/raw/launcher.txt
- `manifest`：apps/browser/static_manifest.json（由 APK 静态解包得出，未启动应用）
- `default_browser_evidence`：cmd package resolve-activity -a VIEW -c BROWSABLE -d https://example.com -> com.android.browser/.BrowserActivity, isDefault=true（只读意图解析）
- `no_inference`：本文件不含任何未经静态证据或实测支撑的结论

## 未确认项

- 登录状态、账号信息：静态不可得
- 应用内控件 id / 文案：需真机 UI 树
- 实际界面截图：本阶段禁止启动应用，无截图

