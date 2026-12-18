"""后端能力对齐的真实联调脚本（FE-BACKEND-ALIGNMENT）。

与 `real_backend_smoke.py` 的区别：那个是只读的界面回归；这个**会真实写数据**
（新建会话 / 创建与修改目标与验收条件 / 修改设置里的上下文窗口 / 发送 `/help`
斜杠命令），所以默认打向一个**隔离的**后端实例（独立 workspace + data_dir，
`UA_TASK_DRIVER=0`，LLM 指向不可达地址），不要指向你日常用的后端。

启动隔离后端（任意空目录作为 workspace，里面放 .env）：

    UA_LLM_BASE_URL=http://127.0.0.1:9/v1
    UA_LLM_API_KEY=dummy-test-key
    UA_LLM_MODEL=dummy-model
    UA_LLM_PROVIDER=openai_compat
    UA_TASK_DRIVER=0

    PYTHONPATH=src python -c "... create_app(Settings.load(workspace=ws)) ... uvicorn.run(..., 57801)"
    并令 UA_UI_DIR 指向 frontend/dist（先 npm run build）。

运行：
    python frontend/e2e/alignment_smoke.py

环境变量：
    UA_FE_URL  前端/后端地址，默认 http://127.0.0.1:57801
    UA_E2E_OUT 输出目录，默认 frontend/e2e/out/align
    UA_CHROME  Chromium 可执行文件路径（可选）
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("UA_FE_URL", "http://127.0.0.1:57801").rstrip("/")
OUT = Path(os.environ.get("UA_E2E_OUT", str(Path(__file__).resolve().parent / "out" / "align")))
CHROME = os.environ.get("UA_CHROME") or None

OBJ = "对齐验证：生成 out-alignment.txt 并确认存在"


def api_json(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    checks: list[dict] = []
    console_errors: list[str] = []

    def check(name: str, condition: bool, detail: str = ""):
        entry = {"name": name, "ok": bool(condition), "detail": detail}
        checks.append(entry)
        print(("PASS " if entry["ok"] else "FAIL ") + name + (f" · {detail}" if detail else ""))
        return entry["ok"]

    with sync_playwright() as p:
        launch_args = {"executable_path": CHROME} if CHROME else {}
        browser = p.chromium.launch(**launch_args)
        context = browser.new_context(viewport={"width": 1440, "height": 920})
        page = context.new_page()
        page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
        page.on(
            "console",
            lambda m: (
                console_errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
            ),
        )

        def shot(name: str):
            page.screenshot(path=str(OUT / name))

        page.goto(BASE + "/", wait_until="load")
        page.wait_for_selector(".topbar", timeout=15000)

        # 1) 新建会话 → 空目标条有「设定目标」入口（真实走 POST /sessions）
        page.get_by_role("button", name="新建会话").click()
        page.wait_for_selector(".goal--empty", timeout=10000)
        session_id = page.evaluate(
            "() => new URLSearchParams(window.location.search).get('session')"
        )
        check("新建会话并进入对话（URL 带 session）", bool(session_id), str(session_id))
        check(
            "无目标时显示「设定目标」入口", page.get_by_role("button", name="设定目标").is_visible()
        )
        shot("01-chat-empty-goal.png")

        # 2) 打开目标编辑器 → 校验错误不发请求
        page.get_by_role("button", name="设定目标").click()
        dialog = page.get_by_role("dialog", name="目标设置")
        dialog.wait_for(state="visible")
        dialog.get_by_role("button", name="创建目标").click()
        alert = dialog.get_by_role("alert")
        check("空目标提交给出校验错误", "目标内容不能为空" in alert.inner_text())
        detail = api_json(f"/sessions/{session_id}")
        check("校验失败未写入后端目标", detail.get("goal") in (None, {}), str(detail.get("goal")))

        # 3) 填写目标 + 验收条件 → 真正创建（POST /sessions/{id}/goal）
        dialog.get_by_label("目标内容").fill(OBJ)
        dialog.get_by_label("轮次上限").fill("8")
        dialog.get_by_label("备注").fill("联调创建")
        dialog.get_by_role("button", name="添加验收条件").click()
        dialog.get_by_label("验收条件 1 路径").fill("out-alignment.txt")
        shot("02-goal-editor-create.png")
        dialog.get_by_role("button", name="创建目标").click()
        dialog.wait_for(state="detached", timeout=10000)
        page.wait_for_selector(".goal--active", timeout=10000)

        detail = api_json(f"/sessions/{session_id}")
        goal = detail.get("goal") or {}
        check(
            "后端已落盘目标（id/objective/created_by=user）",
            goal.get("id") == "g1"
            and goal.get("objective") == OBJ
            and goal.get("created_by") == "user",
        )
        acceptance = goal.get("acceptance") or {}
        check(
            "后端已落盘权威验收条件（file_exists/out-alignment.txt，来源 user:api）",
            acceptance.get("source") == "user:api"
            and acceptance.get("conditions")
            == [{"kind": "file_exists", "path": "out-alignment.txt", "value": None}],
            json.dumps(acceptance, ensure_ascii=False),
        )
        bar_text = page.locator(".goal").inner_text()
        check("目标条显示目标与「进行中」相位", OBJ in bar_text and "进行中" in bar_text)
        check("无核验结论时目标条不写「已完成」", "已完成" not in bar_text)
        shot("03-chat-goal-created.png")

        # 4) 展开目标详情：验收条件 / 核验结论 / 创建者
        page.get_by_role("button", name="展开目标详情").click()
        full = page.locator(".goal__full").inner_text()
        check(
            "展开后可见权威验收条件与核验结论",
            "权威验收条件" in full and "out-alignment.txt" in full and "核验结论" in full,
        )
        check("展开后可见创建者 用户", "创建者 用户" in full)
        shot("04-chat-goal-expanded.png")

        # 5) 修改目标：追加 file_contains 条件（CAS revision 1 → 2，验收 version 1 → 2）
        page.get_by_role("button", name="修改").click()
        dialog = page.get_by_role("dialog", name="目标设置")
        dialog.wait_for(state="visible")
        dialog.get_by_role("button", name="添加验收条件").click()
        dialog.get_by_label("验收条件 2 类型").select_option("file_contains")
        dialog.get_by_label("验收条件 2 路径").fill("out-alignment.txt")
        dialog.get_by_label("验收条件 2 期望文本").fill("done")
        dialog.get_by_label("备注").fill("追加条件")
        shot("05-goal-editor-amend.png")
        dialog.get_by_role("button", name="保存修改").click()
        dialog.wait_for(state="detached", timeout=10000)
        page.wait_for_function(
            f"() => document.querySelector('.goal')?.textContent?.includes({json.dumps(OBJ)})",
            timeout=10000,
        )

        detail = api_json(f"/sessions/{session_id}")
        goal = detail.get("goal") or {}
        accepted = (goal.get("acceptance") or {}).get("conditions") or []
        check("修订后目标 revision=2", goal.get("revision") == 2, str(goal.get("revision")))
        check(
            "修订后验收条件为 2 条且 version=2",
            len(accepted) == 2 and (goal.get("acceptance") or {}).get("version") == 2,
            json.dumps(goal.get("acceptance"), ensure_ascii=False),
        )

        # 6) 修订校验：清空目标内容保存 → 拒绝，不发请求
        page.get_by_role("button", name="修改").click()
        dialog = page.get_by_role("dialog", name="目标设置")
        dialog.wait_for(state="visible")
        dialog.get_by_label("目标内容").fill("   ")
        dialog.get_by_role("button", name="保存修改").click()
        check(
            "修订空目标被前端拦住", "目标内容不能为空" in dialog.get_by_role("alert").inner_text()
        )
        dialog.get_by_role("button", name="取消").click()
        check(
            "取消后未改动后端目标",
            (api_json(f"/sessions/{session_id}").get("goal") or {}).get("revision") == 2,
        )

        # 7) 真实发送斜杠命令 `/help`：走 /stream → agent/notice（不调用模型）
        composer = page.get_by_label("输入消息")
        composer.fill("/help")
        page.get_by_role("button", name="发送").click()
        page.wait_for_selector(".note", timeout=15000)
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.note')).some(n => n.textContent && n.textContent.length > 4)",
            timeout=10000,
        )
        notes = page.locator(".note").all_inner_texts()
        check("斜杠命令结果作为注记出现在时间线", len(notes) > 0, " | ".join(notes)[:120])

        # 8) 通知中心：记录流内通知并可回看
        page.locator(".noticecenter__btn").click()
        panel = page.get_by_role("dialog", name="通知中心")
        panel.wait_for(state="visible")
        items = panel.locator(".noticecenter__item")
        check("通知中心记录到通知（命令来源）", items.count() >= 1, f"count={items.count()}")
        if items.count() >= 1:
            check(
                "通知条目带来源标签",
                "命令" in items.first.inner_text() or "通知" in items.first.inner_text(),
            )
        shot("06-notice-center.png")
        page.keyboard.press("Escape")

        # 9) 页面刷新恢复：目标仍从后端恢复
        page.reload(wait_until="load")
        page.wait_for_selector(".goal--active", timeout=15000)
        bar_text = page.locator(".goal").inner_text()
        check("刷新后目标从后端恢复", OBJ in bar_text)
        shot("07-chat-after-reload.png")

        # 10) 设置 › 上下文预算：token_guard 状态展示与真实 PATCH
        page.locator(".topbar").get_by_role("button", name="设置", exact=True).click()
        settings = page.get_by_role("dialog", name="设置")
        settings.wait_for(state="visible")
        guard = page.get_by_label("上下文预算保护")
        guard.wait_for(state="visible", timeout=10000)
        guard_text = guard.inner_text()
        check(
            "设置页展示 token_guard 未启用与原因",
            "未启用" in guard_text and "context window unknown" in guard_text,
            guard_text.replace("\n", " ")[:120],
        )
        page.locator('input[placeholder="例如 128000"]').fill("128000")
        shot("08-settings-token-guard-before.png")
        page.get_by_role("button", name="保存", exact=True).click()
        page.wait_for_function(
            "() => document.querySelector('.tgcard')?.textContent?.includes('已启用')",
            timeout=15000,
        )
        guard_text = guard.inner_text()
        check(
            "保存后 token_guard 已启用且窗口=128000",
            "已启用" in guard_text and "窗口：128000" in guard_text,
            guard_text.replace("\n", " ")[:140],
        )
        server_settings = api_json("/settings")
        tg = server_settings.get("token_guard") or {}
        check(
            "后端 /settings 返回 token_guard.enabled=true, context_window=128000",
            tg.get("enabled") is True and tg.get("context_window") == 128000,
            json.dumps(tg, ensure_ascii=False),
        )
        detail = api_json(f"/sessions/{session_id}")
        check(
            "模型/预算切换后目标仍连续（仍为 revision 2）",
            (detail.get("goal") or {}).get("revision") == 2,
        )
        shot("09-settings-token-guard-after.png")

        # 10b) 高级 › 技能清单：真实读取 /skills 与 /skills/errors
        page.get_by_role("tab", name="高级").click()
        page.get_by_text("技能清单", exact=True).click()
        page.wait_for_selector(".card--warn", timeout=10000)
        adv_text = settings.inner_text()
        check("技能清单显示已加载技能", "demo-report" in adv_text or "周报" in adv_text)
        check(
            "技能清单显示加载失败的技能与原因",
            "技能加载失败" in adv_text and "frontmatter" in adv_text,
            adv_text.replace("\n", " ")[-160:],
        )
        shot("09b-settings-skill-errors.png")
        settings.get_by_label("关闭设置").click()
        settings.wait_for(state="detached", timeout=5000)

        # 11) 检视面板 › 运行信息：预算与扩展指标
        if page.locator(".inspector").count() == 0:
            page.get_by_role("button", name="展开检视面板").click()
        inspector = page.locator(".inspector")
        inspector.wait_for(state="visible")
        page.get_by_role("tab", name="运行信息").click()
        runtime = inspector.locator(".runtime")
        runtime.wait_for(state="visible")
        runtime_text = runtime.inner_text()
        check(
            "运行信息展示上下文预算（已启用/窗口）",
            "上下文预算" in runtime_text and "128000" in runtime_text,
            runtime_text.replace("\n", " ")[:160],
        )
        check(
            "运行信息包含缓存写 / 重试等指标",
            "缓存写" in runtime_text and "模型重试" in runtime_text,
        )
        shot("10-inspector-runtime.png")

        # 12) 任务中心：目标与验收条件来自后端投影
        page.get_by_role("button", name="任务", exact=True).click()
        page.wait_for_selector(".tasks", timeout=10000)
        page.wait_for_function(
            f"() => document.querySelector('.tasks')?.textContent?.includes({json.dumps(OBJ)})",
            timeout=10000,
        )
        tasks_text = page.locator(".tasks").inner_text()
        check("任务中心列出刚创建的目标", OBJ in tasks_text)
        page.locator(".taskcard", has_text=OBJ).first.click()
        detail_pane = page.locator(".taskdetail")
        detail_pane.wait_for(state="visible")
        detail_text = detail_pane.inner_text()
        check(
            "任务详情展示权威验收条件",
            "权威验收条件" in detail_text
            and "file_exists" in detail_text
            and "file_contains" in detail_text,
        )
        check(
            "任务详情区分核验结论（尚无核验结论）",
            "核验结论" in detail_text and "尚无核验结论" in detail_text,
        )
        shot("11-task-center.png")
        page.get_by_role("button", name="打开会话").click()
        page.wait_for_selector(".goal", timeout=10000)

        # 13) 旧功能回归：鲸鱼娘存在、主题切换、文件抽屉入口
        check("案头鲸角色仍在页面中", page.locator(".fish").count() > 0)
        theme_btn = page.locator(".topbar__theme")
        check("主题切换按钮仍可用", theme_btn.is_visible())
        theme_btn.click()
        check(
            "点击后 data-theme 切换",
            page.evaluate("() => document.documentElement.dataset.theme") in ("light", "dark"),
        )
        theme_btn.click()

        check(
            "全程无 console/page 错误", len(console_errors) == 0, " | ".join(console_errors)[:200]
        )
        context.close()
        browser.close()

    report = {
        "base": BASE,
        "session_id": session_id if "session_id" in locals() else None,
        "checks": checks,
        "console_errors": console_errors,
        "ok": all(item["ok"] for item in checks),
    }
    (OUT / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    failed = [item["name"] for item in checks if not item["ok"]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED: " + " ; ".join(failed), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
