# -*- coding: utf-8 -*-
"""MobileWorldKnowledge —— Universal Agent 读取手机应用知识的统一入口。

设计约束（对应任务书第九步）：
1. 只读本地知识文件，**不含任何写方法**（本类没有任何 save / update / mark_verified）；
2. 返回结构化 dict / list，可直接 json.dumps；
3. 原样保留 discovered / explored / verified / unknown / stale / invalid / unsupported / failed
   八态；不得自行升级状态；
4. 不调用 Open-AutoGLM，不碰设备，不发起 ADB 命令；
5. 对外方法签名稳定，内部文件布局可演进（通过 app_registry 间接寻址）。

数据来源：
- app_registry/apps.json          应用索引（已建档应用）
- .iot/device_profile/device_profile.json   全量安装清单与设备信息（M0 唯一真源）
- apps/<app_id>/knowledge.json    应用知识源
- apps/<app_id>/verification.json 可信度记录

命令行自检：
    python mobile_world_knowledge.py demo
    python mobile_world_knowledge.py apps
    python mobile_world_knowledge.py profile taobao
    python mobile_world_knowledge.py caps wechat
    python mobile_world_knowledge.py search 搜索
    python mobile_world_knowledge.py flows browser
    python mobile_world_knowledge.py verify taobao
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = HERE
DEFAULT_M0 = os.path.join(os.path.dirname(HERE), "device_profile", "device_profile.json")

STATUSES = ("discovered", "explored", "verified", "unknown", "stale", "invalid",
            "unsupported", "failed")


class MobileWorldKnowledge:
    """手机应用知识只读查询接口。"""

    def __init__(self, root=None, m0_profile_path=None):
        self.root = root or DEFAULT_ROOT
        self.m0_path = m0_profile_path or DEFAULT_M0
        self._cache = {}

    # ---------------------------------------------------------------- 内部读取
    def _load(self, rel_path):
        p = os.path.join(self.root, rel_path)
        if p in self._cache:
            return self._cache[p]
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        self._cache[p] = data
        return data

    def _registry(self):
        return self._load(os.path.join("app_registry", "apps.json"))

    def _m0(self):
        return self._load(os.path.relpath(self.m0_path, self.root))

    def _app_entry(self, app_id):
        for a in self._registry()["apps"]:
            if a["app_id"] == app_id:
                return a
        return None

    def _knowledge(self, app_id):
        entry = self._app_entry(app_id)
        if not entry:
            return None
        return self._load(os.path.join(entry["knowledge_path"], "knowledge.json"))

    # ------------------------------------------------------------------ 设备层
    def get_device(self, device_id=None):
        """返回设备档案（默认第一台，也是当前唯一一台）。"""
        devs = self._load(os.path.join("device_registry", "devices.json"))["devices"]
        if device_id is None:
            return devs[0]
        for d in devs:
            if d["device_id"] == device_id:
                return d
        return None

    def get_known_traps(self):
        """返回 M0 记录的已知陷阱（设备级约束，所有工作流都应读取）。"""
        return self._m0().get("known_traps", [])

    def get_device_capabilities(self):
        """返回设备级能力矩阵（注意：这不是应用能力）。

        两层合并：
        - `m0_*`：M0 device_profile.json 的 11 verified / 11 unknown（只读上游，不修改）
        - `m15_*`：M1.5 增量，来自 system_knowledge/device_capabilities.json

        两者都是设备级。**不得**与 get_capabilities(app_id) 的结果混用。
        """
        c = self._m0()["capabilities"]
        out = {
            "scope": "device",
            # ↓ 以下三个键保持 M1 原有语义与命名（M0 层），不因 M1.5 而改变含义
            "verified": c["verified"],
            "unknown": c["unknown"],
            "failed": c.get("failed", {}),
            "m0_layer_note": "以上 verified/unknown/failed 仅指 M0 采集的设备基础能力（adb/screencap/tap/swipe 等）",
            "note": "设备支持 tap/swipe/input text 不代表任何应用的能力已验证，请勿跨层推断",
        }
        # M1.5 增量设备能力（缺失文件时降级为 None，不影响 M0 部分）
        extra_path = os.path.join("system_knowledge", "device_capabilities.json")
        try:
            dc = self._load(extra_path)
        except FileNotFoundError:
            out["m15_capabilities"] = None
            out["m15_note"] = "未找到 system_knowledge/device_capabilities.json"
            return out

        caps = dc.get("capabilities", [])
        by_status = {}
        for cap in caps:
            by_status.setdefault(cap["status"], []).append(cap["capability_id"])
        out["m15_capabilities"] = caps
        out["m15_summary"] = {
            "total": len(caps),
            "by_status": {k: v for k, v in sorted(by_status.items())},
            "execution_paths": {cap["capability_id"]: cap["execution_path"] for cap in caps},
        }
        out["m15_note"] = dc.get("execution_path_rule")
        return out

    def get_device_capability(self, capability_id):
        """按 capability_id 查单条设备级能力（M0 与 M1.5 两层都查）。"""
        dc_path = os.path.join("system_knowledge", "device_capabilities.json")
        try:
            for cap in self._load(dc_path).get("capabilities", []):
                if cap["capability_id"] == capability_id:
                    return cap
        except FileNotFoundError:
            pass
        return None


    # ------------------------------------------------------------------ 应用层
    def list_apps(self, only_registered=False, launchable_only=False):
        """返回已安装应用及其基本信息。

        默认返回 M0 全量清单（350 条），并对已建档应用附加 app_id / knowledge_status。
        only_registered=True 时只返回已建立知识目录的应用。
        """
        apps = self._registry()["apps"]
        reg = {a["package_name"]: a for a in apps}
        out = []
        for it in self._m0()["apps"]["items"]:
            r = reg.get(it["package"])
            if only_registered and not r:
                continue
            if launchable_only and not it["launchable"]:
                continue
            out.append({
                "package": it["package"],
                "display_name": it["name"],
                "version_name": it["version_name"],
                "version_code": it["version_code"],
                "launchable": it["launchable"],
                "registered": bool(r),
                "app_id": r["app_id"] if r else None,
                "knowledge_status": r["knowledge_status"] if r else "not_started",
            })
        return out

    def get_app_profile(self, app_id, with_markdown=False):
        """读取指定应用的基本信息。不存在返回 None。"""
        kn = self._knowledge(app_id)
        if kn is None:
            return None
        prof = {k: v for k, v in kn.items() if k not in ("capabilities", "workflows")}
        entry = self._app_entry(app_id)
        prof["knowledge_status"] = entry["knowledge_status"]
        prof["knowledge_path"] = entry["knowledge_path"]
        prof["files"] = {
            "app_profile": entry["knowledge_path"] + "app_profile.md",
            "capabilities": entry["knowledge_path"] + "capabilities.md",
            "workflows": entry["knowledge_path"] + "workflows.md",
            "limitations": entry["knowledge_path"] + "limitations.md",
            "verification": entry["knowledge_path"] + "verification.json",
        }
        if with_markdown:
            p = os.path.join(self.root, entry["knowledge_path"], "app_profile.md")
            with open(p, encoding="utf-8") as f:
                prof["app_profile_markdown"] = f.read()
        return prof

    def get_capabilities(self, app_id, status=None):
        """获取指定应用的能力及可信度。status 可传单值或列表进行过滤。"""
        kn = self._knowledge(app_id)
        if kn is None:
            return None
        caps = kn.get("capabilities", [])
        if status:
            want = {status} if isinstance(status, str) else set(status)
            caps = [c for c in caps if c["status"] in want]
        return [dict(c, app_id=app_id, package=kn["package"]) for c in caps]

    def get_workflows(self, app_id, status=None):
        """获取指定应用的操作流程（均为待验证，勿直接下发执行）。"""
        kn = self._knowledge(app_id)
        if kn is None:
            return None
        wfs = kn.get("workflows", [])
        if status:
            want = {status} if isinstance(status, str) else set(status)
            wfs = [w for w in wfs if w["status"] in want]
        return [dict(w, app_id=app_id, package=kn["package"]) for w in wfs]

    def get_workflow(self, workflow_id):
        """按 workflow_id 精确取一条流程（跨应用）。"""
        for a in self._registry()["apps"]:
            kn = self._knowledge(a["app_id"])
            for w in kn.get("workflows", []):
                if w["workflow_id"] == workflow_id:
                    return dict(w, app_id=a["app_id"], package=kn["package"])
        return None

    def get_verification(self, app_id):
        """获取知识验证记录。"""
        entry = self._app_entry(app_id)
        if not entry:
            return None
        return self._load(os.path.join(entry["knowledge_path"], "verification.json"))

    def is_installed(self, package):
        """判断某个包是否已安装（供 Agent 回答"手机有没有装 X"）。"""
        for it in self._m0()["apps"]["items"]:
            if it["package"] == package:
                return {
                    "package": package,
                    "installed": True,
                    "display_name": it["name"],
                    "version_name": it["version_name"],
                    "launchable": it["launchable"],
                }
        return {"package": package, "installed": False}

    # ------------------------------------------------------------------ 检索层
    def search_capabilities(self, keyword, status=None):
        """按关键词搜索跨应用能力。

        同时匹配 capability_id / capability_name / description / 应用名 / 包名。
        注意：应用显示名可能是中英混排（如 "QQ郵箱"、"AI扫描"），
        因此匹配前统一小写并去首尾空白，但不做分词、不做同义词扩展。
        """
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        hits = []
        for a in self._registry()["apps"]:
            kn = self._knowledge(a["app_id"])
            for c in kn.get("capabilities", []):
                if status and c["status"] != status:
                    continue
                hay = " ".join([
                    c["capability_id"], c["capability_name"], c.get("description", ""),
                    kn["display_name"], kn["package"], a["app_id"],
                ]).lower()
                if kw in hay:
                    hits.append({
                        "app_id": a["app_id"],
                        "app_display_name": kn["display_name"],
                        "package": kn["package"],
                        "capability_id": c["capability_id"],
                        "capability_name": c["capability_name"],
                        "status": c["status"],
                        "evidence_count": len(c["evidence"]),
                        "last_verified_at": c["last_verified_at"],
                    })
        return hits

    def stats(self):
        """知识库整体统计，便于 Agent 判断"我们到底知道多少"。"""
        apps = self._registry()["apps"]
        by_status = {s: 0 for s in STATUSES}
        wf_by_status = {s: 0 for s in STATUSES}
        for a in apps:
            kn = self._knowledge(a["app_id"])
            for c in kn.get("capabilities", []):
                by_status[c["status"]] = by_status.get(c["status"], 0) + 1
            for w in kn.get("workflows", []):
                wf_by_status[w["status"]] = wf_by_status.get(w["status"], 0) + 1
        return {
            "registered_apps": len(apps),
            "installed_packages": len(self._m0()["apps"]["items"]),
            "capabilities_by_status": by_status,
            "workflows_by_status": wf_by_status,
            "verified_capabilities": by_status.get("verified", 0),
            "verified_workflows": wf_by_status.get("verified", 0),
            "device_capabilities_verified": len(self._m0()["capabilities"]["verified"]),
        }


# ---------------------------------------------------------------------- CLI
def _p(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv):
    mw = MobileWorldKnowledge()
    cmd = argv[1] if len(argv) > 1 else "demo"
    arg = argv[2] if len(argv) > 2 else None

    if cmd == "apps":
        _p(mw.list_apps(only_registered=True))
    elif cmd == "all":
        _p(mw.list_apps()[:20])
    elif cmd == "profile":
        _p(mw.get_app_profile(arg))
    elif cmd == "caps":
        _p(mw.get_capabilities(arg))
    elif cmd == "flows":
        _p(mw.get_workflows(arg))
    elif cmd == "verify":
        _p(mw.get_verification(arg))
    elif cmd == "search":
        _p(mw.search_capabilities(arg))
    elif cmd == "device":
        _p(mw.get_device())
    elif cmd == "traps":
        _p(mw.get_known_traps())
    elif cmd == "stats":
        _p(mw.stats())
    elif cmd == "demo":
        print("=" * 74)
        print("演示：任务书里那个例子——「帮我搜机械键盘，然后把链接发给微信联系人」")
        print("=" * 74)
        for pkg, label in [("com.taobao.taobao", "淘宝"), ("com.tencent.mm", "微信")]:
            r = mw.is_installed(pkg)
            print("\n[1] %s 是否安装: %s" % (label, "是" if r["installed"] else "否"),
                  ("版本 " + r["version_name"]) if r["installed"] else "")
        print("\n[2] 淘宝已知能力:")
        for c in mw.get_capabilities("taobao"):
            print("    - %-22s %-12s 证据%d条" % (c["capability_id"], c["status"], len(c["evidence"])))
        print("\n[3] 淘宝搜索流程:")
        w = mw.get_workflow("taobao.search_product")
        print("    workflow_id=%s status=%s steps=%d" % (w["workflow_id"], w["status"], len(w["steps"])))
        print("    成功条件: %s" % w["success_criteria"][0])
        print("\n[4] 微信是否支持联系人搜索 / 发消息:")
        for c in mw.get_capabilities("wechat"):
            if c["capability_id"] in ("search_contact", "send_message"):
                print("    - %-16s %s" % (c["capability_id"], c["status"]))
        print("\n[5] 哪些经过真机验证:")
        s = mw.stats()
        print("    应用能力 verified = %d / %d" % (
            s["verified_capabilities"], sum(s["capabilities_by_status"].values())))
        print("    工作流  verified = %d / %d" % (
            s["verified_workflows"], sum(s["workflows_by_status"].values())))
        print("    （设备级能力 verified = %d，属另一层，不可混用）" % s["device_capabilities_verified"])
        print("\n[6] 哪些可能需要用户授权:")
        for c in mw.get_capabilities("taobao", status="discovered"):
            for p in c["preconditions"]:
                if "登录" in p or "授权" in p:
                    print("    - %s.%s ← %s" % ("taobao", c["capability_id"], p))
        print("\n[7] 已知陷阱（工作流必须先读）:")
        for t in mw.get_known_traps():
            print("    - %s %s" % (t["id"], t["title"]))
    else:
        print("用法: python mobile_world_knowledge.py "
              "[demo|apps|all|profile|caps|flows|verify|search|device|traps|stats] [arg]")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv))
