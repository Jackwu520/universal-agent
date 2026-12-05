# -*- coding: utf-8 -*-
"""从 APK 静态提取 manifest 事实（只读，不启动应用）。

数据来源优先级：
1. .iot/device_profile/device_profile.json  —— 名称/版本/可启动（M0 唯一真源）
2. .iot/device_profile/raw/launcher.txt     —— 启动 Activity 组件名（M0 原始证据）
3. .iot/device_profile/labels.json          —— apk 绝对路径 + name_source
4. <apk>/AndroidManifest.xml                —— uses-sdk / 组件声明（本脚本解析）

不写回 M0，只输出到 mobile_world/apps/<app_id>/static_manifest.json
"""
import json
import os
import re
import subprocess
import sys

MW = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DP = os.path.join(os.path.dirname(MW), "device_profile")
sys.path.insert(0, DP)
import apkutil  # noqa: E402

ADB = r"E:\industry-agent\.iot\android\platform-tools\adb.exe"
SERIAL = "c484ae7"

PILOTS = {
    "taobao": "com.taobao.taobao",
    "wechat": "com.tencent.mm",
    "browser": "com.android.browser",
}

# 只用于"标注候选入口"，不作为能力已验证的证据
KEYWORDS = ["search", "login", "webview", "share", "scan", "cart", "pay",
            "message", "contact", "setting", "main", "home", "splash", "welcome"]


def load(name):
    with open(os.path.join(DP, name), encoding="utf-8") as f:
        return json.load(f)


def launcher_map():
    """从 M0 raw/launcher.txt 解析 package -> [components]"""
    out = {}
    p = os.path.join(DP, "raw", "launcher.txt")
    cur = None
    for line in open(p, encoding="utf-8", errors="replace"):
        s = line.strip()
        if s.startswith("Activity #"):
            continue
        m = re.match(r"^([A-Za-z][\w.]*)/([\w.$]+)$", s)
        if m:
            pkg, act = m.group(1), m.group(2)
            out.setdefault(pkg, []).append(act)
    return out


def unzip_p(apk, member, timeout=120):
    p = subprocess.run([ADB, "-s", SERIAL, "exec-out",
                        "unzip -p '%s' %s" % (apk, member)],
                       capture_output=True, timeout=timeout)
    return p.stdout


def attr_int(attrs, name):
    v = attrs.get(name)
    if not v:
        return None
    lit, dtype, data = v
    if dtype in (0x10, 0x11):  # INT_DEC / INT_HEX
        return data
    if dtype == 0x03 and lit:
        try:
            return int(lit)
        except ValueError:
            return lit
    return None


def attr_str(attrs, name):
    v = attrs.get(name)
    if not v:
        return None
    lit, dtype, data = v
    if dtype == 0x03:
        return lit
    if dtype == 0x01:
        return "res:0x%08x" % data
    if dtype in (0x12,):  # BOOLEAN
        return bool(data)
    return data


def parse_manifest(buf):
    nodes = apkutil.parse_axml(buf)
    info = {
        "manifest_package": None,
        "uses_sdk": {},
        "permissions_declared": [],
        "uses_permissions": [],
        "features": [],
        "application": {},
        "components": {"activity": [], "activity-alias": [], "service": [],
                       "receiver": [], "provider": []},
    }
    for elem, attrs in nodes:
        if elem == "manifest":
            info["manifest_package"] = attr_str(attrs, "package")
            info["version_name"] = attr_str(attrs, "versionName")
            info["version_code"] = attr_int(attrs, "versionCode")
        elif elem == "uses-sdk":
            info["uses_sdk"] = {
                "minSdkVersion": attr_int(attrs, "minSdkVersion"),
                "targetSdkVersion": attr_int(attrs, "targetSdkVersion"),
            }
        elif elem == "permission":
            n = attr_str(attrs, "name")
            if n:
                info["permissions_declared"].append(n)
        elif elem == "uses-permission":
            n = attr_str(attrs, "name")
            if n:
                info["uses_permissions"].append(n)
        elif elem == "uses-feature":
            n = attr_str(attrs, "name")
            if n:
                info["features"].append(n)
        elif elem == "application":
            info["application"] = {
                "label_present": "label" in attrs,
                "label_raw": attr_str(attrs, "label"),
                "name": attr_str(attrs, "name"),
                "debuggable": attr_str(attrs, "debuggable"),
                "allowBackup": attr_str(attrs, "allowBackup"),
            }
        elif elem in info["components"]:
            entry = {
                "name": attr_str(attrs, "name"),
                "exported": attr_str(attrs, "exported"),
                "permission": attr_str(attrs, "permission"),
            }
            info["components"][elem].append(entry)
    return info


def main():
    prof = load("device_profile.json")
    labels = load("labels.json")
    lm = launcher_map()

    items = {i["package"]: i for i in prof["apps"]["items"]}
    summary = {}

    for app_id, pkg in PILOTS.items():
        it = items.get(pkg)
        if not it:
            print("%-8s %s 未安装，跳过" % (app_id, pkg))
            summary[app_id] = {"installed": False, "package": pkg}
            continue

        lab = labels.get(pkg, {})
        apk = lab.get("apk")
        man_bytes = unzip_p(apk, "AndroidManifest.xml") if apk else b""
        info = parse_manifest(man_bytes) if len(man_bytes) > 16 else {}

        # 启动入口：优先 M0 launcher.txt（唯一真源）
        launchers = lm.get(pkg, [])

        rec = {
            "_source": {
                "identity": "device_profile.json (M0)",
                "launch_activity": "device_profile/raw/launcher.txt (M0 原始证据)",
                "apk_path": "labels.json[%s].apk (M0)" % pkg,
                "manifest": "adb exec-out unzip -p <apk> AndroidManifest.xml（只读静态解包，未启动应用）",
            },
            "app_id": app_id,
            "package": pkg,
            "display_name": it["name"],
            "name_source": lab.get("source"),
            "version_name": it["version_name"],
            "version_code": it["version_code"],
            "launchable": it["launchable"],
            "apk_path": apk,
            "apk_size_bytes": None,
            "launch_activities": launchers,
            "manifest": {
                "manifest_package": info.get("manifest_package"),
                "version_name_in_apk": info.get("version_name"),
                "version_code_in_apk": info.get("version_code"),
                "uses_sdk": info.get("uses_sdk"),
                "application": info.get("application"),
                "component_counts": {k: len(v) for k, v in info.get("components", {}).items()},
                "exported_component_counts": {
                    k: sum(1 for c in v if c.get("exported") is True)
                    for k, v in info.get("components", {}).items()
                },
                "permissions_requested_count": len(info.get("uses_permissions", [])),
                "permissions_requested_sample": info.get("uses_permissions", [])[:25],
                "permissions_declared": info.get("permissions_declared", [])[:15],
                "uses_features": info.get("features", []),
                "manifest_bytes": len(man_bytes),
            },
            "candidate_entry_components": {},
        }

        # 关键词命中的组件，仅作"发现入口"的静态证据
        for kw in KEYWORDS:
            hits = []
            for kind, comps in info.get("components", {}).items():
                if kind not in ("activity", "activity-alias"):
                    continue
                for c in comps:
                    n = (c.get("name") or "").lower()
                    if kw in n:
                        hits.append(c.get("name"))
            if hits:
                rec["candidate_entry_components"][kw] = hits[:8]

        outdir = os.path.join(MW, "apps", app_id)
        os.makedirs(outdir, exist_ok=True)
        with open(os.path.join(outdir, "static_manifest.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)

        summary[app_id] = {
            "installed": True, "package": pkg, "name": it["name"],
            "version": it["version_name"], "launchers": launchers,
            "sdk": info.get("uses_sdk"),
            "components": rec["manifest"]["component_counts"],
            "kw_hits": {k: len(v) for k, v in rec["candidate_entry_components"].items()},
        }
        print("%-8s %-24s %-10s launcher=%s" % (
            app_id, pkg, it["version_name"], launchers))

    print()
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
