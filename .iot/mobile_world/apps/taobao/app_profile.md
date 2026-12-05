# 淘宝 · app_profile

> 本文件由 `knowledge.json` + M0 数据渲染生成，**请勿手工编辑**（改源后重跑 `tools/build_knowledge.py`）。

## 基本信息

| 字段 | 值 | 来源 |
|---|---|---|
| 应用显示名称 | `淘宝` | M0 `device_profile.json#/apps/items`（源自 APK 的 ARSC/manifest，非包名推测） |
| 包名 | `com.taobao.taobao` | M0 `device_profile.json#/apps/items` |
| 当前安装版本 | `10.50.0` | M0 `apps.items.version_name` |
| versionCode | `731` | M0 `apps.items.version_code` |
| 是否可启动 | `true`（launchable） | M0 `apps.items.launchable` |
| 启动 Activity | `com.taobao.tao.welcome.Welcome` | M0 `raw/launcher.txt`（LAUNCHER 意图清单） |
| 应用类型 | 电商购物 | 人工归类（基于用途，非系统字段） |
| 主要用途 | 商品浏览、搜索、下单与订单管理 | 人工归类 |

## 支持的系统环境（静态声明）

| 字段 | 值 | 来源 |
|---|---|---|
| 当前设备 | `xiaomi-nabu-c484ae7` | M0 `device_id` |
| Android / API | 11 / 30 | M0 `system` |
| minSdkVersion | `21` | APK `AndroidManifest.xml` 静态解包 |
| targetSdkVersion | `33` | APK `AndroidManifest.xml` 静态解包 |
| 屏幕形态 | tablet | M0 `ro.build.characteristics` |
| APK 路径 | `/data/app/~~9jvXyV3JQuUsX_jNb6u-aA==/com.taobao.taobao-7ljVXx6xzoGYePCBKzOLcA==/base.apk` | M0 `labels.json` |

## APK 组件画像（静态）

| 组件类型 | 声明数 | 其中 exported |
|---|---:|---:|
| activity | 465 | 64 |
| activity-alias | 1 | 1 |
| service | 170 | 30 |
| receiver | 62 | 33 |
| provider | 13 | 1 |

- 声明权限数：**96**
- 声明硬件特性：`android.hardware.camera`, `android.hardware.camera.autofocus`, `android.hardware.location`, `android.hardware.location.gps`, `android.hardware.location.network`, `android.hardware.wifi`, `android.hardware.microphone`, `android.hardware.bluetooth_le`, `android.hardware.camera.front`

## 信息来源

- `inventory`：.iot/device_profile/device_profile.json -> apps.items[package=com.taobao.taobao]
- `launch_activity`：.iot/device_profile/raw/launcher.txt
- `manifest`：apps/taobao/static_manifest.json（由 APK 静态解包得出，未启动应用）
- `no_inference`：本文件不含任何未经静态证据或实测支撑的结论

## 未确认项

- 登录状态、账号信息：静态不可得
- 应用内控件 id / 文案：需真机 UI 树
- 实际界面截图：本阶段禁止启动应用，无截图

