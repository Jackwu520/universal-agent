# 微信 · app_profile

> 本文件由 `knowledge.json` + M0 数据渲染生成，**请勿手工编辑**（改源后重跑 `tools/build_knowledge.py`）。

## 基本信息

| 字段 | 值 | 来源 |
|---|---|---|
| 应用显示名称 | `微信` | M0 `device_profile.json#/apps/items`（源自 APK 的 ARSC/manifest，非包名推测） |
| 包名 | `com.tencent.mm` | M0 `device_profile.json#/apps/items` |
| 当前安装版本 | `8.0.66` | M0 `apps.items.version_name` |
| versionCode | `2980` | M0 `apps.items.version_code` |
| 是否可启动 | `true`（launchable） | M0 `apps.items.launchable` |
| 启动 Activity | `com.tencent.mm.ui.LauncherUI` | M0 `raw/launcher.txt`（LAUNCHER 意图清单） |
| 应用类型 | 即时通讯 | 人工归类（基于用途，非系统字段） |
| 主要用途 | 联系人聊天、群聊、朋友圈、扫码与支付 | 人工归类 |

## 支持的系统环境（静态声明）

| 字段 | 值 | 来源 |
|---|---|---|
| 当前设备 | `xiaomi-nabu-c484ae7` | M0 `device_id` |
| Android / API | 11 / 30 | M0 `system` |
| minSdkVersion | `24` | APK `AndroidManifest.xml` 静态解包 |
| targetSdkVersion | `34` | APK `AndroidManifest.xml` 静态解包 |
| 屏幕形态 | tablet | M0 `ro.build.characteristics` |
| APK 路径 | `/data/app/~~kFeC0flkxCzTCDzUAGArmA==/com.tencent.mm-XEVtwxlMfeFOGszXVqmWCg==/base.apk` | M0 `labels.json` |

## APK 组件画像（静态）

| 组件类型 | 声明数 | 其中 exported |
|---|---:|---:|
| activity | 1999 | 25 |
| service | 120 | 9 |
| receiver | 45 | 7 |
| provider | 28 | 13 |

- 声明权限数：**97**
- 声明硬件特性：`android.hardware.camera`, `android.hardware.camera.autofocus`, `android.hardware.bluetooth`, `android.hardware.location`, `android.hardware.location.gps`, `android.hardware.location.network`, `android.hardware.microphone`, `android.hardware.telephony`, `android.hardware.touchscreen`, `android.hardware.wifi`, `android.hardware.usb.host`, `android.hardware.usb.accessory`, `android.hardware.bluetooth_le`

## 信息来源

- `inventory`：.iot/device_profile/device_profile.json -> apps.items[package=com.tencent.mm]
- `launch_activity`：.iot/device_profile/raw/launcher.txt
- `manifest`：apps/wechat/static_manifest.json（由 APK 静态解包得出，未启动应用）
- `no_inference`：本文件不含任何未经静态证据或实测支撑的结论

## 未确认项

- 登录状态、账号信息：静态不可得
- 应用内控件 id / 文案：需真机 UI 树
- 实际界面截图：本阶段禁止启动应用，无截图

