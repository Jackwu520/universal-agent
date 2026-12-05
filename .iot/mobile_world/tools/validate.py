# -*- coding: utf-8 -*-
"""Mobile World 数据校验：JSON Schema 子集校验 + 跨文件语义一致性检查。

本机没有 jsonschema 库，这里实现一个只覆盖本工程所用关键字的校验器
（type / required / properties / additionalProperties / enum / items /
 minItems / maxItems / pattern / minimum / maximum / minLength / uniqueItems），
不做 $ref 与组合关键字解析 —— 够用且行为可审计。

退出码：0 全通过；1 存在失败项。
"""
import json
import os
import re
import sys

MW = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(MW)                 # .iot/
PROJECT = os.path.dirname(ROOT)            # 工程根 E:\industry-agent
DP = os.path.join(ROOT, "device_profile")
APP_IDS = ["taobao", "wechat", "browser"]

FAILS = []
CHECKS = []


def ok(name, detail=""):
    CHECKS.append((True, name, detail))


def bad(name, detail):
    CHECKS.append((False, name, detail))
    FAILS.append((name, detail))


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------ schema validator
TYPES = {
    "object": dict, "array": list, "string": str, "integer": int,
    "number": (int, float), "boolean": bool, "null": type(None),
}


def type_ok(val, t):
    if t == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if t == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if t == "boolean":
        return isinstance(val, bool)
    return isinstance(val, TYPES[t])


def validate(val, sch, path, errs):
    if not isinstance(sch, dict):
        return
    if "type" in sch:
        ts = sch["type"] if isinstance(sch["type"], list) else [sch["type"]]
        if not any(type_ok(val, t) for t in ts):
            errs.append("%s: 类型应为 %s，实际 %s" % (path, ts, type(val).__name__))
            return
    if "enum" in sch and val not in sch["enum"]:
        errs.append("%s: 值 %r 不在枚举 %s 内" % (path, val, sch["enum"]))
    if isinstance(val, str):
        if "pattern" in sch and not re.search(sch["pattern"], val):
            errs.append("%s: %r 不匹配 %s" % (path, val, sch["pattern"]))
        if "minLength" in sch and len(val) < sch["minLength"]:
            errs.append("%s: 长度 < %d" % (path, sch["minLength"]))
        if "maxLength" in sch and len(val) > sch["maxLength"]:
            errs.append("%s: 长度 > %d" % (path, sch["maxLength"]))
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if "minimum" in sch and val < sch["minimum"]:
            errs.append("%s: %r < minimum %r" % (path, val, sch["minimum"]))
        if "maximum" in sch and val > sch["maximum"]:
            errs.append("%s: %r > maximum %r" % (path, val, sch["maximum"]))
    if isinstance(val, dict):
        for r in sch.get("required", []):
            if r not in val:
                errs.append("%s: 缺少必填字段 %r" % (path, r))
        props = sch.get("properties", {})
        add = sch.get("additionalProperties", True)
        for k, v in val.items():
            if k in props:
                validate(v, props[k], "%s.%s" % (path, k), errs)
            elif add is False:
                errs.append("%s: 不允许的额外字段 %r" % (path, k))
            elif isinstance(add, dict):
                validate(v, add, "%s.%s" % (path, k), errs)
    if isinstance(val, list):
        if "minItems" in sch and len(val) < sch["minItems"]:
            errs.append("%s: 元素数 %d < minItems %d" % (path, len(val), sch["minItems"]))
        if "maxItems" in sch and len(val) > sch["maxItems"]:
            errs.append("%s: 元素数 %d > maxItems %d" % (path, len(val), sch["maxItems"]))
        if sch.get("uniqueItems"):
            seen, dup = set(), set()
            for x in val:
                k = json.dumps(x, sort_keys=True, ensure_ascii=False)
                if k in seen:
                    dup.add(k[:40])
                seen.add(k)
            if dup:
                errs.append("%s: 存在重复元素 %s" % (path, list(dup)[:3]))
        if "items" in sch:
            for i, x in enumerate(val):
                validate(x, sch["items"], "%s[%d]" % (path, i), errs)


def run_schema(file_path, schema_path, label):
    try:
        data = load(file_path)
    except Exception as e:
        bad("schema:%s" % label, "读取失败 %s: %s" % (file_path, e))
        return None
    sch = load(schema_path)
    errs = []
    validate(data, sch, "$", errs)
    if errs:
        bad("schema:%s" % label, "; ".join(errs[:5]) + (" …共%d条" % len(errs) if len(errs) > 5 else ""))
    else:
        ok("schema:%s" % label, os.path.relpath(file_path, MW))
    return data


# ------------------------------------------------------------------ cross checks
def norm_component(pkg, comp):
    left, _, right = comp.partition("/")
    if not right.startswith("."):
        return "%s/%s" % (left, right)
    return "%s/%s" % (left, left + right)


def main():
    prof = load(os.path.join(DP, "device_profile.json"))
    inv = {i["package"]: i for i in prof["apps"]["items"]}

    # 1) schema 校验
    apps = run_schema(os.path.join(MW, "app_registry", "apps.json"),
                      os.path.join(MW, "app_registry", "schema.json"), "app_registry/apps.json")
    devs = run_schema(os.path.join(MW, "device_registry", "devices.json"),
                      os.path.join(MW, "schemas", "app_profile.schema.json"),
                      "device_registry/devices.json") if False else None
    cap_sch = os.path.join(MW, "schemas", "capability.schema.json")
    pro_sch = os.path.join(MW, "schemas", "app_profile.schema.json")
    ver_sch = os.path.join(MW, "schemas", "verification.schema.json")
    wf_sch = os.path.join(MW, "schemas", "workflow.schema.json")

    # devices.json 没有专用 schema，做结构断言即可
    dev = load(os.path.join(MW, "device_registry", "devices.json"))
    d0 = dev["devices"][0]
    if d0["device_id"] != prof["device_id"]:
        bad("devices.device_id", "与 M0 不一致: %s vs %s" % (d0["device_id"], prof["device_id"]))
    else:
        ok("devices.device_id 与 M0 一致", d0["device_id"])
    m0cs = "%dx%d" % tuple(prof["display"]["current_size_px"])
    if d0["display"]["coordinate_space"] != m0cs:
        bad("devices.coordinate_space", "应为 %s，实际 %s" % (m0cs, d0["display"]["coordinate_space"]))
    else:
        ok("devices.coordinate_space 取自 M0 当前尺寸", m0cs)

    for app_id in APP_IDS:
        base = os.path.join(MW, "apps", app_id)

        # 2) 文件齐备
        need = ["knowledge.json", "static_manifest.json", "app_profile.md",
                "capabilities.md", "workflows.md", "limitations.md", "verification.json"]
        miss = [n for n in need if not os.path.exists(os.path.join(base, n))]
        if miss:
            bad("files:%s" % app_id, "缺少 %s" % miss)
        else:
            ok("files:%s 五个知识文件 + 2 个支撑文件齐备" % app_id, "%d 个" % len(need))

        kn = load(os.path.join(base, "knowledge.json"))

        # 3) profile 投影校验
        proj = {k: v for k, v in kn.items() if k not in ("capabilities", "workflows")}
        errs = []
        validate(proj, load(pro_sch), "$", errs)
        if errs:
            bad("schema:profile:%s" % app_id, "; ".join(errs[:4]))
        else:
            ok("schema:profile:%s" % app_id, "")

        # 4) 每个 capability / workflow 逐条校验
        errs = []
        for i, c in enumerate(kn.get("capabilities", [])):
            validate(c, load(cap_sch), "capabilities[%d]" % i, errs)
        if errs:
            bad("schema:capabilities:%s" % app_id, "; ".join(errs[:4]))
        else:
            ok("schema:capabilities:%s（%d 条）" % (app_id, len(kn.get("capabilities", []))), "")

        errs = []
        for i, w in enumerate(kn.get("workflows", [])):
            validate(w, load(wf_sch), "workflows[%d]" % i, errs)
        if errs:
            bad("schema:workflows:%s" % app_id, "; ".join(errs[:4]))
        else:
            ok("schema:workflows:%s（%d 条）" % (app_id, len(kn.get("workflows", []))), "")

        # 5) verification.json
        run_schema(os.path.join(base, "verification.json"), ver_sch, "verification:%s" % app_id)

        # 6) 与 M0 的一致性（M1-02）
        it = inv.get(kn["package"])
        if not it:
            bad("m0:%s" % app_id, "包 %s 不在 M0 清单中" % kn["package"])
        else:
            for f in ("name", "version_name", "version_code", "launchable"):
                m0k = {"name": "display_name"}.get(f, f)
                if it[f] != kn[m0k]:
                    bad("m0:%s.%s" % (app_id, f), "M0=%r 知识库=%r" % (it[f], kn[m0k]))
            if it["name"] == kn["display_name"]:
                ok("m0.name:%s 与 M0 逐字一致" % app_id, it["name"])

            # 7) launch_activity 必须能在 M0 launcher.txt 中找到（统一展开成完整类名后比对）
            pairs = set()
            with open(os.path.join(DP, "raw", "launcher.txt"), encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    m = re.match(r"^([A-Za-z][\w.]*)/([\w.$]+)$", s)
                    if not m:
                        continue
                    pkg, act = m.group(1), m.group(2)
                    full = (pkg + act) if act.startswith(".") else act
                    pairs.add((pkg, full))
            if (kn["package"], kn["launch_activity"]) in pairs:
                ok("launch_activity:%s 可在 M0 raw/launcher.txt 命中" % app_id, kn["launch_activity"])
            else:
                bad("launch_activity:%s" % app_id,
                    "M0 证据中未找到 %s/%s" % (kn["package"], kn["launch_activity"]))

        # 8) 可信度纪律（M1-04）
        bad_status = [c["capability_id"] for c in kn.get("capabilities", [])
                      if c["status"] == "verified"]
        bad_wf = [w["workflow_id"] for w in kn.get("workflows", []) if w["status"] == "verified"]
        if bad_status or bad_wf:
            bad("m1-04:%s" % app_id, "本轮不允许 verified，却发现 %s %s" % (bad_status, bad_wf))
        else:
            ok("m1-04:%s 无任何 verified 能力/流程" % app_id,
               "%d caps / %d workflows" % (len(kn.get("capabilities", [])), len(kn.get("workflows", []))))

        # 9) verified_at 必须与 status 自洽
        errs = []
        for c in kn.get("capabilities", []):
            if c["status"] != "verified" and c["last_verified_at"] is not None:
                errs.append("%s status=%s 但 last_verified_at 非空" % (c["capability_id"], c["status"]))
        for w in kn.get("workflows", []):
            if w["status"] != "verified" and w["verified_at"] is not None:
                errs.append("%s status=%s 但 verified_at 非空" % (w["workflow_id"], w["status"]))
        if errs:
            bad("time-consistency:%s" % app_id, "; ".join(errs[:3]))
        else:
            ok("time-consistency:%s 未验证项的时间戳均为 null" % app_id, "")

        # 10) capability_id 唯一
        ids = [c["capability_id"] for c in kn.get("capabilities", [])]
        if len(ids) != len(set(ids)):
            bad("unique:%s" % app_id, "capability_id 重复")
        else:
            ok("unique:%s capability_id 无重复" % app_id, "%d 个" % len(ids))

        # 11) verification.json 与 knowledge.json 对齐
        ver = load(os.path.join(base, "verification.json"))
        vids = [r["capability_id"] for r in ver["verification_records"]]
        if vids != ids:
            bad("align:%s" % app_id, "verification 记录与 capabilities 不一致")
        else:
            ok("align:%s verification 与 capabilities 一一对应" % app_id, "")

        # 12) 证据可追溯：source 若是文件路径必须存在
        errs = []
        for c in kn.get("capabilities", []):
            for e in c["evidence"]:
                s = e["source"]
                if s.startswith("apps/") or s.startswith(".iot/"):
                    p = os.path.join(MW, s) if s.startswith("apps/") else os.path.join(ROOT, s)
                    if not os.path.exists(p):
                        errs.append("%s 引用的证据文件不存在: %s" % (c["capability_id"], s))
        if errs:
            bad("evidence-traceable:%s" % app_id, "; ".join(errs[:3]))
        else:
            ok("evidence-traceable:%s 全部证据 source 可解析" % app_id, "")

    # 13) registry 汇总与知识目录一致
    if apps:
        for a in apps["apps"]:
            base = os.path.join(MW, "apps", a["app_id"])
            kn = load(os.path.join(base, "knowledge.json"))
            if a["capability_summary"]["total"] != len(kn["capabilities"]):
                bad("registry-count:%s" % a["app_id"], "registry=%d 实际=%d"
                    % (a["capability_summary"]["total"], len(kn["capabilities"])))
            if a["knowledge_status"] != "static_only":
                bad("registry-status:%s" % a["app_id"], "本轮应为 static_only，实际 %s" % a["knowledge_status"])
        ok("registry 汇总与知识目录一致", "%d 个应用" % len(apps["apps"]))
        if apps["scope"]["full_inventory_count"] != len(prof["apps"]["items"]):
            bad("registry.scope.full_inventory_count", "与 M0 应用总数不一致")
        else:
            ok("registry.scope 指向 M0 全量清单且数量一致", str(apps["scope"]["full_inventory_count"]))

    # 14) M0 未被改动（文件数量与时间戳只做存在性检查）
    m0_need = ["device_profile.json", "DEVICE_INIT_REPORT.md", "raw/packages_vc.txt",
               "raw2/packages_vc.txt", "caps.json", "facts.json"]
    miss = [n for n in m0_need if not os.path.exists(os.path.join(DP, n))]
    if miss:
        bad("m1-01:M0 完整性", "缺失 %s" % miss)
    else:
        ok("m1-01:M0 关键文件全部在位", "%d 个" % len(m0_need))

    # 15) 设备级能力（M1.5 新增）：schema + 八态词表 + 路径隔离 + 时间自洽 + 证据可追溯
    dc_path = os.path.join(MW, "system_knowledge", "device_capabilities.json")
    dc_sch = os.path.join(MW, "schemas", "device_capability.schema.json")
    dc_item_sch = load(dc_sch)
    try:
        dc = load(dc_path)
    except Exception as e:
        dc = None
        bad("schema:device_capabilities", "读取失败 %s" % e)
    if dc:
        # 容器结构（手写源是 {..., capabilities:[...]}，逐项用 item schema 校验）
        cerr = []
        for r in ("schema_version", "device_id", "layer", "capabilities"):
            if r not in dc:
                cerr.append("缺少 %s" % r)
        if dc.get("layer") != "device":
            cerr.append("layer 必须为 device")
        if not isinstance(dc.get("capabilities"), list) or not dc.get("capabilities"):
            cerr.append("capabilities 必须是非空数组")
        if cerr:
            bad("schema:device_capabilities(容器)", "; ".join(cerr[:4]))
        else:
            ok("schema:device_capabilities(容器)", "%d 条" % len(dc["capabilities"]))
        errs = []
        for i, c in enumerate(dc.get("capabilities", [])):
            validate(c, dc_item_sch, "capabilities[%d]" % i, errs)
        if errs:
            bad("schema:device_capability(逐项)", "; ".join(errs[:5])
                + (" …共%d条" % len(errs) if len(errs) > 5 else ""))
        else:
            ok("schema:device_capability(逐项) 全部通过", "%d 条" % len(dc["capabilities"]))

    if dc:
        caps = dc["capabilities"]
        ids = [c["capability_id"] for c in caps]

        if len(ids) != len(set(ids)):
            bad("device-caps:unique", "capability_id 重复")
        else:
            ok("device-caps:unique capability_id 无重复", "%d 个" % len(ids))

        if dc.get("device_id") != prof["device_id"]:
            bad("device-caps:device_id", "与 M0 不一致: %s" % dc.get("device_id"))
        else:
            ok("device-caps:device_id 与 M0 一致", dc["device_id"])

        # 15-a 路径隔离：不同 execution_path 不得共用 capability_id（结构性检查）
        paths = {c["capability_id"]: c["execution_path"] for c in caps}
        separated = ("adb_input_text_english" in paths
                     and "open_auto_glm_type_text" in paths
                     and "ADB_INPUT_B64" in paths["open_auto_glm_type_text"]
                     and "ADB_INPUT_B64" not in paths["adb_input_text_english"])
        if separated:
            ok("device-caps:路径隔离 adb 原生输入与 Open-AutoGLM type_text 分开建模", "")
        else:
            bad("device-caps:路径隔离", "adb_input_text_* 与 open_auto_glm_type_text 未正确分离")

        # 15-b Open-AutoGLM 输入能力绝不可为 verified
        oag = [c for c in caps if c["capability_id"] == "open_auto_glm_type_text"]
        if oag and oag[0]["status"] == "verified":
            bad("device-caps:oag-not-verified", "open_auto_glm_type_text 不得为 verified")
        else:
            ok("device-caps:oag-not-verified open_auto_glm_type_text 未被标为 verified",
               oag[0]["status"] if oag else "缺失")

        # 15-c 空格能力必须显式声明 %s 前置条件
        sp = [c for c in caps if c["capability_id"] == "adb_input_text_space"]
        if not sp:
            bad("device-caps:space-pct-s", "缺少 adb_input_text_space")
        else:
            blob = " ".join(sp[0]["preconditions"]) + " " + sp[0].get("description", "")
            if "%s" in blob:
                ok("device-caps:space-pct-s 空格能力已声明 %s 转义前置条件", "")
            else:
                bad("device-caps:space-pct-s", "空格能力未声明 %s 转义前置条件")

        # 15-d 时间自洽：非 verified 的 last_verified_at 必须为 null
        errs = [c["capability_id"] for c in caps
                if c["status"] != "verified" and c["last_verified_at"] is not None]
        if errs:
            bad("device-caps:time", "非 verified 却有验证时间: %s" % errs[:3])
        else:
            ok("device-caps:time 非 verified 项时间戳均为 null", "")
        errs = [c["capability_id"] for c in caps
                if c["status"] == "verified" and not c["last_verified_at"]]
        if errs:
            bad("device-caps:time2", "verified 却无验证时间: %s" % errs[:3])
        else:
            ok("device-caps:time2 verified 项均有验证时间", "")

        # 15-e verified 必须有证据
        errs = [c["capability_id"] for c in caps
                if c["status"] == "verified" and not c.get("evidence")]
        if errs:
            bad("device-caps:evidence", "verified 却无证据: %s" % errs[:3])
        else:
            ok("device-caps:evidence verified 项均有证据", "")

        # 15-f 证据 source 可解析（相对 MW 解析）
        errs = []
        for c in caps:
            for e in c["evidence"]:
                s = e["source"]
                if s.startswith(("m15_evidence/", "system_knowledge/", "apps/", "schemas/",
                                 "tools/", "M15_", "M1_")):
                    if not os.path.exists(os.path.join(MW, s)):
                        errs.append("%s → %s" % (c["capability_id"], s))
                elif s.startswith("tests/"):
                    if not os.path.exists(os.path.join(PROJECT, s)):
                        errs.append("%s → %s" % (c["capability_id"], s))
                elif s.startswith(".ua/"):
                    if not os.path.exists(os.path.join(PROJECT, s)):
                        errs.append("%s → %s" % (c["capability_id"], s))
        if errs:
            bad("device-caps:evidence-path", "; ".join(errs[:3]))
        else:
            ok("device-caps:evidence-path 全部证据 source 可解析", "")

        # 15-g 派生件存在且不比源文件旧
        md_p = os.path.join(MW, "system_knowledge", "DEVICE_CAPABILITIES.md")
        if not os.path.exists(md_p):
            bad("device-caps:derived", "DEVICE_CAPABILITIES.md 未生成")
        elif os.path.getmtime(md_p) < os.path.getmtime(dc_path):
            bad("device-caps:derived", "派生 md 早于手写源，需重新运行 build_device_caps.py")
        else:
            ok("device-caps:derived 派生 md 已生成且不旧于手写源", "")

        # 15-h 限制文档存在
        if os.path.exists(os.path.join(MW, "system_knowledge", "limitations.md")):
            ok("device-caps:limitations system_knowledge/limitations.md 在位", "")
        else:
            bad("device-caps:limitations", "缺少 system_knowledge/limitations.md")

    # 16) 应用级仍不得出现 verified（M1.5 只验证设备级输入，应用级未动）
    #     —— 已在第 8 项逐应用检查，此处仅确保没有被本次更新带偏
    touched = []
    for app_id in APP_IDS:
        kn = load(os.path.join(MW, "apps", app_id, "knowledge.json"))
        touched += [c["capability_id"] for c in kn.get("capabilities", [])
                    if c["status"] == "verified"]
    if touched:
        bad("m15:app-level-untouched", "应用级出现 verified: %s" % touched[:3])
    else:
        ok("m15:app-level-untouched 应用级 verified 仍为 0", "")

    # 输出
    print("=" * 78)
    for good, name, detail in CHECKS:
        print("%s %-52s %s" % ("PASS" if good else "FAIL", name, detail))
    print("=" * 78)
    print("检查项 %d，通过 %d，失败 %d" % (len(CHECKS), len(CHECKS) - len(FAILS), len(FAILS)))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
