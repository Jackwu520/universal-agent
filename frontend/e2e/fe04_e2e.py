"""FE-04 产品接口层前后端集成端到端验收（E2E-01 ~ E2E-12）。

运行形态：
  - 真实后端：按场景从 `fe-04/src`（FE-04 产品接口层）或 `E:/industry-agent/src`
    （旧 main 后端，兼容/降级场景）或 `fe-04-ua2/src`（UA-2 隔离集成候选）启动隔离服务；
  - 真实前端：`frontend/dist` 静态产物由后端直接托管，Playwright 驱动系统 Chrome；
  - 模拟模型：`fe04_mock_llm.py` 作为 OpenAI 兼容模型端点，按消息里的
    `[[mock:<name>]]` 标记返回脚本化响应（真实后端 + 模拟模型，不是真实上游模型）。
    另在报告中单列"真实模型端到端"由 FE-03 的 `fe03_e2e.py` 覆盖。

每个场景使用全新隔离工作区（`out/ws/<场景>/ws`）；`out` 必须是未使用过的新目录。
证据：`<out>/report.json`、`<out>/*.png`、`<out>/logs/*.log`、`<out>/mock-llm.jsonl`。

用法：
    python frontend/e2e/fe04_e2e.py --out frontend/e2e/out/fe04-run1 \
        [--only e2e01,e2e02,...]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

FE = Path(__file__).resolve().parents[1]
ROOT = FE.parent
PY = sys.executable
CHROME = os.environ.get("UA_CHROME") or "C:/Program Files/Google/Chrome/Application/chrome.exe"
FE04_SRC = os.environ.get("UA_FE04_SRC") or str(ROOT / "src")
OLD_SRC = os.environ.get("UA_FE04_OLD_SRC") or "E:/industry-agent/src"
UA2_SRC = os.environ.get("UA_FE04_UA2_SRC") or str(ROOT.parent / "fe-04-ua2" / "src")
MOCK_PORT = int(os.environ.get("UA_FE04_MOCK_PORT", "57901"))
PORTS = {
    "e2e01": 57840,
    "e2e02": 57841,
    "e2e03": 57842,
    "e2e04": 57843,
    "e2e05": 57844,
    "e2e05b": 57845,
    "e2e06": 57846,
    "e2e07": 57847,
    "e2e08": 57848,
    "e2e09": 57849,
    "e2e09b": 57850,
    "e2e10": 57851,
    "e2e11": 57852,
    "e2e12": 57853,
}
PRODUCT_EVENT_TYPES = {
    "turn/start",
    "turn/end",
    "step/start",
    "user/message",
    "assistant/message",
    "tool/call",
    "tool/start",
    "tool/result",
    "llm/retry",
    "approval/asked",
    "approval/decided",
    "todo/update",
    "goal/change",
    "compaction",
    "context/trimmed",
    "developer/message",
    "task/lifecycle",
    "task/memory",
    "context/diagnostic",
}


# ——————————————————————————————— HTTP 工具 ———————————————————————————————


def _request(
    url: str,
    method: str = "GET",
    body: Any = None,
    timeout: float = 90.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, raw, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, raw, {k.lower(): v for k, v in exc.headers.items()}


def api(port: int, path: str, method: str = "GET", body: dict | None = None, timeout: float = 90.0):
    status, raw, _ = _request(f"http://127.0.0.1:{port}{path}", method, body, timeout)
    text = raw.decode("utf-8", "replace")
    try:
        parsed: Any = json.loads(text) if text.strip() else None
    except Exception:
        parsed = text
    return status, parsed


def ok(port: int, path: str, method: str = "GET", body: dict | None = None, timeout: float = 90.0):
    status, data = api(port, path, method, body, timeout)
    if not (200 <= status < 300):
        raise RuntimeError(f"{method} {path} -> {status}: {str(data)[:300]}")
    return data


def detail(port: int, sid: str, timeout: float = 30.0) -> dict:
    return ok(port, f"/sessions/{sid}", timeout=timeout)


def create_session(port: int, title: str) -> str:
    return ok(port, "/sessions", "POST", {"title": title})["session_id"]


def create_goal(
    port: int,
    sid: str,
    objective: str,
    conditions: list[dict],
    max_rounds: int = 2,
    note: str = "FE-04 E2E",
) -> dict:
    return ok(
        port,
        f"/sessions/{sid}/goal",
        "POST",
        {
            "objective": objective,
            "max_rounds": max_rounds,
            "conditions": conditions,
            "note": note,
        },
    )


def wait_until(predicate, timeout: float, desc: str, interval: float = 0.4):
    deadline = time.time() + timeout
    last_exc: Exception | None = None
    while time.time() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:
            last_exc = exc
        time.sleep(interval)
    raise RuntimeError(f"timeout waiting for {desc}" + (f" ({last_exc})" if last_exc else ""))


def send_api_async(port: int, sid: str, body: dict, result: dict) -> threading.Thread:
    def run() -> None:
        try:
            result["data"] = ok(port, f"/sessions/{sid}/messages", "POST", body, timeout=120)
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def wait_turn_end(port: int, sid: str, turn: int, timeout: float = 60.0) -> dict:
    page = detail(port, sid)

    def done():
        data = detail(port, sid)
        ended = any(
            e["type"] == "turn/end" and (e.get("data") or {}).get("turn") == turn
            for e in data["events"]
        )
        status = ok(port, f"/sessions/{sid}/status")
        if ended and status.get("status") != "running":
            return data
        return None

    _ = page
    return wait_until(done, timeout, f"turn {turn} end", interval=0.5)


def event_types(events: list[dict]) -> list[str]:
    return [str(e.get("type")) for e in events]


def approvals_of(events: list[dict]) -> dict[str, list[dict]]:
    return {
        "asked": [e.get("data") or {} for e in events if e.get("type") == "approval/asked"],
        "decided": [e.get("data") or {} for e in events if e.get("type") == "approval/decided"],
    }


# ——————————————————————————————— 进程管理 ———————————————————————————————


class Harness:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.logs = out / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.procs: dict[str, subprocess.Popen] = {}
        self.mock_log = out / "mock-llm.jsonl"
        self.report: dict[str, Any] = {
            "out": str(out),
            "checks": [],
            "blocked": [],
            "scenarios": {},
            "shots": [],
            "console_errors": [],
            "mock_log": str(self.mock_log),
        }
        self.failed = 0
        self.user_env = self._read_user_env()

    @staticmethod
    def _read_user_env() -> dict[str, str]:
        path = Path(os.environ.get("LOCALAPPDATA", "")) / "UniversalAgent" / ".env"
        values: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
        return values

    def clean_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("UA_")}
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def check(self, name: str, condition: bool, detail_text: str = "") -> bool:
        entry = {"name": name, "ok": bool(condition), "detail": detail_text}
        self.report["checks"].append(entry)
        if not condition:
            self.failed += 1
        print(
            ("PASS " if entry["ok"] else "FAIL ")
            + name
            + (f" · {detail_text}" if detail_text else ""),
            flush=True,
        )
        return bool(condition)

    def blocked(self, name: str, detail_text: str = "") -> None:
        self.report["blocked"].append({"name": name, "detail": detail_text})
        print("BLOCKED " + name + (f" · {detail_text}" if detail_text else ""), flush=True)

    def make_ws(self, name: str, extra: dict[str, str]) -> Path:
        ws = (self.out / "ws" / name / "ws").resolve()
        if ws.exists() and (ws / ".ua").exists():
            raise RuntimeError(f"workspace {ws} 已被使用过；请换一个新的 --out 目录")
        ws.mkdir(parents=True, exist_ok=True)
        env = {
            "UA_LLM_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}/v1",
            "UA_LLM_API_KEY": "sk-fe04-mock",
            "UA_LLM_MODEL": "mock-chat",
            "UA_LLM_PROVIDER": "openai",
            "UA_LLM_TIMEOUT": "60",
            "UA_LLM_MAX_TOKENS": "2048",
            "UA_LLM_CONTEXT_WINDOW": "64000",
            "UA_WORKSPACES": str(ws),
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "20",
            "UA_MAX_STEPS": "10",
        }
        env.update(extra)
        (ws / ".env").write_text(
            "\n".join(f"{k}={v}" for k, v in env.items()) + "\n", encoding="utf-8"
        )
        return ws

    def start_mock(self) -> None:
        log = open(self.logs / "mock.log", "w", encoding="utf-8")
        proc = subprocess.Popen(
            [
                PY,
                str(FE / "e2e" / "fe04_mock_llm.py"),
                "--port",
                str(MOCK_PORT),
                "--log",
                str(self.mock_log),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            env=self.clean_env(),
        )
        self.procs["mock"] = proc
        wait_until(lambda: self._port_open(MOCK_PORT), 15, "mock llm")

    @staticmethod
    def _port_open(port: int) -> bool:
        import socket

        with socket.socket() as sock:
            sock.settimeout(0.5)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def start_backend(self, name: str, ws: Path, port: int, src: str) -> None:
        log_path = self.logs / f"{name}-backend.log"
        log = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(
            [
                PY,
                str(FE / "e2e" / "fe03_backend_launch.py"),
                "--src",
                src,
                "--ws",
                str(ws),
                "--port",
                str(port),
                "--ui-dir",
                str(FE / "dist"),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            env=self.clean_env(),
        )
        self.procs[name] = proc
        wait_until(lambda: self._health(port), 45, f"backend {name} health")

    @staticmethod
    def _health(port: int) -> bool:
        try:
            status, _ = api(port, "/healthz", timeout=2)
            return status == 200
        except Exception:
            return False

    def stop(self, name: str) -> None:
        proc = self.procs.pop(name, None)
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=12)
            except Exception:
                proc.kill()
        print(f"[stop] {name} exit={proc.poll()}", flush=True)

    def stop_all(self) -> None:
        for name in list(reversed(list(self.procs.keys()))):
            self.stop(name)

    def read_mock(self) -> list[dict]:
        if not self.mock_log.exists():
            return []
        entries = []
        for line in self.mock_log.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except Exception:
                continue
        return entries


# ——————————————————————————————— 浏览器 ———————————————————————————————


class Browser:
    def __init__(self, harness: Harness, playwright) -> None:
        args = {"executable_path": CHROME} if CHROME and Path(CHROME).exists() else {}
        self.browser = playwright.chromium.launch(**args)
        self.harness = harness

    def page(self, width: int = 1440, height: int = 940):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.on(
            "console",
            lambda msg: (
                errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None
            ),
        )
        return context, page, errors

    def shot(self, page, name: str) -> None:
        path = self.harness.out / name
        page.screenshot(path=str(path), full_page=False)
        self.harness.report["shots"].append(name)

    def close(self) -> None:
        self.browser.close()


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def goto_session(page, port: int, sid: str, permission: str | None = None) -> None:
    query = f"/?session={sid}" + (f"&permission={permission}" if permission else "")
    page.goto(base_url(port) + query, wait_until="load")
    page.wait_for_selector(".topbar", timeout=15000)
    page.wait_for_selector(".chat", timeout=15000)
    page.wait_for_timeout(700)


def goto_view(page, port: int, view: str, sid: str | None = None) -> None:
    query = f"/?view={view}" + (f"&session={sid}" if sid else "")
    page.goto(base_url(port) + query, wait_until="load")
    page.wait_for_selector(".topbar", timeout=15000)
    page.wait_for_timeout(700)


def send_message(page, text: str) -> None:
    box = page.get_by_label("输入消息")
    box.wait_for(state="visible", timeout=10000)
    box.fill(text)
    box.press("Enter")


def pick_permission(page, label: str) -> None:
    radio = page.get_by_role("radio", name=label)
    if radio.get_attribute("aria-checked") != "true":
        radio.click()
        page.wait_for_timeout(200)


def wait_dialog_visible(page, timeout: float = 30.0):
    locator = page.locator(".dialog")
    locator.first.wait_for(state="visible", timeout=int(timeout * 1000))
    return locator.first


def dialog_text(page) -> str:
    """当前弹窗文本；没有弹窗时返回空串（用于等待旧审批被新审批/关闭替换）。"""
    locator = page.locator(".dialog")
    if locator.count() == 0:
        return ""
    try:
        return locator.first.inner_text(timeout=1000)
    except Exception:
        return ""


def wait_banner(page, text: str, timeout: float = 20.0) -> None:
    locator = page.locator(".tasks__banner--ok", has_text=text)
    locator.first.wait_for(state="visible", timeout=int(timeout * 1000))


def click_tab(page, label_regex: str) -> None:
    page.get_by_role("tab", name=re.compile(label_regex)).first.click()


# ——————————————————————————————— E2E-01 任务聚合与筛选 ———————————————————————————————


def e2e01(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-01 任务聚合、筛选与详情（真实后端+模拟模型） =====", flush=True)
    port = PORTS["e2e01"]
    ws = h.make_ws("e2e01", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0"})
    h.start_backend("e2e01", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-01", {"category": "真实后端+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid_a = create_session(port, "E2E-01 活跃任务")
        ga = create_goal(
            port,
            sid_a,
            "E2E-01 活跃目标：整理验收报告",
            [{"kind": "file_exists", "path": "out-e2e01.tmp"}],
            max_rounds=3,
        )["goal"]
        sid_b = create_session(port, "E2E-01 暂停任务")
        gb = create_goal(port, sid_b, "E2E-01 暂停目标：等待人工确认", [], max_rounds=2)["goal"]
        ok(
            port,
            f"/sessions/{sid_b}/goal/pause",
            "POST",
            {"goal_id": gb["id"], "revision": gb["revision"], "note": "FE-04 E2E-01"},
        )
        sid_c = create_session(port, "E2E-01 普通会话")
        scenario.update(
            {"sid_a": sid_a, "sid_b": sid_b, "sid_c": sid_c, "goal_a": ga["id"], "goal_b": gb["id"]}
        )

        goto_view(page, port, "tasks", sid_a)
        page.wait_for_selector(".taskcard", timeout=15000)
        cards = page.locator(".taskcard")
        wait_until(lambda: cards.count() == 2, 15, "two task cards")
        body = page.locator("body").inner_text()
        h.check(
            "E2E-01 任务中心从 /tasks 聚合接口加载（显示聚合接口提示）",
            "聚合接口" in body and "已回退为按最近会话" not in body,
            body[:120].replace("\n", " "),
        )
        h.check(
            "E2E-01 聚合列表包含两个目标会话且排除无目标会话",
            "E2E-01 活跃目标" in body
            and "E2E-01 暂停目标" in body
            and sid_c not in page.locator(".tasks__list").inner_text(),
            f"cards={cards.count()}",
        )
        api_tasks = ok(port, "/tasks?limit=50")
        goal_items = [item for item in api_tasks.get("items") or [] if item.get("goal_id")]
        no_goal = ok(port, "/tasks?status=no_goal")
        h.check(
            "E2E-01 GET /tasks 返回聚合分页结构（含无目标会话）",
            api_tasks.get("total") == 3
            and len(goal_items) == 2
            and no_goal.get("total") == 1
            and no_goal["items"][0]["session_id"] == sid_c
            and "next_cursor" in api_tasks,
            json.dumps(
                {
                    "total": api_tasks.get("total"),
                    "goal_items": len(goal_items),
                    "no_goal": no_goal.get("total"),
                },
                ensure_ascii=False,
            ),
        )
        paused_api = ok(port, "/tasks?status=paused")
        h.check(
            "E2E-01 GET /tasks?status=paused 只返回暂停任务",
            paused_api.get("total") == 1 and paused_api["items"][0]["session_id"] == sid_b,
            json.dumps(paused_api.get("items"))[:200],
        )

        click_tab(page, "^已结束")
        page.wait_for_timeout(500)
        h.check(
            "E2E-01 筛选『已结束』时不显示进行中的目标任务",
            cards.count() == 0
            and "这个筛选下没有任务" in page.locator(".tasks__list").inner_text(),
            page.locator(".tasks__list").inner_text()[:120],
        )
        click_tab(page, "^进行中")
        page.wait_for_timeout(500)
        h.check("E2E-01 筛选『进行中』包含活跃与暂停任务", cards.count() == 2, str(cards.count()))
        click_tab(page, "^全部")
        page.wait_for_timeout(500)

        page.locator(".taskcard", has_text="E2E-01 活跃目标").first.click()
        page.wait_for_selector(".taskdetail", timeout=10000)
        wait_until(
            lambda: "file_exists" in page.locator(".taskdetail").inner_text(),
            10,
            "detail acceptance loaded",
        )
        det = page.locator(".taskdetail").inner_text()
        h.check(
            "E2E-01 任务详情读取完整聚合信息（目标/验收条件/控制）",
            "E2E-01 活跃目标：整理验收报告" in det
            and "file_exists" in det
            and "out-e2e01.tmp" in det
            and "任务控制" in det,
            det[:260].replace("\n", " "),
        )
        browser.shot(page, "e2e01-01-task-center-aggregate.png")
        h.check("E2E-01 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-01 任务聚合与筛选流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e01")


# ——————————————————————————————— E2E-02 暂停/恢复/取消/清除 ———————————————————————————————


def e2e02(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-02 任务暂停/恢复/取消轮次/清除（真实后端+模拟模型） =====", flush=True)
    port = PORTS["e2e02"]
    ws = h.make_ws(
        "e2e02", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0", "UA_LLM_MODEL": "mock-chat"}
    )
    h.start_backend("e2e02", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-02", {"category": "真实后端+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-02 任务控制")
        goal = create_goal(port, sid, "E2E-02 控制目标：暂停/恢复/取消/清除", [], max_rounds=5)[
            "goal"
        ]
        scenario.update({"sid": sid, "goal_id": goal["id"]})

        goto_view(page, port, "tasks", sid)
        page.wait_for_selector(".taskcard", timeout=15000)
        page.locator(".taskcard").first.click()
        page.wait_for_selector(".taskdetail", timeout=10000)
        page.get_by_role("button", name="暂停目标", exact=True).wait_for(
            state="visible", timeout=10000
        )
        page.get_by_role("button", name="暂停目标", exact=True).click()
        wait_until(
            lambda: (detail(port, sid).get("goal") or {}).get("phase") == "paused",
            15,
            "goal paused",
        )
        wait_banner(page, "已暂停目标")
        page.wait_for_timeout(500)
        det_paused = page.locator(".taskdetail").inner_text()
        h.check(
            "E2E-02 UI 点击暂停目标：后端相位 paused 且界面显示已暂停/恢复目标",
            "已暂停" in det_paused
            and page.get_by_role("button", name="恢复目标", exact=True).count() == 1,
            det_paused[:160].replace("\n", " "),
        )
        paused_goal = detail(port, sid)["goal"]
        scenario["paused_revision"] = paused_goal["revision"]

        # 刷新页面：状态来自后端，不依赖前端内存
        page.reload(wait_until="load")
        page.wait_for_selector(".taskdetail", timeout=15000)
        page.wait_for_timeout(800)
        h.check(
            "E2E-02 刷新页面后仍显示已暂停（状态来自后端）",
            "已暂停" in page.locator(".taskdetail").inner_text()
            and page.get_by_role("button", name="恢复目标", exact=True).count() == 1,
            page.locator(".taskdetail").inner_text()[:140].replace("\n", " "),
        )

        page.get_by_role("button", name="恢复目标", exact=True).click()
        wait_until(
            lambda: (detail(port, sid).get("goal") or {}).get("phase") == "active",
            15,
            "goal resumed",
        )
        wait_banner(page, "已恢复目标")
        h.check(
            "E2E-02 UI 点击恢复目标：后端相位恢复 active",
            (detail(port, sid).get("goal") or {}).get("phase") == "active",
            str(detail(port, sid).get("goal", {}).get("phase")),
        )

        # 慢速轮次：通过后端消息接口发起，在任务中心点击「停止当前轮次」
        result: dict[str, Any] = {}
        thread = send_api_async(
            port, sid, {"text": "[[mock:slow]] 慢速任务轮次", "permission": "allow"}, result
        )
        wait_until(
            lambda: ok(port, f"/sessions/{sid}/status").get("status") == "running",
            15,
            "turn running",
            interval=0.3,
        )
        page.reload(wait_until="load")
        page.wait_for_selector(".taskdetail", timeout=15000)
        page.get_by_role("button", name="停止当前轮次", exact=True).wait_for(
            state="visible", timeout=15000
        )
        browser.shot(page, "e2e02-01-running-task-cancel.png")
        page.get_by_role("button", name="停止当前轮次", exact=True).click()
        wait_banner(page, "已停止当前前台轮次", timeout=20)
        wait_until(
            lambda: ok(port, f"/sessions/{sid}/status").get("status") != "running",
            20,
            "turn stopped",
        )
        thread.join(timeout=40)
        h.check(
            "E2E-02 停止当前轮次：后端取消在途轮次、前端收到回执",
            "error" not in result,
            json.dumps(result, ensure_ascii=False)[:200],
        )
        d_after = detail(port, sid)
        h.check(
            "E2E-02 取消后会话回到空闲，目标未被误标完成",
            ok(port, f"/sessions/{sid}/status").get("status") != "running"
            and (d_after.get("goal") or {}).get("phase") != "complete",
            f"goal={d_after.get('goal', {}).get('phase')}",
        )

        # 清除目标
        page.wait_for_timeout(500)
        clear_btn = page.get_by_role("button", name="清除目标", exact=True)
        if clear_btn.count() == 0:
            page.reload(wait_until="load")
            page.wait_for_selector(".taskdetail", timeout=15000)
        page.get_by_role("button", name="清除目标", exact=True).click()
        wait_until(lambda: detail(port, sid).get("goal") is None, 15, "goal cleared")
        wait_banner(page, "已清除目标")
        h.check(
            "E2E-02 UI 点击清除目标：后端 goal 为 null",
            detail(port, sid).get("goal") is None,
            str(detail(port, sid).get("goal")),
        )
        browser.shot(page, "e2e02-02-goal-cleared.png")
        h.check("E2E-02 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-02 任务控制流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e02")


# ——————————————————————————————— E2E-03 后台驱动与作业控制 ———————————————————————————————


def e2e03(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-03 后台驱动停止与后台作业终止（真实后端+模拟模型） =====", flush=True)
    port = PORTS["e2e03"]
    ws = h.make_ws(
        "e2e03",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "1",
            "UA_TASK_DRIVER_POLL_S": "0.4",
            "UA_TASK_DRIVER_MAX_CONCURRENT": "1",
            "UA_LLM_MODEL": "slow-driver",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e03", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-03", {"category": "真实后端+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-03 后台驱动")
        goal = create_goal(port, sid, "E2E-03 后台慢任务：等待驱动停止", [], max_rounds=3)["goal"]
        scenario.update({"sid": sid, "goal_id": goal["id"]})
        wait_until(
            lambda: ok(port, f"/sessions/{sid}/status").get("status") == "running",
            20,
            "driver turn running",
            interval=0.4,
        )
        task_now = ok(port, f"/tasks/{sid}")
        h.check(
            "E2E-03 后台驱动器自动推进 active 目标（会话在跑）",
            task_now.get("actions", {}).get("cancel_driver") is True
            or task_now.get("driver_inflight") is True
            or task_now.get("task", {}).get("status") in ("running", "background"),
            json.dumps(task_now, ensure_ascii=False)[:240],
        )

        goto_view(page, port, "tasks", sid)
        page.wait_for_selector(".taskcard", timeout=15000)
        page.locator(".taskcard").first.click()
        page.wait_for_selector(".taskdetail", timeout=10000)
        page.get_by_role("button", name="停止后台驱动", exact=True).wait_for(
            state="visible", timeout=15000
        )
        browser.shot(page, "e2e03-01-driver-running.png")
        page.get_by_role("button", name="停止后台驱动", exact=True).click()
        wait_banner(page, "已停止后台驱动并暂停目标", timeout=25)
        wait_until(
            lambda: (detail(port, sid).get("goal") or {}).get("phase") == "paused",
            20,
            "goal paused after driver stop",
        )
        h.check(
            "E2E-03 停止后台驱动：目标被暂停、后台驱动不再推进",
            (detail(port, sid).get("goal") or {}).get("phase") == "paused",
            str((detail(port, sid).get("goal") or {}).get("phase")),
        )

        # 后台作业：让模拟模型调用 shell(timeout_s=0) 产生真实 ExecRegistry 句柄
        sid_job = create_session(port, "E2E-03 后台作业")
        goto_session(page, port, sid_job, permission="allow")
        pick_permission(page, "全自动")
        send_message(page, "[[mock:shell]] 请在后台启动一个命令并返回。")
        wait_turn_end(port, sid_job, 1, timeout=45)
        jobs = wait_until(
            lambda: (j := ok(port, "/jobs")).get("count", 0) >= 1 and j, 15, "job created"
        )
        job = jobs["items"][0]
        scenario["job_id"] = job["id"]
        h.check(
            "E2E-03 shell 后台执行生成真实作业句柄（/jobs）",
            bool(job.get("id")) and job.get("running") is True,
            json.dumps(job, ensure_ascii=False)[:200],
        )

        goto_view(page, port, "ops", sid_job)
        page.get_by_role("tab", name="后台作业").click()
        page.wait_for_selector(".ops__pane", timeout=10000)
        page.wait_for_selector(f"text={job['id']}", timeout=15000)
        page.get_by_role("button", name="终止", exact=True).first.click()
        wait_banner(page, f"已请求终止作业 {job['id']}", timeout=20)
        wait_until(
            lambda: all(
                item["running"] is False
                for item in ok(port, "/jobs")["items"]
                if item["id"] == job["id"]
            ),
            20,
            "job terminated",
        )
        h.check(
            "E2E-03 操作台后台作业面板可看到并终止真实作业",
            ok(port, "/jobs")["items"][0]["running"] is False,
            json.dumps(ok(port, "/jobs")["items"][0], ensure_ascii=False)[:200],
        )
        browser.shot(page, "e2e03-02-jobs-cancelled.png")
        h.check("E2E-03 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-03 后台任务控制流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e03")


# ——————————————————————————————— E2E-04 审批强制逐次确认 ———————————————————————————————


def e2e04(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-04 审批强制逐次确认（must_confirm 不可自动批准） =====", flush=True)
    port = PORTS["e2e04"]
    ws = h.make_ws(
        "e2e04",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "30",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e04", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-04", {"category": "真实后端+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-04 强制逐次确认")
        scenario["sid"] = sid
        # 前端本地选全自动档位（会随消息请求 permission=allow），后端上限为 ask 时会收窄；
        # 经验确认（always_confirm）仍要求逐次审批——前端不得按“全自动”自动批准 must_confirm。
        goto_session(page, port, sid, permission="allow")
        h.check(
            "E2E-04 页面本地权限为全自动（验证自动批准门控）",
            page.get_by_role("radio", name="全自动").get_attribute("aria-checked") == "true",
            "permission=allow",
        )
        send_message(page, "[[mock:approval]] 请执行两次经验确认操作。")
        dialog = wait_dialog_visible(page, 30)
        page.wait_for_timeout(1200)
        h.check(
            "E2E-04 全自动档位下 must_confirm 审批不会被自动批准（弹窗仍在）",
            dialog.is_visible(),
            "dialog visible",
        )
        h.check(
            "E2E-04 弹窗标注『必须逐次确认』且不渲染『本会话全部允许』按钮",
            "必须逐次确认" in dialog.inner_text()
            and dialog.get_by_role("button", name="本会话全部允许").count() == 0,
            f"remember_btn={dialog.get_by_role('button', name='本会话全部允许').count()} text={dialog.inner_text()[:200].replace(chr(10), ' ')}",
        )
        pending = ok(port, f"/sessions/{sid}/approvals")
        first_id = str(pending[0].get("approval_id") or "") if pending else ""
        second_id = ""
        h.check(
            "E2E-04 后端 /approvals 返回完整元信息（must_confirm=true / rememberable=false）",
            len(pending) == 1
            and bool(first_id)
            and pending[0].get("must_confirm") is True
            and pending[0].get("rememberable") is False,
            json.dumps(pending[0], ensure_ascii=False)[:260],
        )
        browser.shot(page, "e2e04-01-must-confirm-dialog.png")
        dialog.get_by_role("button", name="允许", exact=True).click()
        # 批准后后端立即推进到第二次同名调用：弹窗可能被新审批直接替换而不是先消失。
        wait_until(lambda: first_id not in dialog_text(page), 15, "first approval dialog consumed")

        # 第二次同名工具调用：仍必须重新询问（always_confirm 不复用本会话批准）
        second_id = wait_until(
            lambda: next(
                (
                    item.get("approval_id")
                    for item in ok(port, f"/sessions/{sid}/approvals")
                    if item.get("approval_id") != first_id
                ),
                None,
            ),
            20,
            "second approval pending",
        )
        wait_until(lambda: str(second_id) in dialog_text(page), 20, "second approval dialog")
        dialog2 = wait_dialog_visible(page, 10)
        second_text = dialog2.inner_text()
        h.check(
            "E2E-04 第二次同名 high-risk 调用再次弹出审批（未被会话级授权复用）",
            "必须逐次确认" in second_text
            and dialog2.get_by_role("button", name="本会话全部允许").count() == 0,
            second_text[:200].replace("\n", " "),
        )
        dialog2.get_by_role("button", name="允许", exact=True).click()
        wait_until(
            lambda: (
                str(second_id) not in dialog_text(page)
                and ok(port, f"/sessions/{sid}/approvals") == []
            ),
            15,
            "second approval consumed",
        )
        d = wait_turn_end(port, sid, 1, timeout=45)
        ap = approvals_of(d["events"])
        h.check(
            "E2E-04 审批事件两次均为 asked+decided(approved) 且 must_confirm=true",
            len(ap["asked"]) == 2
            and len(ap["decided"]) == 2
            and all(a.get("must_confirm") is True for a in ap["asked"])
            and all(x.get("approved") is True for x in ap["decided"]),
            json.dumps(ap, ensure_ascii=False)[:320],
        )
        h.check(
            "E2E-04 轮次结束后无遗留待审批",
            ok(port, f"/sessions/{sid}/approvals") == []
            and (detail(port, sid).get("pending_approvals") or 0) == 0,
            "pending cleared",
        )

        # 通知中心：后端通知历史记录审批请求与决定
        notice_btn = page.locator(".noticecenter__btn, button[aria-label^='通知中心']").first
        notice_btn.wait_for(state="visible", timeout=10000)
        notice_btn.click()
        panel = page.get_by_role("dialog", name="通知中心")
        panel.wait_for(state="visible", timeout=8000)
        panel_text = panel.inner_text()
        h.check(
            "E2E-04 通知中心展示后端历史的审批通知",
            "后端历史" in panel_text
            and "experience_confirm" in panel_text
            and "请求授权" in panel_text,
            panel_text[:240].replace("\n", " "),
        )
        browser.shot(page, "e2e04-02-notice-history.png")
        h.check("E2E-04 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-04 审批强制逐次确认流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e04")


# ——————————————————————————————— E2E-05 审批刷新/多页面/超时 ———————————————————————————————


def e2e05(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-05 审批刷新恢复、多页面同步与超时（真实后端+模拟模型） =====", flush=True)
    port = PORTS["e2e05"]
    ws = h.make_ws(
        "e2e05",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "30",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e05", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-05", {"category": "真实后端+模拟模型+真实前端"}
    )
    ctx1, page1, errors1 = browser.page()
    ctx2, page2, errors2 = browser.page()
    try:
        sid = create_session(port, "E2E-05 审批恢复")
        scenario["sid"] = sid
        # 当前 Agent 生命周期语义：`/stream` 在客户端断线时取消在途轮次（Agent B 语义，FE-04 不改）。
        # 为验证前端"刷新 / 新页面 / 多页面从后端恢复待审批"，用带外 `/messages` 发起轮次，
        # 使后端保持等待审批的状态；页面只作为观察者/审批者，刷新不会打断后端轮次。
        result: dict = {}
        thread = send_api_async(
            port,
            sid,
            {
                "text": "[[mock:approval]] 请执行两次经验确认操作。",
                "permission": "ask",
                "max_steps": 8,
            },
            result,
        )
        wait_until(
            lambda: len(ok(port, f"/sessions/{sid}/approvals")) == 1,
            20,
            "pending approval registered",
        )
        goto_session(page1, port, sid)
        dlg = wait_dialog_visible(page1, 20)
        h.check(
            "E2E-05 审批弹窗展示完整元信息（审批 ID/发起/超时）",
            "审批 ID" in dlg.inner_text()
            and "发起" in dlg.inner_text()
            and "超时" in dlg.inner_text(),
            dlg.inner_text()[:240].replace("\n", " "),
        )

        # 刷新页面：从后端 pending_approvals 恢复弹窗
        page1.reload(wait_until="load")
        page1.wait_for_selector(".chat", timeout=15000)
        dlg_re = wait_dialog_visible(page1, 15)
        h.check(
            "E2E-05 刷新页面后从后端待审批列表恢复弹窗",
            "必须逐次确认" in dlg_re.inner_text() and "审批 ID" in dlg_re.inner_text(),
            dlg_re.inner_text()[:200].replace("\n", " "),
        )
        browser.shot(page1, "e2e05-01-approval-after-reload.png")

        # 多页面：第二个页面打开同一会话，同样看到待审批
        goto_session(page2, port, sid)
        wait_dialog_visible(page2, 15)
        first_pending = ok(port, f"/sessions/{sid}/approvals")
        first_id = str(first_pending[0].get("approval_id") or "") if first_pending else ""
        second_id = ""
        h.check(
            "E2E-05 同一会话第二个页面也能看到待审批",
            first_id != "" and first_id in dialog_text(page2),
            "page2 dialog",
        )

        # 页面 1 批准 → 页面 2 通过 SSE 推送/轮询同步清除旧审批（可能被第二次调用直接替换）
        page1.locator(".dialog").first.get_by_role("button", name="允许", exact=True).click()
        wait_until(lambda: first_id not in dialog_text(page1), 15, "page1 first approval consumed")
        wait_until(lambda: first_id not in dialog_text(page2), 15, "page2 stale approval removed")
        h.check(
            "E2E-05 页面 1 批准后页面 2 自动同步移除已处理审批（无陈旧审批）",
            first_id not in dialog_text(page2),
            "page2 stale cleared",
        )
        browser.shot(page2, "e2e05-02-multipage-synced.png")

        second_id = wait_until(
            lambda: next(
                (
                    str(item.get("approval_id"))
                    for item in ok(port, f"/sessions/{sid}/approvals")
                    if item.get("approval_id") and str(item.get("approval_id")) != first_id
                ),
                "",
            ),
            20,
            "second approval pending",
        )
        wait_until(lambda: second_id in dialog_text(page2), 20, "page2 second approval dialog")
        wait_until(lambda: second_id in dialog_text(page1), 20, "page1 second approval dialog")
        page2.locator(".dialog").first.get_by_role("button", name="允许", exact=True).click()
        wait_until(
            lambda: ok(port, f"/sessions/{sid}/approvals") == [], 15, "second approval consumed"
        )
        thread.join(timeout=30)
        wait_until(
            lambda: dialog_text(page1) == "" and dialog_text(page2) == "",
            20,
            "approval dialogs cleared on both pages",
        )
        h.check(
            "E2E-05 带外轮次在两次审批后正常结束",
            not thread.is_alive() and "error" not in result,
            json.dumps(result, ensure_ascii=False)[:200],
        )
        d = wait_turn_end(port, sid, 1, timeout=45)
        ap = approvals_of(d["events"])
        h.check(
            "E2E-05 多页面交替批准两次调用，事件记录完整",
            len(ap["asked"]) == 2
            and len(ap["decided"]) == 2
            and all(x.get("approved") is True for x in ap["decided"]),
            json.dumps(ap, ensure_ascii=False)[:260],
        )
        h.check(
            "E2E-05 页面无 console 错误",
            not errors1 and not errors2,
            "; ".join((errors1 + errors2)[:3]),
        )
    except Exception as exc:
        h.check("E2E-05 审批刷新与多页面流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        ctx1.close()
        ctx2.close()
        h.stop("e2e05")

    # —— 审批超时：不操作，等待后端按超时裁决并同步界面（连续两次调用各自超时） ——
    port_t = PORTS["e2e05b"]
    ws_t = h.make_ws(
        "e2e05b",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "5",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e05b", ws_t, port_t, FE04_SRC)
    context, page, errors = browser.page()
    try:
        sid_t = create_session(port_t, "E2E-05b 审批超时")
        scenario["sid_timeout"] = sid_t
        goto_session(page, port_t, sid_t)
        pick_permission(page, "询问")
        send_message(page, "[[mock:approval]] 请执行两次经验确认操作。")
        dlg_t = wait_dialog_visible(page, 30)
        h.check(
            "E2E-05b 弹窗展示后端给出的超时时间（剩余秒数）",
            "超时" in dlg_t.inner_text() and "剩余" in dlg_t.inner_text(),
            dlg_t.inner_text()[:180].replace("\n", " "),
        )
        first_id = wait_until(
            lambda: (
                (items := ok(port_t, f"/sessions/{sid_t}/approvals"))
                and items[0].get("approval_id")
            ),
            10,
            "first approval id",
        )
        scenario["timeout_first_id"] = first_id
        # 第一次超时：后端裁决 approved=false，前端不得停留在陈旧审批上
        wait_until(
            lambda: any(
                x.get("tool_call_id") == first_id and x.get("approved") is False
                for x in approvals_of(detail(port_t, sid_t)["events"])["decided"]
            ),
            15,
            "first approval timed out",
        )
        wait_until(
            lambda: all(
                item.get("approval_id") != first_id
                for item in ok(port_t, f"/sessions/{sid_t}/approvals")
            ),
            10,
            "stale approval removed",
        )
        wait_until(
            lambda: (
                page.locator(".dialog").count() == 0
                or first_id not in page.locator(".dialog").first.inner_text()
            ),
            8,
            "dialog no longer shows timed-out approval",
        )
        browser.shot(page, "e2e05-03-approval-timeout.png")
        # 第二次调用同样无人操作 → 超时；轮次结束后界面自动清理，无遗留弹窗
        d_t = wait_turn_end(port_t, sid_t, 1, timeout=45)
        page.wait_for_selector(".dialog", state="detached", timeout=15000)
        ap_t = approvals_of(d_t["events"])
        h.check(
            "E2E-05b 两次审批均按超时裁决（decided approved=false）并清理待审批",
            len(ap_t["asked"]) == 2
            and len(ap_t["decided"]) == 2
            and all(x.get("approved") is False for x in ap_t["decided"])
            and ok(port_t, f"/sessions/{sid_t}/approvals") == [],
            json.dumps(ap_t, ensure_ascii=False)[:300],
        )
        h.check(
            "E2E-05b 超时后界面自动清理审批弹窗（不残留陈旧审批）",
            page.locator(".dialog").count() == 0,
            "dialog cleared",
        )
        h.check("E2E-05b 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-05b 审批超时流程", False, str(exc))
        scenario["timeout_error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e05b")


# ——————————————————————————————— E2E-06 SSE 事件一致性 ———————————————————————————————


def e2e06(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-06 事件回放/SSE 续传与界面一致 =====", flush=True)
    port = PORTS["e2e06"]
    ws = h.make_ws(
        "e2e06", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0", "UA_LLM_MODEL": "mock-chat"}
    )
    h.start_backend("e2e06", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-06", {"category": "真实后端+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-06 事件一致性")
        scenario["sid"] = sid
        goto_session(page, port, sid, permission="allow")
        pick_permission(page, "全自动")
        send_message(page, "[[mock:chat]] 你好，E2E-06 事件一致性。")
        wait_turn_end(port, sid, 1, timeout=45)
        page.wait_for_timeout(800)
        chat_text = page.locator(".chat").inner_text()
        h.check(
            "E2E-06 界面展示模拟模型回复与用户消息",
            "FE-04 模拟模型回复" in chat_text and "E2E-06 事件一致性" in chat_text,
            chat_text[-180:].replace("\n", " "),
        )

        replay = ok(port, f"/sessions/{sid}/events?after_seq=-1&limit=500")
        events = replay["events"]
        seqs = [e["seq"] for e in events]
        h.check(
            "E2E-06 /sessions/{id}/events 回放按 seq 严格递增且 latest_seq 对齐",
            seqs == sorted(seqs)
            and len(set(seqs)) == len(seqs)
            and replay["latest_seq"] == seqs[-1],
            f"n={len(events)} latest={replay['latest_seq']}",
        )
        h.check(
            "E2E-06 回放事件全部来自产品白名单（无内部事件）",
            set(event_types(events)) <= PRODUCT_EVENT_TYPES and "turn/end" in event_types(events),
            str(sorted(set(event_types(events)))),
        )

        mid = seqs[len(seqs) // 2]
        status, raw, headers = _request(
            f"http://127.0.0.1:{port}/sessions/{sid}/events/stream?after_seq=-1&follow=false",
            timeout=30,
        )
        text = raw.decode("utf-8", "replace")
        ids = [int(m) for m in re.findall(r"^id: (\d+)$", text, flags=re.M)]
        h.check(
            "E2E-06 SSE 只读流 Content-Type 为 text/event-stream 且每帧带 id",
            status == 200
            and "text/event-stream" in headers.get("content-type", "")
            and ids == seqs,
            f"ids={ids[:6]}...{ids[-3:]} seqs={seqs[:3]}...{seqs[-2:]}",
        )
        status2, raw2, _ = _request(
            f"http://127.0.0.1:{port}/sessions/{sid}/events/stream?after_seq={mid}&follow=false",
            timeout=30,
        )
        ids2 = [
            int(m) for m in re.findall(r"^id: (\d+)$", raw2.decode("utf-8", "replace"), flags=re.M)
        ]
        h.check(
            "E2E-06 SSE after_seq 断线续传只返回增量事件",
            status2 == 200 and all(i > mid for i in ids2) and ids2 == [s for s in seqs if s > mid],
            f"mid={mid} got={ids2[:5]} total={len(ids2)}",
        )
        status3, raw3, _ = _request(
            f"http://127.0.0.1:{port}/sessions/{sid}/events/stream?after_seq=-1&follow=false",
            headers={"Last-Event-ID": str(mid)},
            timeout=30,
        )
        ids3 = [
            int(m) for m in re.findall(r"^id: (\d+)$", raw3.decode("utf-8", "replace"), flags=re.M)
        ]
        h.check(
            "E2E-06 SSE 支持 Last-Event-ID 续传（与 after_seq 等价）",
            status3 == 200 and ids3 == [s for s in seqs if s > mid],
            f"got={ids3[:5]} total={len(ids3)}",
        )

        raw_events = ok(port, f"/sessions/{sid}")["events"]
        raw_types = set(event_types(raw_events))
        internal_types = raw_types - PRODUCT_EVENT_TYPES
        h.check(
            "E2E-06 原始事件含内部事件但回放不泄漏（白名单过滤生效）",
            bool(internal_types) and not (set(event_types(events)) & internal_types),
            f"raw={sorted(raw_types)} internal={sorted(internal_types)}",
        )
        browser.shot(page, "e2e06-01-event-consistency.png")
        h.check("E2E-06 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-06 事件一致性流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e06")


# ——————————————————————————————— E2E-07 多会话隔离 ———————————————————————————————


def e2e07(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-07 多会话/审批/事件隔离（真实后端+模拟模型） =====", flush=True)
    port = PORTS["e2e07"]
    ws = h.make_ws(
        "e2e07",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "30",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e07", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-07", {"category": "真实后端+模拟模型+真实前端"}
    )
    ctx_a, page_a, errors_a = browser.page()
    ctx_b, page_b, errors_b = browser.page()
    try:
        sid_a = create_session(port, "E2E-07 会话 A")
        sid_b = create_session(port, "E2E-07 会话 B")
        create_goal(port, sid_a, "E2E-07 会话 A 的目标", [], max_rounds=2)
        create_goal(port, sid_b, "E2E-07 会话 B 的目标", [], max_rounds=2)
        scenario.update({"sid_a": sid_a, "sid_b": sid_b})

        # 会话 A 页面（本地全自动，后端 ask 收窄）：发送普通消息
        goto_session(page_a, port, sid_a, permission="allow")
        send_message(page_a, "[[mock:chat_a]] 会话 A 的消息")
        wait_turn_end(port, sid_a, 1, timeout=45)
        page_a.wait_for_timeout(800)
        text_a = page_a.locator(".chat").inner_text()
        h.check(
            "E2E-07 会话 A 页面只展示 A 的消息与回复",
            "FE-04 会话 A 的模拟回复" in text_a and "会话 B" not in text_a,
            text_a[-160:].replace("\n", " "),
        )

        # 会话 B 后台触发审批（不打开 B 页面）
        result: dict[str, Any] = {}
        thread = send_api_async(
            port,
            sid_b,
            {"text": "[[mock:approval]] 会话 B 的确认请求", "permission": "ask"},
            result,
        )
        wait_until(
            lambda: len(ok(port, f"/sessions/{sid_b}/approvals")) == 1,
            25,
            "B approval pending",
            interval=0.4,
        )
        page_a.wait_for_timeout(2500)
        h.check(
            "E2E-07 会话 B 的待审批不会在会话 A 页面弹出",
            page_a.locator(".dialog").count() == 0
            and ok(port, f"/sessions/{sid_a}/approvals") == [],
            f"dialog={page_a.locator('.dialog').count()}",
        )

        # 事件回放不串会话
        ev_a = json.dumps(
            ok(port, f"/sessions/{sid_a}/events?limit=500")["events"], ensure_ascii=False
        )
        ev_b = json.dumps(
            ok(port, f"/sessions/{sid_b}/events?limit=500")["events"], ensure_ascii=False
        )
        h.check(
            "E2E-07 会话事件回放按会话隔离",
            "会话 B" not in ev_a
            and sid_b not in ev_a
            and "会话 A 的消息" not in ev_b
            and sid_a not in ev_b,
            f"a_len={len(ev_a)} b_len={len(ev_b)}",
        )

        # 打开 B 页面：待审批恢复并逐次批准
        goto_session(page_b, port, sid_b)
        wait_dialog_visible(page_b, 15)
        h.check(
            "E2E-07 会话 B 页面恢复 B 的待审批（且不出现 A 的消息）",
            "必须逐次确认" in page_b.locator(".dialog").first.inner_text()
            and "会话 A 的消息" not in page_b.locator(".chat").inner_text(),
            page_b.locator(".dialog").first.inner_text()[:120].replace("\n", " "),
        )
        browser.shot(page_b, "e2e07-01-session-b-approval.png")
        for _ in range(2):
            dlg = wait_dialog_visible(page_b, 20)
            dlg.get_by_role("button", name="允许", exact=True).click()
            page_b.wait_for_selector(".dialog", state="detached", timeout=15000)
        thread.join(timeout=40)
        wait_turn_end(port, sid_b, 1, timeout=45)
        h.check(
            "E2E-07 会话 B 的审批在 B 页面处理完成",
            "error" not in result and len(ok(port, f"/sessions/{sid_b}/approvals")) == 0,
            json.dumps(result, ensure_ascii=False)[:160],
        )

        tasks = ok(port, "/tasks?limit=50")
        ids = {item["session_id"] for item in tasks.get("items") or []}
        h.check(
            "E2E-07 任务聚合跨会话但每项带明确 session_id",
            {sid_a, sid_b} <= ids and tasks.get("total") == 2,
            str(sorted(ids)),
        )
        h.check(
            "E2E-07 页面无 console 错误",
            not errors_a and not errors_b,
            "; ".join((errors_a + errors_b)[:3]),
        )
    except Exception as exc:
        h.check("E2E-07 多会话隔离流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        ctx_a.close()
        ctx_b.close()
        h.stop("e2e07")


# ——————————————————————————————— E2E-08 记忆与经验 ———————————————————————————————


def e2e08(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-08 记忆与经验查询/筛选/来源追溯 =====", flush=True)
    port = PORTS["e2e08"]
    ws = h.make_ws("e2e08", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0"})
    h.start_backend("e2e08", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-08", {"category": "真实后端+真实前端（数据经 API 预置）"}
    )
    context, page, errors = browser.page()
    try:
        m1 = ok(
            port,
            "/memories",
            "POST",
            {
                "text": "E2E-08 记忆：部署服务前先运行健康检查脚本",
                "tags": ["deploy", "ops"],
                "kind": "rule",
            },
        )["memory"]
        m2 = ok(
            port,
            "/memories",
            "POST",
            {"text": "E2E-08 记忆：用户偏好简洁的中文回复", "tags": ["pref"], "kind": "preference"},
        )["memory"]
        e1 = ok(
            port,
            "/experiences",
            "POST",
            {
                "text": "E2E-08 经验：写文件后先回读再声明完成",
                "type": "procedure",
                "conditions": ["写文件"],
                "observed": "上次没回读导致核验失败",
                "inference": "写后回读可避免误报完成",
                "tags": ["file"],
            },
        )["experience"]
        e2 = ok(
            port,
            "/experiences",
            "POST",
            {
                "text": "E2E-08 经验：长命令先转后台再轮询",
                "type": "solution",
                "conditions": ["命令耗时较长"],
                "observed": "前台等待超时",
                "inference": "后台句柄可控",
            },
        )["experience"]
        ok(port, f"/experiences/{e1['id']}/confirm", "POST")
        scenario.update(
            {"memory_ids": [m1["id"], m2["id"]], "experience_ids": [e1["id"], e2["id"]]}
        )

        goto_view(page, port, "ops")
        page.wait_for_selector(".ops", timeout=15000)
        page.wait_for_selector("text=E2E-08 记忆：部署服务前先运行健康检查脚本", timeout=15000)
        h.check(
            "E2E-08 操作台默认记忆面板列出后端记忆",
            "E2E-08 记忆：部署服务前先运行健康检查脚本" in page.locator(".ops__body").inner_text()
            and "E2E-08 记忆：用户偏好简洁的中文回复" in page.locator(".ops__body").inner_text(),
            "two memories",
        )
        browser.shot(page, "e2e08-01-memory-panel.png")

        page.get_by_label("搜索记忆").fill("部署")
        page.get_by_role("button", name="搜索", exact=True).click()
        wait_until(
            lambda: (
                "E2E-08 记忆：用户偏好简洁的中文回复" not in page.locator(".ops__body").inner_text()
            ),
            10,
            "search filtered",
        )
        h.check(
            "E2E-08 记忆搜索按后端 q 过滤（仅保留匹配项）",
            "E2E-08 记忆：部署服务前先运行健康检查脚本" in page.locator(".ops__body").inner_text(),
            "search ok",
        )
        page.get_by_label("搜索记忆").fill("")
        page.get_by_role("button", name="搜索", exact=True).click()
        page.wait_for_timeout(500)
        page.get_by_label("记忆类型筛选").select_option("rule")
        wait_until(
            lambda: (
                "E2E-08 记忆：用户偏好简洁的中文回复" not in page.locator(".ops__body").inner_text()
            ),
            10,
            "kind filtered",
        )
        h.check(
            "E2E-08 记忆类型筛选（rule）只保留规则类记忆",
            "E2E-08 记忆：部署服务前先运行健康检查脚本" in page.locator(".ops__body").inner_text(),
            "kind ok",
        )

        page.locator(
            ".ops__card", has_text="E2E-08 记忆：部署服务前先运行健康检查脚本"
        ).get_by_role("button", name="详情", exact=True).click()
        dlg = page.get_by_role("dialog", name="记忆详情")
        dlg.wait_for(state="visible", timeout=8000)
        h.check(
            "E2E-08 记忆详情展示后端记录（含来源/标签/作用域）",
            "E2E-08 记忆：部署服务前先运行健康检查脚本" in dlg.inner_text()
            and "deploy" in dlg.inner_text()
            and "source" in dlg.inner_text(),
            dlg.inner_text()[:180].replace("\n", " "),
        )
        dlg.get_by_role("button", name="关闭", exact=True).click()
        page.get_by_role("dialog", name="记忆详情").wait_for(state="detached", timeout=8000)

        page.get_by_role("tab", name="经验").click()
        page.wait_for_selector("text=E2E-08 经验：写文件后先回读再声明完成", timeout=15000)
        exp_text = page.locator(".ops__body").inner_text()
        h.check(
            "E2E-08 经验面板列出候选与已确认经历及其状态",
            "E2E-08 经验：写文件后先回读再声明完成" in exp_text
            and "E2E-08 经验：长命令先转后台再轮询" in exp_text
            and "已确认" in exp_text
            and "候选" in exp_text,
            exp_text[:200].replace("\n", " "),
        )
        page.get_by_label("经验状态筛选").select_option("confirmed")
        wait_until(
            lambda: (
                "E2E-08 经验：长命令先转后台再轮询" not in page.locator(".ops__body").inner_text()
            ),
            10,
            "experience status filtered",
        )
        h.check(
            "E2E-08 经验状态筛选（confirmed）只保留已确认经历",
            "E2E-08 经验：写文件后先回读再声明完成" in page.locator(".ops__body").inner_text(),
            "status ok",
        )
        browser.shot(page, "e2e08-02-experience-panel.png")

        page.locator(".ops__card", has_text="E2E-08 经验：写文件后先回读再声明完成").get_by_role(
            "button", name="来源 / 证据"
        ).click()
        dlg2 = page.get_by_role("dialog", name="经验来源与证据")
        dlg2.wait_for(state="visible", timeout=8000)
        dlg2_text = dlg2.inner_text()
        h.check(
            "E2E-08 经验来源与证据弹窗展示观察/推断/来源会话/trace",
            "观察（逐字摘录）" in dlg2_text
            and "推断（未验证）" in dlg2_text
            and "来源会话" in dlg2_text
            and "事件引用（trace）" in dlg2_text
            and "上次没回读导致核验失败" in dlg2_text,
            dlg2_text[:220].replace("\n", " "),
        )
        browser.shot(page, "e2e08-03-experience-trace.png")
        h.check("E2E-08 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-08 记忆与经验流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e08")


# ——————————————————————————————— E2E-09 调度与主动服务 ———————————————————————————————


def e2e09(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-09 调度与提醒：main 后端降级 + UA-2 候选能力（隔离集成） =====", flush=True)
    # Part A：main 后端（无统一调度/心跳/主动服务）——提醒可用，其余如实显示不可用
    port = PORTS["e2e09"]
    ws = h.make_ws("e2e09", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0"})
    h.start_backend("e2e09", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-09", {"category": "真实后端（main 与 UA-2 候选隔离集成）+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        info = ok(port, "/runtime/info")
        h.check(
            "E2E-09 main 后端 runtime/info 声明非 UA-2 且能力如实",
            info.get("backend") == "main"
            and info.get("features", {}).get("reminders") is True
            and info.get("features", {}).get("scheduler") is False,
            json.dumps(info.get("features"), ensure_ascii=False)[:220],
        )
        goto_view(page, port, "ops")
        page.get_by_role("tab", name="调度与提醒").click()
        page.wait_for_selector(".ops__pane", timeout=10000)
        page.wait_for_selector("text=统一调度引擎", timeout=12000)
        pane_text = page.locator(".ops__pane").inner_text()
        h.check(
            "E2E-09 main 后端：调度/事件规则/心跳/主动服务如实显示不可用",
            "当前后端未装配统一调度引擎" in pane_text and "不可用" in pane_text,
            pane_text[:240].replace("\n", " "),
        )

        # 提醒在 main 后端可用：创建 → 列表 → 取消
        page.get_by_label("提醒内容").fill("E2E-09 提醒：检查夜间任务")
        page.get_by_label("提醒到期时间").fill("2027-01-01T10:00")
        page.get_by_role("button", name="创建提醒").click()
        page.wait_for_selector("text=E2E-09 提醒：检查夜间任务", timeout=15000)
        rems = ok(port, "/reminders?include_done=true")
        h.check(
            "E2E-09 提醒通过真实后端创建并持久化到列表",
            any("E2E-09 提醒" in str(r.get("text")) for r in rems.get("items") or [])
            and rems.get("persistent") is True,
            json.dumps(rems.get("items"), ensure_ascii=False)[:220],
        )
        browser.shot(page, "e2e09-01-main-schedule-degraded.png")
        page.locator(".ops__card", has_text="E2E-09 提醒：检查夜间任务").get_by_role(
            "button", name="取消", exact=True
        ).click()
        wait_until(
            lambda: (
                not any(
                    "E2E-09 提醒" in str(r.get("text"))
                    for r in ok(port, "/reminders?include_done=false").get("items") or []
                )
            ),
            15,
            "reminder cancelled",
        )
        h.check(
            "E2E-09 取消提醒后从待触发列表移除",
            not any(
                "E2E-09 提醒" in str(r.get("text"))
                for r in ok(port, "/reminders?include_done=false").get("items") or []
            ),
            "removed",
        )
        h.check("E2E-09 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-09 main 后端调度降级/提醒流程", False, str(exc))
        scenario["error_main"] = str(exc)
    finally:
        context.close()
        h.stop("e2e09")

    # Part B：UA-2 隔离集成候选（fe-04-ua2 worktree 源码）
    ua2_src = Path(UA2_SRC)
    if not (ua2_src / "universal_agent" / "interfaces" / "api" / "app.py").exists():
        h.blocked("E2E-09 UA-2 候选调度/心跳/主动服务", f"UA-2 隔离集成源码不存在：{ua2_src}")
        return
    port_u = PORTS["e2e09b"]
    ws_u = h.make_ws(
        "e2e09b", {"UA_PERMISSION": "allow", "UA_TASK_DRIVER": "0", "UA_LLM_MODEL": "mock-chat"}
    )
    h.start_backend("e2e09b", ws_u, port_u, str(ua2_src))
    context, page, errors = browser.page()
    try:
        info_u = ok(port_u, "/runtime/info")
        feats = info_u.get("features", {})
        h.check(
            "E2E-09 UA-2 后端 runtime/info 识别为 ua-2 且能力开启",
            info_u.get("backend") == "ua-2"
            and feats.get("heartbeat") is True
            and feats.get("scheduler") is True
            and feats.get("event_rules") is True
            and feats.get("proactive") is True,
            json.dumps(feats, ensure_ascii=False)[:260],
        )
        sid_u = create_session(port_u, "E2E-09 UA-2 操作台")
        goto_view(page, port_u, "ops", sid_u)
        page.get_by_role("tab", name="调度与提醒").click()
        page.wait_for_selector("text=统一调度引擎可用", timeout=15000)
        page.wait_for_timeout(800)
        pane_u = page.locator(".ops__pane").inner_text()
        h.check(
            "E2E-09 UA-2 后端：调度/事件规则/心跳/主动服务面板全部可用（无不可用占位）",
            "统一调度引擎可用" in pane_u
            and "事件触发规则" in pane_u
            and "心跳长期任务" in pane_u
            and "主动服务" in pane_u
            and "当前后端未装配统一调度引擎" not in pane_u
            and "没有调度定义" in pane_u
            and "没有心跳任务" in pane_u,
            pane_u[-320:].replace("\n", " "),
        )
        browser.shot(page, "e2e09-02-ua2-schedule-available.png")

        page.get_by_role("tab", name="运行与上下文").click()
        page.wait_for_selector("text=后端 UA-2 候选", timeout=12000)
        rt_u = page.locator(".ops__pane").inner_text()
        h.check(
            "E2E-09 UA-2 运行面板展示 UA-2 后端、能力与 Context/任务记忆只读视图",
            "后端 UA-2 候选" in rt_u
            and "心跳任务：可用" in rt_u
            and "统一调度：可用" in rt_u
            and "主动服务：可用" in rt_u
            and "会话上下文 / 任务记忆" in rt_u,
            rt_u[:300].replace("\n", " "),
        )
        browser.shot(page, "e2e09-03-ua2-runtime.png")
        h.check("E2E-09 UA-2 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-09 UA-2 候选调度/运行面板流程", False, str(exc))
        scenario["error_ua2"] = str(exc)
    finally:
        context.close()
        h.stop("e2e09b")


# ——————————————————————————————— E2E-10 旧后端兼容与降级 ———————————————————————————————


def e2e10(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-10 旧后端（main@27d48d2）兼容与功能降级 =====", flush=True)
    port = PORTS["e2e10"]
    ws = h.make_ws(
        "e2e10",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "30",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e10", ws, port, OLD_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-10", {"category": "真实旧后端（main@27d48d2）+模拟模型+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        # 旧后端没有 FE-04 路由，且 SPA 静态回退会把未知 GET 路径返回 index.html（200 + HTML）。
        status_new, raw_new, headers_new = _request(f"http://127.0.0.1:{port}/tasks", timeout=15)
        body_new = raw_new.decode("utf-8", "replace").lstrip()
        h.check(
            "E2E-10 旧后端确实缺少 FE-04 接口（/tasks 落到 SPA 回退页而非 JSON）",
            status_new in (200, 404)
            and body_new.startswith("<")
            and "application/json" not in headers_new.get("content-type", ""),
            f"status={status_new} type={headers_new.get('content-type')} body={body_new[:40]}",
        )
        sid = create_session(port, "E2E-10 旧后端兼容")
        create_goal(port, sid, "E2E-10 旧后端目标：兼容性验证", [], max_rounds=2)
        scenario["sid"] = sid

        # 任务中心：回退旧接口组合查询
        goto_view(page, port, "tasks", sid)
        page.wait_for_selector(".taskcard", timeout=15000)
        tasks_body = page.locator(".tasks").inner_text()
        h.check(
            "E2E-10 旧后端任务中心回退 legacy 组合查询并明确提示",
            "当前后端未提供任务聚合接口（/tasks）" in tasks_body
            and "E2E-10 旧后端目标" in tasks_body,
            tasks_body[:220].replace("\n", " "),
        )
        browser.shot(page, "e2e10-01-old-backend-tasks-legacy.png")

        # 对话仍可用（旧后端 + 模拟模型）
        goto_session(page, port, sid)
        pick_permission(page, "询问")
        send_message(page, "[[mock:chat]] 你好，旧后端兼容测试。")
        wait_turn_end(port, sid, 1, timeout=45)
        page.wait_for_timeout(700)
        h.check(
            "E2E-10 旧后端对话链路保持可用",
            "FE-04 模拟模型回复" in page.locator(".chat").inner_text(),
            page.locator(".chat").inner_text()[-120:].replace("\n", " "),
        )

        # 旧后端审批元信息缺失：从会话事件补齐 must_confirm，宁保守不扩大授权
        sid_ap = create_session(port, "E2E-10 旧后端审批")
        goto_session(page, port, sid_ap)
        pick_permission(page, "全自动")
        send_message(page, "[[mock:approval]] 旧后端审批门控。")
        dlg = wait_dialog_visible(page, 30)
        page.wait_for_timeout(1800)
        dlg_text = dlg.inner_text()
        h.check(
            "E2E-10 旧后端 /approvals 缺 must_confirm：按元信息未知保守处理（全自动不自动批准、无记忆授权按钮）",
            dlg.is_visible()
            and "审批元信息未知" in dlg_text
            and dlg.get_by_role("button", name="本会话全部允许").count() == 0,
            dlg_text[:220].replace("\n", " "),
        )
        browser.shot(page, "e2e10-02-old-backend-approval-meta.png")
        for _ in range(2):
            cur = wait_dialog_visible(page, 20)
            cur.get_by_role("button", name="允许", exact=True).click()
            page.wait_for_selector(".dialog", state="detached", timeout=15000)
        wait_turn_end(port, sid_ap, 1, timeout=45)
        ap_old = approvals_of(detail(port, sid_ap)["events"])
        h.check(
            "E2E-10 旧后端两次审批均逐次人工完成，且落盘事件 must_confirm=true",
            len(ap_old["asked"]) == 2
            and len(ap_old["decided"]) == 2
            and all(a.get("must_confirm") is True for a in ap_old["asked"])
            and all(x.get("approved") is True for x in ap_old["decided"]),
            json.dumps(ap_old, ensure_ascii=False)[:260],
        )

        # 操作台在旧后端：缺失能力报错/不可用，不伪造数据
        goto_view(page, port, "ops")
        page.wait_for_selector(".ops", timeout=15000)
        page.wait_for_timeout(1200)
        ops_text = page.locator(".ops__body").inner_text()
        h.check(
            "E2E-10 旧后端操作台清晰降级（可读的『接口未提供/能力不可用』，无原始 JSON 解析错误、不伪造数据）",
            ("不可用" in ops_text or "未提供该接口" in ops_text)
            and "Unexpected token" not in ops_text
            and "E2E-10 旧后端目标" not in ops_text
            and "没有符合条件的记忆" not in ops_text,
            ops_text[:220].replace("\n", " "),
        )
        page.get_by_role("tab", name="调度与提醒").click()
        page.wait_for_timeout(1200)
        sched_text = page.locator(".ops__pane").inner_text()
        h.check(
            "E2E-10 旧后端提醒/调度显示不可用而非空白或假数据",
            "不可用" in sched_text
            and "Unexpected token" not in sched_text
            and "没有提醒" not in sched_text,
            sched_text[:220].replace("\n", " "),
        )
        browser.shot(page, "e2e10-03-old-backend-ops-degraded.png")
        h.check("E2E-10 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-10 旧后端兼容流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e10")


# ——————————————————————————————— E2E-11 模型切换与任务连续 ———————————————————————————————


def e2e11(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-11 模型切换与任务连续性（新接口层下的切换） =====", flush=True)
    port = PORTS["e2e11"]
    ws = h.make_ws(
        "e2e11",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_LLM_MODEL": "mock-model-a",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e11", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-11", {"category": "真实后端+模拟模型（按模型名记录调用）+真实前端"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-11 模型切换连续性")
        goal = create_goal(
            port,
            sid,
            "E2E-11 目标：先写 result.txt 再声明完成",
            [{"kind": "file_equals", "path": "result.txt", "value": "OK"}],
            max_rounds=3,
        )["goal"]
        scenario.update({"sid": sid, "goal_id": goal["id"]})
        pos = len(h.read_mock())
        t1 = ok(
            port,
            f"/sessions/{sid}/messages",
            "POST",
            {"text": "[[mock:step1]] 第一步：写入 result.txt", "permission": "allow"},
            timeout=60,
        )
        _ = t1
        wait_turn_end(port, sid, 1, timeout=40)
        switched = ok(port, "/settings", "PATCH", {"model": "mock-model-b"})
        h.check(
            "E2E-11 PATCH /settings 切换模型到 mock-model-b",
            switched.get("model") == "mock-model-b",
            str(switched.get("model")),
        )
        ok(
            port,
            f"/sessions/{sid}/messages",
            "POST",
            {"text": "[[mock:step2]] 第二步：声明完成", "permission": "allow"},
            timeout=60,
        )
        d = wait_turn_end(port, sid, 2, timeout=40)
        calls = h.read_mock()[pos:]
        models1 = sorted({c["model"] for c in calls if c.get("script") == "step1"})
        models2 = sorted({c["model"] for c in calls if c.get("script") == "step2"})
        h.check(
            "E2E-11 第 1 轮请求模型 A、切换后第 2 轮请求模型 B（mock 调用日志）",
            models1 == ["mock-model-a"] and models2 == ["mock-model-b"],
            f"turn1={models1} turn2={models2} calls={len(calls)}",
        )
        goal_now = d.get("goal") or {}
        turns = [e["data"].get("turn") for e in d["events"] if e["type"] == "turn/start"]
        seqs = [e["seq"] for e in d["events"]]
        h.check(
            "E2E-11 同一会话/同一目标/事件序号连续（切换不重置上下文）",
            goal_now.get("id") == goal["id"]
            and goal_now.get("phase") == "complete"
            and turns == [1, 2]
            and seqs == sorted(seqs),
            f"id={goal_now.get('id')} phase={goal_now.get('phase')} turns={turns}",
        )
        h.check(
            "E2E-11 切换后目标通过程序核验（result.txt=OK）",
            (ws / "result.txt").read_text(encoding="utf-8").strip() == "OK"
            and (d.get("task") or {}).get("completion_verified") is True,
            str((ws / "result.txt").read_text(encoding="utf-8")),
        )

        goto_session(page, port, sid)
        page.wait_for_selector(".goal", timeout=10000)
        page.wait_for_timeout(600)
        chat_text = page.locator(".chat").inner_text()
        goal_phase = page.locator(".goal__phase").inner_text()
        h.check(
            "E2E-11 重开页面：两轮历史保留且目标显示已完成（已核验）",
            "第一步：写入 result.txt" in chat_text
            and "第二步：声明完成" in chat_text
            and "已完成（已核验）" in goal_phase,
            f"phase={goal_phase}",
        )
        browser.shot(page, "e2e11-01-model-switch-continuity.png")

        goto_view(page, port, "tasks", sid)
        page.wait_for_selector(".taskcard", timeout=15000)
        page.locator(".taskcard").first.click()
        page.wait_for_selector(".taskdetail", timeout=10000)
        detail_text = page.locator(".taskdetail").inner_text()
        h.check(
            "E2E-11 任务中心同样展示已完成（已核验）",
            "已完成（已核验）" in detail_text and "verified" in detail_text,
            detail_text[:180].replace("\n", " "),
        )
        h.check("E2E-11 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-11 模型切换与任务连续流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e11")


# ——————————————————————————————— E2E-12 完成核验拒绝 ———————————————————————————————


def e2e12(h: Harness, browser: Browser) -> None:
    print(
        "\n===== E2E-12 声明完成但权威验收条件未通过：后端拒绝核验、前端不得展示已核验完成 =====",
        flush=True,
    )
    port = PORTS["e2e12"]
    ws = h.make_ws(
        "e2e12",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_LLM_MODEL": "mock-chat",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e12", ws, port, FE04_SRC)
    scenario = h.report["scenarios"].setdefault(
        "E2E-12", {"category": "真实后端+模拟模型+真实前端（核心安全验收）"}
    )
    context, page, errors = browser.page()
    try:
        sid = create_session(port, "E2E-12 核验拒绝")
        goal = create_goal(
            port,
            sid,
            "E2E-12 目标：result.txt 必须等于 OK",
            [{"kind": "file_equals", "path": "result.txt", "value": "OK"}],
            max_rounds=2,
        )["goal"]
        scenario.update(
            {
                "sid": sid,
                "goal_id": goal["id"],
                "condition": {"kind": "file_equals", "path": "result.txt", "value": "OK"},
            }
        )

        goto_session(page, port, sid, permission="allow")
        pick_permission(page, "全自动")
        send_message(page, "[[mock:wrongfile]] 请写入 result.txt 并声明完成。")
        d = wait_turn_end(port, sid, 1, timeout=45)
        page.wait_for_timeout(1200)
        content = (
            (ws / "result.txt").read_text(encoding="utf-8") if (ws / "result.txt").exists() else ""
        )
        task = d.get("task") or {}
        goal_now = d.get("goal") or {}
        ver = goal_now.get("verification") or {}
        h.check(
            "E2E-12 模拟模型确实写入错误内容 WRONG 并声明完成",
            content == "WRONG" and goal_now.get("phase") == "complete",
            f"content={content!r} phase={goal_now.get('phase')}",
        )
        h.check(
            "E2E-12 后端拒绝核验：task 非 complete/verified 且 completion_verified 不为 true",
            task.get("status") != "complete"
            and task.get("completion_verified") is not True
            and task.get("verification_state") != "verified",
            json.dumps(task, ensure_ascii=False)[:260],
        )
        h.check(
            "E2E-12 目标核验结论不是 verified",
            ver.get("state") != "verified",
            json.dumps(ver, ensure_ascii=False)[:200],
        )

        chat_body = page.locator("body").inner_text()
        goal_phase = (
            page.locator(".goal__phase").inner_text()
            if page.locator(".goal__phase").count()
            else ""
        )
        h.check(
            "E2E-12 对话页不展示『已完成（已核验）』/『已核验完成』，目标相位为待核验/未通过",
            "已完成（已核验）" not in chat_body
            and "已核验" not in chat_body
            and "已通过核验" not in chat_body
            and (
                "待核验" in goal_phase
                or "核验未通过" in goal_phase
                or "未通过" in goal_phase
                or "待核验" in chat_body
            ),
            f"goal_phase={goal_phase!r}",
        )
        browser.shot(page, "e2e12-01-chat-not-verified.png")

        # 任务中心：卡片与详情都不得显示已核验完成
        goto_view(page, port, "tasks", sid)
        page.wait_for_selector(".taskcard", timeout=15000)
        page.locator(".taskcard").first.click()
        page.wait_for_selector(".taskdetail", timeout=10000)
        page.wait_for_timeout(900)
        tasks_body = page.locator(".tasks").inner_text()
        card_text = page.locator(".taskcard").first.inner_text()
        detail_text = page.locator(".taskdetail").inner_text()
        h.check(
            "E2E-12 任务卡片显示待核验，不显示已完成（已核验）",
            "待核验" in card_text and "已完成（已核验）" not in card_text,
            card_text.replace("\n", " ")[:160],
        )
        h.check(
            "E2E-12 任务详情展示核验结论 unverified/未通过且无『已完成（已核验）』",
            "已完成（已核验）" not in tasks_body
            and "已核验" not in tasks_body
            and "待核验" in detail_text
            and ("unverified" in detail_text or "未通过" in detail_text),
            detail_text[:240].replace("\n", " "),
        )
        h.check(
            "E2E-12 任务详情提供人工确认入口（未核验不自动算完成）",
            page.get_by_role("button", name="确认已完成", exact=True).count() == 1
            and "重新核验" in detail_text,
            "confirm button present",
        )
        browser.shot(page, "e2e12-02-task-center-unverified.png")

        # 通知中心 / 顶部状态也不得出现已核验完成
        h.check(
            "E2E-12 全页文本均不含『已完成（已核验）』",
            "已完成（已核验）" not in page.locator("body").inner_text(),
            "no verified label",
        )
        scenario["backend_task"] = task
        scenario["backend_verification"] = ver
        scenario["file_content"] = content
        scenario["goal_phase_ui"] = goal_phase
        h.check("E2E-12 页面无 console 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-12 核验拒绝流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()
        h.stop("e2e12")


SCENARIOS = {
    "e2e01": e2e01,
    "e2e02": e2e02,
    "e2e03": e2e03,
    "e2e04": e2e04,
    "e2e05": e2e05,
    "e2e06": e2e06,
    "e2e07": e2e07,
    "e2e08": e2e08,
    "e2e09": e2e09,
    "e2e10": e2e10,
    "e2e11": e2e11,
    "e2e12": e2e12,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(FE / "e2e" / "out" / "fe04"))
    parser.add_argument("--only", default=",".join(SCENARIOS.keys()))
    args = parser.parse_args()
    out = Path(args.out)
    if not out.is_absolute():
        out = (ROOT / out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    only = [item.strip() for item in args.only.split(",") if item.strip()]

    h = Harness(out)
    started = time.time()
    try:
        h.start_mock()
        with sync_playwright() as p:
            browser = Browser(h, p)
            try:
                for key in only:
                    fn = SCENARIOS.get(key)
                    if fn is None:
                        h.check(f"未知场景 {key}", False, "unknown scenario")
                        continue
                    fn(h, browser)
            finally:
                browser.close()
    except Exception as exc:
        h.check("harness", False, f"{type(exc).__name__}: {exc}")
        import traceback

        traceback.print_exc()
    finally:
        h.stop_all()
        h.report["duration_s"] = round(time.time() - started, 1)
        h.report["failed"] = h.failed
        h.report["ok"] = h.failed == 0
        (out / "report.json").write_text(
            json.dumps(h.report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"\n[fe04] ok={h.failed == 0} failed={h.failed} checks={len(h.report['checks'])} blocked={len(h.report['blocked'])} duration={h.report['duration_s']}s -> {out / 'report.json'}",
            flush=True,
        )
    return 0 if h.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
