"""应用名 → 包名。给"我想打开百词斩"这句话一个不需要猜的答案。

## 为什么需要这张表

`launch_app` 原本只收包名，而模型不知道"百词斩"对应哪个包。真机实测里它为此
**连续猜了 15 次包名**，最后打开了一个不相干的 app（`cn.com.langeasy.LangEasyLexis`），
用户的反应是「这不是的呀」。工具说明里写了"别一个个猜"，但它没有别的路可走——
知道该做什么、不知道怎么做，只能猜。

表里的包名必须**在真机上核对过**：点桌面上的图标，看前台是哪个包。写错一行比没有
这一行更糟——模型会笃定地打开错的 App，工具还会照实报"前台已切换"，
最后用户读到的是「百词斩已成功打开」。

## 两段式，不是一个表

- `THIRD_PARTY`：**跨机型一致**。淘宝在所有 Android 手机上都是 `com.taobao.taobao`，
  同一个 APK、同一套界面。这张表可以分发、可以共享、可以当成"公共地图"的一部分。
- `SYSTEM_HINTS`：**只作提示**。系统 app 的包名随 ROM 变（华为相册 `com.android.gallery3d`、
  小米相册 `com.miui.gallery`、三星又是另一个），命中不了很正常，命中不了就走
  `mobile_find_app` 从桌面上按图标文字找。

把这两类混成一张表是有害的：系统 app 命中失败时，模型会以为"表里没有这个 app"，
而实际上可能只是 ROM 不同。

## 表里没有的 app 怎么办

`mobile_find_app(name)`：回桌面 → 读控件树 → 按图标文字找 → 点开。桌面图标上的名字
就是用户叫它的名字，这是唯一对**任意** app 都成立的定位方式，不需要任何预置数据。
"""

from __future__ import annotations

# 第三方 app：跨机型、跨版本都稳定，可以放心按名字解析。
THIRD_PARTY: dict[str, str] = {
    # —— 社交 ——
    "微信": "com.tencent.mm",
    "QQ": "com.tencent.mobileqq",
    "微博": "com.sina.weibo",
    "钉钉": "com.alibaba.android.rimet",
    "飞书": "com.ss.android.lark",
    "Telegram": "org.telegram.messenger",
    "WhatsApp": "com.whatsapp",
    # —— 电商 ——
    "淘宝": "com.taobao.taobao",
    "京东": "com.jingdong.app.mall",
    "拼多多": "com.xunmeng.pinduoduo",
    "闲鱼": "com.taobao.idlefish",
    "唯品会": "com.achievo.vipshop",
    # —— 生活服务 ——
    "美团": "com.sankuai.meituan",
    "大众点评": "com.dianping.v1",
    "饿了么": "me.ele",
    "支付宝": "com.eg.android.AlipayGphone",
    "云闪付": "com.unionpay",
    # —— 出行 ——
    "高德地图": "com.autonavi.minimap",
    "百度地图": "com.baidu.BaiduMap",
    "滴滴出行": "com.sdu.didi.psnger",
    "12306": "com.MobileTicket",
    # —— 内容 ——
    "抖音": "com.ss.android.ugc.aweme",
    "快手": "com.smile.gifmaker",
    "bilibili": "tv.danmaku.bili",
    "哔哩哔哩": "tv.danmaku.bili",
    "小红书": "com.xingin.xhs",
    "知乎": "com.zhihu.android",
    "豆瓣": "com.douban.frodo",
    # —— 音视频 ——
    "网易云音乐": "com.netease.cloudmusic",
    "QQ音乐": "com.tencent.qqmusic",
    "喜马拉雅": "com.ximalaya.ting.android",
    "腾讯视频": "com.tencent.qqlive",
    "爱奇艺": "com.qiyi.video",
    "优酷": "com.youku.phone",
    # —— 阅读学习 ——
    "番茄小说": "com.dragon.read",
    "微信读书": "com.tencent.weread",
    # 2026-12-06 真机核对（小米平板 5）：点桌面「百词斩」图标，前台是
    # com.jiongji.andriod.card/com.baicizhan.main.activity.MainTabActivity。
    # 这台平板上的 cn.com.langeasy.LangEasyLexis 是另一个 App，别再写成它。
    "百词斩": "com.jiongji.andriod.card",
    # —— 浏览器 ——
    "Chrome": "com.android.chrome",
}

# 系统 app：包名随 ROM 变，这里只放最常见的几种，**命中不了是正常的**。
SYSTEM_HINTS: dict[str, str] = {
    "设置": "com.android.settings",
    "时钟": "com.android.deskclock",
    "日历": "com.android.calendar",
    "相机": "com.android.camera",
    "计算器": "com.android.calculator2",
    "文件管理": "com.android.documentsui",
    "浏览器": "com.android.browser",
}


def resolve(name: str) -> str | None:
    """按应用名找包名；找不到返回 None（**不要猜**）。"""
    key = name.strip()
    if not key:
        return None
    for table in (THIRD_PARTY, SYSTEM_HINTS):
        direct = table.get(key)
        if direct is not None:
            return direct
        # 大小写与空格不敏感：模型常把 "bilibili" 写成 "Bilibili"、"QQ音乐" 写成 "qq音乐"。
        folded = key.casefold()
        for app_name, package in table.items():
            if app_name.casefold() == folded:
                return package
    return None


def known_names() -> list[str]:
    """表里支持的第三方应用名，用于在报错时告诉模型"这些我认识"。"""
    return list(THIRD_PARTY)


__all__ = ["SYSTEM_HINTS", "THIRD_PARTY", "known_names", "resolve"]
