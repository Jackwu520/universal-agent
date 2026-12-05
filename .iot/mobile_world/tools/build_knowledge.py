# -*- coding: utf-8 -*-
"""由 knowledge.json（唯一手写知识源）+ M0 数据，生成：

- device_registry/devices.json
- app_registry/apps.json
- apps/<id>/app_profile.md      （渲染，不手写）
- apps/<id>/capabilities.md     （渲染）
- apps/<id>/workflows.md        （渲染）
- apps/<id>/verification.json   （渲染，供查询接口消费）

手写文件只有 knowledge.json 与 limitations.md。
这样做的原因：18 个知识文件里只要有一处手抄，就会出现"M0 说 A、知识库说 B"的分叉。
"""
import datetime
import json
import os

MW = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DP = os.path.join(os.path.dirname(MW), "device_profile")
APP_IDS = ["taobao", "wechat", "browser"]

STATUS_ZH = {
    "discovered": "已发现入口",
    "explored": "已探索操作方式",
    "verified": "真机已验证",
    "unknown": "尚未确认",
    "stale": "已过期",
    "invalid": "已失效",
}


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def dump(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- devices.json
def build_devices(prof):
    d = prof["display"]
    c = prof["connection"]
    dev = {
        "device_id": prof["device_id"],
        "display_name": "小米平板 5",
        "model": prof["system"]["model"],
        "brand": prof["system"]["brand"],
        "codename": prof["system"]["device_codename"],
        "form_factor": prof["system"]["form_factor"],
        "android_version": prof["system"]["android_version"],
        "api_level": prof["system"]["api_level"],
        "miui_version": prof["system"]["miui_version_name"],
        "build_incremental": prof["system"]["build_incremental"],
        "cpu_abi": prof["system"]["cpu_abi"],
        "transports": {
            "usb": {"serial": c["usb"]["serial"], "state": c["usb"]["state"]},
            "wifi": {
                "serial": c["wifi"]["serial"],
                "state": c["wifi"]["state"],
                "host_ip": c["wifi"]["host_ip"],
                "iface": c["wifi"]["iface"],
                "survives_cable_pull": c["wifi"]["survives_cable_pull"],
            },
        },
        "display": {
            "physical_size_px": d["physical_size_px"],
            "current_size_px": d["current_size_px"],
            "app_area_px": d["app_area_px"],
            "density_dpi": d["density_dpi"],
            "rotation": d["rotation"],
            "orientation": d["orientation"],
            "rotation_locked": d["rotation_locked"],
            "coordinate_space": "%dx%d" % tuple(d["current_size_px"]),
            "note": d["coordinate_space_note"],
        },
        "default_browser": {
            "app_id": "browser",
            "package": "com.android.browser",
            "handler_component": "com.android.browser/.BrowserActivity",
            "is_default": True,
            "evidence": "cmd package resolve-activity -a VIEW -c BROWSABLE -d https://example.com -> isDefault=true，结果仅 1 个 activity",
            "chrome_installed": False,
        },
        "browsers_detected": [
            {
                "package": "com.android.browser",
                "display_name": "浏览器",
                "version_name": "14.6.74",
                "handles_http_view": True,
                "is_default": True,
                "evidence": "PM 意图解析返回该组件且 isDefault=true",
            },
            {
                "package": "com.tencent.mtt",
                "display_name": "QQ浏览器",
                "version_name": "19.1.5.5085",
                "handles_http_view": False,
                "is_default": False,
                "evidence": "cmd package query-activities -a VIEW -c BROWSABLE -d http://example.com 结果中未出现该包",
                "note": "查询结果只说明它没有在系统里注册为 http VIEW 处理器，不代表它自身不能浏览网页",
            },
        ],
        "device_capabilities_ref": ".iot/device_profile/device_profile.json#/capabilities",
        "known_traps_ref": ".iot/device_profile/device_profile.json#/known_traps",
        "profiled_at": prof["generated_at"],
        "status": "active",
    }
    return {
        "schema_version": "1.0",
        "generated_at": now(),
        "source_of_truth": ".iot/device_profile/device_profile.json (M0 Device Intelligence)",
        "generator": "mobile_world/tools/build_knowledge.py",
        "devices": [dev],
    }


# ------------------------------------------------------------------- apps.json
def build_apps(prof, kns, statics):
    items = {i["package"]: i for i in prof["apps"]["items"]}
    apps = []
    for app_id in APP_IDS:
        k = kns[app_id]
        st = statics[app_id]
        it = items[k["package"]]
        caps = k["capabilities"]
        by_status = {}
        for cb in caps:
            by_status[cb["status"]] = by_status.get(cb["status"], 0) + 1
        apps.append({
            "app_id": app_id,
            "display_name": it["name"],
            "name_source": st.get("name_source"),
            "package_name": it["package"],
            "version_name": it["version_name"],
            "version_code": it["version_code"],
            "installed": True,
            "launchable": it["launchable"],
            "launch_activity": k["launch_activity"],
            "app_type": k["app_type"],
            "knowledge_path": "apps/%s/" % app_id,
            "knowledge_status": "static_only",
            "evidence_sources": [
                ".iot/device_profile/device_profile.json#/apps/items",
                ".iot/device_profile/raw/launcher.txt",
                "apps/%s/static_manifest.json" % app_id,
            ],
            "capability_summary": {
                "total": len(caps),
                "by_status": by_status,
                "verified": by_status.get("verified", 0),
            },
            "workflow_summary": {
                "total": len(k["workflows"]),
                "by_status": {w["status"]: 1 for w in k["workflows"]},
                "verified": sum(1 for w in k["workflows"] if w["status"] == "verified"),
            },
            "last_verified_at": None,
        })
    return {
        "schema_version": "1.0",
        "generated_at": now(),
        "scope": {
            "note": "App Registry 只收录已建立知识目录的应用。350 个已安装应用的完整清单以 M0 device_profile.json 为唯一真源，此处不重复存储（审计发现 F5）",
            "full_inventory_source": ".iot/device_profile/device_profile.json#/apps/items",
            "full_inventory_count": len(prof["apps"]["items"]),
            "full_inventory_launchable": prof["apps"]["launchable"],
            "registered_count": len(apps),
        },
        "knowledge_status_enum": ["not_started", "static_only", "partially_verified", "verified", "stale"],
        "apps": apps,
    }


# --------------------------------------------------------------- 渲染：profile
def render_profile(k, st):
    m = st["manifest"]
    sdk = m["uses_sdk"] or {}
    comp = m["component_counts"]
    exp = m["exported_component_counts"]
    row = lambda a, b, c="": "| %s | %s | %s |" % (a, b, c)
    L = []
    L.append("# %s · app_profile" % k["display_name"])
    L.append("")
    L.append("> 本文件由 `knowledge.json` + M0 数据渲染生成，**请勿手工编辑**（改源后重跑 `tools/build_knowledge.py`）。")
    L.append("")
    L.append("## 基本信息")
    L.append("")
    L.append("| 字段 | 值 | 来源 |")
    L.append("|---|---|---|")
    L.append(row("应用显示名称", "`%s`" % k["display_name"], "M0 `device_profile.json#/apps/items`（源自 APK 的 ARSC/manifest，非包名推测）"))
    L.append(row("包名", "`%s`" % k["package"], "M0 `device_profile.json#/apps/items`"))
    L.append(row("当前安装版本", "`%s`" % k["version_name"], "M0 `apps.items.version_name`"))
    L.append(row("versionCode", "`%s`" % k["version_code"], "M0 `apps.items.version_code`"))
    L.append(row("是否可启动", "`true`（launchable）" if k["launchable"] else "`false`", "M0 `apps.items.launchable`"))
    L.append(row("启动 Activity", "`%s`" % k["launch_activity"], "M0 `raw/launcher.txt`（LAUNCHER 意图清单）"))
    L.append(row("应用类型", k["app_type"], "人工归类（基于用途，非系统字段）"))
    L.append(row("主要用途", k["primary_purpose"], "人工归类"))
    L.append("")
    L.append("## 支持的系统环境（静态声明）")
    L.append("")
    L.append("| 字段 | 值 | 来源 |")
    L.append("|---|---|---|")
    L.append(row("当前设备", "`%s`" % k["platform_support"]["device_id"], "M0 `device_id`"))
    L.append(row("Android / API", "%s / %s" % (k["platform_support"]["android"], k["platform_support"]["api_level"]), "M0 `system`"))
    L.append(row("minSdkVersion", "`%s`" % sdk.get("minSdkVersion"), "APK `AndroidManifest.xml` 静态解包"))
    L.append(row("targetSdkVersion", "`%s`" % sdk.get("targetSdkVersion"), "APK `AndroidManifest.xml` 静态解包"))
    L.append(row("屏幕形态", k["platform_support"]["form_factor"], "M0 `ro.build.characteristics`"))
    L.append(row("APK 路径", "`%s`" % st["apk_path"], "M0 `labels.json`"))
    L.append("")
    L.append("## APK 组件画像（静态）")
    L.append("")
    L.append("| 组件类型 | 声明数 | 其中 exported |")
    L.append("|---|---:|---:|")
    for t in ("activity", "activity-alias", "service", "receiver", "provider"):
        if comp.get(t):
            L.append("| %s | %d | %d |" % (t, comp.get(t, 0), exp.get(t, 0)))
    L.append("")
    L.append("- 声明权限数：**%d**" % m["permissions_requested_count"])
    L.append("- 声明硬件特性：%s" % (", ".join("`%s`" % x for x in m["uses_features"]) or "无"))
    L.append("")
    L.append("## 信息来源")
    L.append("")
    for kk, vv in k["source_of_truth"].items():
        L.append("- `%s`：%s" % (kk, vv))
    L.append("")
    L.append("## 未确认项")
    L.append("")
    L.append("- 登录状态、账号信息：静态不可得")
    L.append("- 应用内控件 id / 文案：需真机 UI 树")
    L.append("- 实际界面截图：本阶段禁止启动应用，无截图")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------- 渲染：capabilities
def render_caps(k):
    L = []
    L.append("# %s · capabilities" % k["display_name"])
    L.append("")
    L.append("> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。")
    L.append("> 状态词表：`discovered` 已发现入口 / `explored` 已探索操作 / `verified` 真机已验证 / `unknown` 尚未确认 / `stale` 已过期 / `invalid` 已失效。")
    L.append("> **本阶段（M1）不允许出现 `verified`**：任务书禁止启动/点击真实应用，没有任何能力具备真机执行证据。")
    L.append("")
    L.append("## 总览")
    L.append("")
    L.append("| # | capability_id | 能力 | status | 证据条数 | 最近验证 |")
    L.append("|---:|---|---|---|---:|---|")
    for i, c in enumerate(k["capabilities"], 1):
        L.append("| %d | `%s` | %s | `%s` | %d | %s |" % (
            i, c["capability_id"], c["capability_name"], c["status"],
            len(c["evidence"]), c["last_verified_at"] or "—"))
    L.append("")
    for c in k["capabilities"]:
        L.append("## `%s` %s" % (c["capability_id"], c["capability_name"]))
        L.append("")
        L.append("- **description**：%s" % c["description"])
        L.append("- **status**：`%s`（%s）" % (c["status"], STATUS_ZH.get(c["status"], c["status"])))
        L.append("- **last_verified_at**：%s" % (c["last_verified_at"] or "`null`（从未验证）"))
        L.append("- **preconditions**：")
        if c["preconditions"]:
            for p in c["preconditions"]:
                L.append("  - %s" % p)
        else:
            L.append("  - （未记录）")
        L.append("- **evidence**：")
        if c["evidence"]:
            for e in c["evidence"]:
                L.append("  - `%s` %s ← %s" % (e["type"], e["value"], e["source"]))
        else:
            L.append("  - （空）无任何静态或实测证据")
        if c.get("notes"):
            L.append("- **notes**：%s" % c["notes"])
        L.append("")
    return "\n".join(L)


# ------------------------------------------------------------ 渲染：workflows
def render_workflows(k):
    L = []
    L.append("# %s · workflows" % k["display_name"])
    L.append("")
    L.append("> 本文件由 `knowledge.json` 渲染生成，**请勿手工编辑**。")
    L.append("> 全部流程为**待验证**（status 均为 `unknown`），不得被上层当作可执行指令直接下发。")
    L.append("")
    for w in k["workflows"]:
        L.append("## `%s`" % w["workflow_id"])
        L.append("")
        L.append("- **目标**：%s" % w["goal"])
        L.append("- **status**：`%s`" % w["status"])
        L.append("- **坐标系**：`%s`" % w["coordinate_space"])
        L.append("- **当前阻断原因**：%s" % w.get("blocked_by", "—"))
        if w.get("note"):
            L.append("- **备注**：%s" % w["note"])
        L.append("")
        L.append("**前置条件**")
        L.append("")
        for p in w["preconditions"]:
            L.append("- [ ] %s" % p)
        L.append("")
        L.append("**步骤**")
        L.append("")
        L.append("| # | action | 目标/说明 |")
        L.append("|---:|---|---|")
        for s in w["steps"]:
            tgt = s.get("target") or s.get("note") or ""
            L.append("| %d | `%s` | %s |" % (s["step"], s["action"], tgt))
        L.append("")
        L.append("**成功条件**")
        L.append("")
        for s in w["success_criteria"]:
            L.append("- %s" % s)
        L.append("")
        L.append("**失败模式**")
        L.append("")
        for s in w["failure_modes"]:
            L.append("- %s" % s)
        L.append("")
        L.append("**验证证据**：%s" % ("无" if not w["evidence"] else w["evidence"]))
        L.append("")
        L.append("---")
        L.append("")
    return "\n".join(L)


# ------------------------------------------------------- 渲染：verification.json
def render_verification(k, device_id):
    recs = []
    for c in k["capabilities"]:
        recs.append({
            "capability_id": c["capability_id"],
            "capability_name": c["capability_name"],
            "description": c["description"],
            "status": c["status"],
            "verified_at": c["last_verified_at"],
            "device_id": None,
            "evidence": c["evidence"],
            "preconditions": c["preconditions"],
            "notes": c.get("notes", ""),
        })
    by_status = {}
    for r in recs:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {
        "app_id": k["app_id"],
        "package_name": k["package"],
        "app_version": k["version_name"],
        "device_id": device_id,
        "generated_at": now(),
        "generator": "mobile_world/tools/build_knowledge.py",
        "rules": [
            "不能因为 APK 存在就认定功能可用",
            "不能因为按钮存在就认定工作流成功",
            "不能因为 ADB exit code=0 就认定操作成功",
            "不允许 LLM 自行把 unknown 改成 verified",
            "verified 必须有真实设备执行证据（截图/像素差/前台变化）",
            "应用升级后 status 应重新评估为 stale",
        ],
        "verification_records": recs,
        "workflow_records": [
            {
                "workflow_id": w["workflow_id"],
                "goal": w["goal"],
                "status": w["status"],
                "verified_at": w["verified_at"],
                "evidence": w["evidence"],
                "blocked_by": w.get("blocked_by"),
            }
            for w in k["workflows"]
        ],
        "summary": {
            "capability_total": len(recs),
            "capability_by_status": by_status,
            "verified_capabilities": by_status.get("verified", 0),
            "workflow_total": len(k["workflows"]),
            "verified_workflows": sum(1 for w in k["workflows"] if w["status"] == "verified"),
        },
    }


def main():
    prof = load(os.path.join(DP, "device_profile.json"))
    kns, statics = {}, {}
    for a in APP_IDS:
        kns[a] = load(os.path.join(MW, "apps", a, "knowledge.json"))
        statics[a] = load(os.path.join(MW, "apps", a, "static_manifest.json"))

    dump(os.path.join(MW, "device_registry", "devices.json"), build_devices(prof))
    dump(os.path.join(MW, "app_registry", "apps.json"), build_apps(prof, kns, statics))

    for a in APP_IDS:
        d = os.path.join(MW, "apps", a)
        for name, text in [
            ("app_profile.md", render_profile(kns[a], statics[a])),
            ("capabilities.md", render_caps(kns[a])),
            ("workflows.md", render_workflows(kns[a])),
        ]:
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(text + "\n")
        dump(os.path.join(d, "verification.json"),
             render_verification(kns[a], prof["device_id"]))
        print("已生成 apps/%s/{app_profile.md, capabilities.md, workflows.md, verification.json}" % a)

    print("已生成 device_registry/devices.json、app_registry/apps.json")


if __name__ == "__main__":
    main()
