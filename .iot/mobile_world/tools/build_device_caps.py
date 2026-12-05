# -*- coding: utf-8 -*-
"""由 system_knowledge/device_capabilities.json 渲染 DEVICE_CAPABILITIES.md。

手写源：system_knowledge/device_capabilities.json
派生件：system_knowledge/DEVICE_CAPABILITIES.md（本脚本生成，不要手改）

用法：python tools/build_device_caps.py
"""
import json
import os
from collections import Counter, OrderedDict

MW = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(MW, "system_knowledge", "device_capabilities.json")
OUT = os.path.join(MW, "system_knowledge", "DEVICE_CAPABILITIES.md")

STATUS_ZH = OrderedDict([
    ("verified", "真机已验证"),
    ("discovered", "已发现入口"),
    ("explored", "已探索未复验"),
    ("unknown", "未验证"),
    ("stale", "已过期"),
    ("invalid", "已失效"),
    ("unsupported", "设备不支持"),
    ("failed", "已验证失败"),
])

MARK = {
    "verified": "✅", "discovered": "🔍", "explored": "🔎", "unknown": "❔",
    "stale": "🕓", "invalid": "❌", "unsupported": "🚫", "failed": "⚠️",
}


def esc(s):
    return (s or "").replace("|", "\\|").replace("\n", " ")


def render(doc):
    caps = doc["capabilities"]
    cnt = Counter(c["status"] for c in caps)
    L = []
    A = L.append

    A("# 设备级能力矩阵")
    A("")
    A("> ⚠️ **本文件由 `tools/build_device_caps.py` 从 `system_knowledge/device_capabilities.json` 自动生成，请勿手改。**")
    A("> 手写事实源是 `device_capabilities.json`；修改后重新运行脚本。")
    A("")
    A("| 项 | 值 |")
    A("|---|---|")
    A("| device_id | `%s` |" % doc["device_id"])
    A("| 层级 | `device`（设备级，**不是应用能力**） |")
    A("| 生成时间 | %s |" % doc["generated_at"])
    A("| 能力条数 | %d |" % len(caps))
    A("")
    A("## 为什么必须分开建模")
    A("")
    A("> %s" % doc["execution_path_rule"])
    A("")
    A("设备支持 `input text` ≠ Open-AutoGLM 的 `type_text` 可用。前者是 ADB 直接向 "
      "InputManager 注入按键，后者唯一实现是依赖一个本机不存在的输入法应用的广播。"
      "两者状态**互不继承**。")
    A("")

    A("## 状态汇总")
    A("")
    A("| 状态 | 数量 | 能力 |")
    A("|---|---:|---|")
    for st in STATUS_ZH:
        if cnt.get(st):
            names = [c["capability_id"] for c in caps if c["status"] == st]
            A("| %s %s | %d | %s |" % (MARK.get(st, ""), st, len(names),
                                       ", ".join("`%s`" % n for n in names)))
    A("")

    A("## 按执行路径分组")
    A("")
    A("| capability_id | 执行路径 | 状态 | 最后验证 |")
    A("|---|---|---|---|")
    for c in caps:
        A("| `%s` | %s | %s %s | %s |" % (
            c["capability_id"], esc(c["execution_path"]),
            MARK.get(c["status"], ""), c["status"],
            c["last_verified_at"] or "—"))
    A("")

    A("## 明细")
    A("")
    for c in caps:
        A("### `%s` %s" % (c["capability_id"], MARK.get(c["status"], "")))
        A("")
        A("| 字段 | 值 |")
        A("|---|---|")
        A("| 名称 | %s |" % esc(c["capability_name"]))
        A("| 状态 | `%s`（%s） |" % (c["status"], STATUS_ZH.get(c["status"], "")))
        A("| 执行路径 | %s |" % esc(c["execution_path"]))
        A("| 最后验证 | %s |" % (c["last_verified_at"] or "null（从未验证）"))
        A("")
        A("**说明**：%s" % esc(c["description"]))
        A("")
        if c.get("preconditions"):
            A("**前置条件 / 限制**")
            A("")
            for p in c["preconditions"]:
                A("- %s" % p)
            A("")
        if c.get("evidence"):
            A("**证据**")
            A("")
            A("| 类型 | 内容 | 来源 |")
            A("|---|---|---|")
            for e in c["evidence"]:
                A("| `%s` | %s | `%s` |" % (e["type"], esc(e["value"]), esc(e["source"])))
            A("")
        if c.get("notes"):
            A("**备注**：%s" % esc(c["notes"]))
            A("")
        A("---")
        A("")

    A("## 与应用级能力的分层")
    A("")
    A("| 层级 | 存在位置 | 查询接口 | 能否跨层推断 |")
    A("|---|---|---|---|")
    A("| 设备级 | `system_knowledge/device_capabilities.json` + M0 `device_profile.json` | `get_device_capabilities()` | ❌ |")
    A("| 应用级 | `apps/<app_id>/knowledge.json` | `get_capabilities(app_id)` | ❌ |")
    A("")
    A("两边都是 `verified` 也不代表组合起来能跑通 —— 设备能输入、应用能搜索，"
      "不等于「在应用里搜索成功」，那属于 `workflows` 的范畴。")
    A("")
    return "\n".join(L)


def main():
    with open(SRC, encoding="utf-8") as f:
        doc = json.load(f)
    md = render(doc)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(md)
    print("写出 %s（%d 字节，%d 条能力）"
          % (os.path.relpath(OUT, MW), len(md.encode("utf-8")), len(doc["capabilities"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
