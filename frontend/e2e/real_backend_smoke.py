"""
真实后端联调冒烟脚本（FE-00 ~ FE-02，TASK-11）。

前置条件：
  1. 后端已启动（桌面端 / uvicorn 均可）；
  2. 开发服务器已指向该后端：
       UA_BACKEND=http://127.0.0.1:<port> npx vite --port 5199 --strictPort
  3. Python 环境已安装 playwright（脚本用同步 API 驱动 Chromium）。

运行：
  python frontend/e2e/real_backend_smoke.py

可选环境变量：
  UA_FE_URL      前端地址，默认 http://localhost:5199
  UA_E2E_OUT     截图与报告输出目录，默认 frontend/e2e/out
  UA_CHROME      Chromium 可执行文件路径；不设置时用 playwright 自带浏览器
  UA_E2E_SESSION 指定历史回放用的会话 id；不设置时自动从 /sessions 里挑一个有事件的会话

脚本做的事（只读，不会修改 / 审批 / 取消任何真实任务）：
  - 4 视口（1920×1080 / 1200×820 / 768×1024 / 390×760）× 4 主题（鲸鱼/专业 × 亮/暗）截图；
  - 任务中心：桌面 / 笔记本 / 平板 / 手机 + 鲸鱼皮肤各一张，并采集真实任务卡片文本；
  - 历史会话回放：用真实后端里已有事件的会话打开 ?session=，确认消息与过程折叠渲染；
  - 关闭角色 + 减少动效组合：?skin=professional&theme=light&avatar=off&motion=off；
  - 设置 › 外观面板（主题皮肤 / 颜色模式 / 角色开关 / 动效开关）。
输出 report.json：每张截图的 DOM 事实（皮肤、主题、角色、检视面板、横向溢出）与 console/page 错误。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("UA_FE_URL", "http://localhost:5199").rstrip("/")
OUT = Path(os.environ.get("UA_E2E_OUT", str(Path(__file__).resolve().parent / "out")))
CHROME = os.environ.get("UA_CHROME") or None
VIEWPORTS = {
    "desktop": (1920, 1080),
    "laptop": (1200, 820),
    "tablet": (768, 1024),
    "phone": (390, 760),
}
THEMES = [
    ("whale", "light"),
    ("whale", "dark"),
    ("professional", "light"),
    ("professional", "dark"),
]


def api_json(path: str):
    with urllib.request.urlopen(BASE + path, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def pick_history_session() -> str | None:
    explicit = os.environ.get("UA_E2E_SESSION")
    if explicit:
        return explicit
    try:
        sessions = api_json("/sessions")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 读取 /sessions 失败：{exc}", file=sys.stderr)
        return None
    for meta in sessions:
        sid = meta.get("session_id")
        if not sid:
            continue
        try:
            detail = api_json(f"/sessions/{sid}")
        except Exception:  # noqa: BLE001
            continue
        if detail.get("events"):
            return sid
    return None


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report: dict = {"base": BASE, "shots": [], "errors": []}

    def record(name: str, page, errs: list[str], extra: dict | None = None):
        meta = page.evaluate(
            """() => ({
              skin: document.documentElement.dataset.skin,
              theme: document.documentElement.dataset.theme,
              motion: document.documentElement.dataset.motion,
              fish: !!document.querySelector('.fish'),
              inspector: !!document.querySelector('.inspector'),
              sidebar: !!document.querySelector('.sidebar'),
              overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
              scrollWidth: document.documentElement.scrollWidth,
              innerWidth: window.innerWidth,
            })"""
        )
        page.screenshot(path=str(OUT / name))
        entry = {"file": name, **(extra or {}), **meta, "errors": list(errs)}
        report["shots"].append(entry)
        if errs:
            report["errors"].append({"file": name, "errors": list(errs)})
        return entry

    def open_page(browser, w: int, h: int):
        ctx = browser.new_context(viewport={"width": w, "height": h})
        page = ctx.new_page()
        errs: list[str] = []
        page.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        page.on(
            "console",
            lambda m: errs.append(f"console.{m.type}: {m.text}") if m.type == "error" else None,
        )
        return ctx, page, errs

    launch_args = {"executable_path": CHROME} if CHROME else {}
    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_args)

        # 1) 4 视口 × 4 主题
        for vp_name, (w, h) in VIEWPORTS.items():
            for skin, theme in THEMES:
                ctx, page, errs = open_page(browser, w, h)
                page.goto(f"{BASE}/?skin={skin}&theme={theme}", wait_until="load")
                page.wait_for_selector(".app", timeout=15000)
                page.wait_for_timeout(1400)
                record(
                    f"{vp_name}-{skin}-{theme}.png",
                    page,
                    errs,
                    {"viewport": [w, h], "skin_arg": skin, "theme_arg": theme},
                )
                ctx.close()

        # 2) 任务中心（走真实后端 /sessions + /sessions/{id} + /status + /approvals）
        for vp_name, skin, theme in [
            ("desktop", "professional", "light"),
            ("laptop", "professional", "light"),
            ("tablet", "professional", "light"),
            ("phone", "professional", "light"),
            ("desktop", "whale", "dark"),
        ]:
            w, h = VIEWPORTS[vp_name]
            ctx, page, errs = open_page(browser, w, h)
            page.goto(f"{BASE}/?view=tasks&skin={skin}&theme={theme}", wait_until="load")
            page.wait_for_selector(".tasks", timeout=15000)
            page.wait_for_timeout(1800)
            info = page.evaluate(
                """() => ({
                  title: document.querySelector('.tasks__title')?.textContent,
                  cards: document.querySelectorAll('.taskcard').length,
                  body: document.querySelector('.tasks__body')?.innerText?.slice(0, 240),
                })"""
            )
            record(
                f"tasks-{vp_name}-{skin}-{theme}.png",
                page,
                errs,
                {"viewport": [w, h], **info},
            )
            ctx.close()

        # 3) 历史会话回放（?session= 打开真实会话）
        session_id = pick_history_session()
        report["history_session"] = session_id
        if session_id:
            for vp_name, skin, theme in [
                ("desktop", "whale", "dark"),
                ("desktop", "professional", "light"),
                ("phone", "whale", "dark"),
            ]:
                w, h = VIEWPORTS[vp_name]
                ctx, page, errs = open_page(browser, w, h)
                page.goto(
                    f"{BASE}/?session={session_id}&skin={skin}&theme={theme}",
                    wait_until="load",
                )
                page.wait_for_selector(".app", timeout=15000)
                page.wait_for_timeout(1600)
                info = page.evaluate(
                    """() => ({
                      users: document.querySelectorAll('.msg--user').length,
                      process: document.querySelectorAll('.process').length,
                      tools: document.querySelectorAll('.tool').length,
                      text: document.querySelector('.chat__inner')?.innerText?.slice(0, 160),
                    })"""
                )
                record(
                    f"history-{vp_name}-{skin}-{theme}.png",
                    page,
                    errs,
                    {"viewport": [w, h], "session": session_id, **info},
                )
                ctx.close()

        # 4) 专业主题 + 关闭角色 + 减少动效
        for vp_name in ("desktop", "phone"):
            w, h = VIEWPORTS[vp_name]
            ctx, page, errs = open_page(browser, w, h)
            page.goto(
                f"{BASE}/?skin=professional&theme=light&avatar=off&motion=off",
                wait_until="load",
            )
            page.wait_for_selector(".app", timeout=15000)
            page.wait_for_timeout(1000)
            record(
                f"noavatar-{vp_name}-professional-light.png",
                page,
                errs,
                {"viewport": [w, h]},
            )
            ctx.close()

        # 5) 设置 › 外观（主题皮肤 / 颜色模式 / 角色 / 动效）
        w, h = VIEWPORTS["desktop"]
        ctx, page, errs = open_page(browser, w, h)
        page.goto(f"{BASE}/?skin=whale&theme=dark", wait_until="load")
        page.wait_for_selector(".app", timeout=15000)
        page.wait_for_timeout(800)
        page.click('button[aria-label="设置"]')
        page.wait_for_selector('[role="dialog"][aria-label="设置"]', timeout=8000)
        page.click('[role="tab"]:has-text("外观")')
        page.wait_for_timeout(500)
        info = page.evaluate(
            """() => ({
              skins: Array.from(document.querySelectorAll('[aria-label="主题皮肤"] [role="radio"]')).length,
              modes: Array.from(document.querySelectorAll('[aria-label="颜色模式"] [role="radio"]')).length,
              switches: document.querySelectorAll('.switchrow').length,
            })"""
        )
        record(
            "settings-look-desktop-whale-dark.png",
            page,
            errs,
            {"viewport": [w, h], **info},
        )
        ctx.close()

        browser.close()

    (OUT / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "shots": len(report["shots"]),
                "errors": len(report["errors"]),
                "overflow": [
                    shot["file"] for shot in report["shots"] if shot.get("overflowX")
                ],
                "history_session": report.get("history_session"),
                "out": str(OUT),
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0 if not report["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
