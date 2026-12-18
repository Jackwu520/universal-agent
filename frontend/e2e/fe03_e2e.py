"""FE-03 四项核心真实 E2E 验收（E2E-01 ~ E2E-04）。

真实后端（main 源码，`E:/industry-agent/src`）+ 隔离工作区 + 隔离配置 + 真实 LLM
（用户环境里的 key 只读复制到隔离 `.env`，不改用户文件）。所有模型请求经
`fe03_llm_proxy.py` 原样转发到上游并记录每次调用的 model，用于证明“真的调用了模型”
以及“切换后真的用了新模型”。

脚本自己启动/停止：
  - 本地 LLM 观测代理（默认 57899）
  - 按场景启动隔离后端：E2E-01(57821) / E2E-02(57822) / E2E-02b(57825) /
    E2E-03(57823) / E2E-04(57824)
  - Playwright Chromium（系统 Chrome，UA_CHROME 可覆盖）驱动真实前端（frontend/dist）

用法：
    python frontend/e2e/fe03_e2e.py --out frontend/e2e/out/fe03 [--only e2e01,e2e02]
输出：
    <out>/report.json、<out>/*.png、<out>/logs/*.log、<out>/llm-proxy.jsonl、
    <out>/ws/<场景>/ws（隔离工作区）
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

FE = Path(__file__).resolve().parents[1]
ROOT = FE.parent
PY = sys.executable
CHROME = os.environ.get("UA_CHROME") or "C:/Program Files/Google/Chrome/Application/chrome.exe"
SRC = os.environ.get("UA_FE03_SRC", "E:/industry-agent/src")
PROXY_PORT = int(os.environ.get("UA_FE03_PROXY_PORT", "57899"))
PORTS = {"e2e01": 57821, "e2e02": 57822, "e2e02b": 57825, "e2e03": 57823, "e2e04": 57824}
TERMINAL = {"complete", "unverified", "blocked", "paused", "exhausted"}
MODEL_A = "deepseek-v4.1-flash"
MODEL_B = os.environ.get("UA_FE03_MODEL_B", "glm-5.3-flash")


# ——————————————————————————————— API ———————————————————————————————


def api(port: int, path: str, method: str = "GET", body: dict | None = None, timeout: float = 90.0):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed: object = json.loads(raw)
        except Exception:
            parsed = raw
        return exc.code, parsed


def ok(port: int, path: str, method: str = "GET", body: dict | None = None, timeout: float = 90.0):
    status, data = api(port, path, method, body, timeout)
    if not (200 <= status < 300):
        raise RuntimeError(f"{method} {path} -> {status}: {str(data)[:300]}")
    return data


def detail(port: int, sid: str, timeout: float = 30.0) -> dict:
    return ok(port, f"/sessions/{sid}", timeout=timeout)


def create_session(port: int, title: str) -> str:
    meta = ok(port, "/sessions", "POST", {"title": title})
    return meta["session_id"]


def create_goal(
    port: int,
    sid: str,
    objective: str,
    conditions: list[dict],
    max_rounds: int = 2,
    note: str = "FE-03 E2E",
):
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


def pair_tools(events: list[dict]) -> list[dict]:
    """把 tool/call 与 tool/result 配成一条，返回 [{call_id,name,args,code,text}]。"""
    calls: dict[str, dict] = {}
    out: list[dict] = []
    for event in events:
        etype = event.get("type")
        data = event.get("data") or {}
        if etype == "tool/call":
            call_id = data.get("tool_call_id") or ""
            calls[call_id] = {
                "call_id": call_id,
                "name": data.get("name"),
                "args": data.get("arguments") or {},
            }
            out.append({**calls[call_id], "code": None, "text": ""})
        elif etype == "tool/result":
            message = data.get("message") or {}
            call_id = message.get("tool_call_id") or ""
            texts = [
                block.get("text", "")
                for block in (message.get("content") or [])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            text = "\n".join(texts)
            entry = next((item for item in out if item["call_id"] == call_id), None)
            if entry is None:
                entry = {"call_id": call_id, "name": "tool", "args": {}}
                out.append(entry)
            entry["code"] = data.get("code")
            entry["text"] = text
    return out


def approvals_events(events: list[dict]) -> dict:
    asked = [e["data"] for e in events if e.get("type") == "approval/asked"]
    decided = [e["data"] for e in events if e.get("type") == "approval/decided"]
    return {"asked": asked, "decided": decided}


def wait_terminal(port: int, sid: str, timeout: float = 200.0) -> tuple[dict, dict]:
    """等待任务进入稳定终态。

    不能只看 `task.status in TERMINAL`：模型在 turn 内调用 `update_goal complete` 的瞬间，
    `assess_task` 会短暂给出 `unverified`（"完成事件所在的 turn 尚未收尾"），随后 turn 收尾、
    后台驱动器才把核验结论落盘。因此这里要求连续两次轮询（间隔约 1.6s）信号完全一致。
    """
    deadline = time.time() + timeout
    last: dict = {}
    last_sig = None
    stable = 0
    while time.time() < deadline:
        status, data = api(port, f"/sessions/{sid}", timeout=30)
        if status == 200:
            last = data
            task = data.get("task") or {}
            goal = data.get("goal") or {}
            st = ok(port, f"/sessions/{sid}/status")
            sig = (
                task.get("status"),
                task.get("reason"),
                task.get("completion_verified"),
                len(data.get("events") or []),
                goal.get("revision"),
                (goal.get("verification") or {}).get("state"),
                st.get("status"),
            )
            if task.get("status") in TERMINAL and st.get("status") != "running":
                if sig == last_sig:
                    stable += 1
                    if stable >= 2:
                        return task, data
                else:
                    stable = 0
                last_sig = sig
            else:
                stable = 0
                last_sig = None
        time.sleep(0.8)
    raise RuntimeError(
        f"session {sid} did not reach terminal in {timeout}s; last task={last.get('task')} goal={last.get('goal')}"
    )


def wait_until(predicate, timeout: float, desc: str, interval: float = 0.5):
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


def read_proxy(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    entries: list[dict] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except Exception:
            continue
    return entries


def settle_proxy(log_path: Path, quiet: float = 1.0, timeout: float = 8.0) -> list[dict]:
    """代理在把上游响应完整回传给后端之后才追加日志；turn 返回与日志落行之间存在毫秒级竞态。
    读取前先等日志条数稳定 quiet 秒，避免把上一轮最后一次调用算进下一轮。"""
    deadline = time.time() + timeout
    last = read_proxy(log_path)
    while time.time() < deadline:
        time.sleep(quiet)
        cur = read_proxy(log_path)
        if len(cur) == len(last):
            return cur
        last = cur
    return last


# ——————————————————————————————— 进程管理 ———————————————————————————————


class Harness:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.logs = out / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.procs: list[tuple[str, subprocess.Popen]] = []
        self.proxy_log = out / "llm-proxy.jsonl"
        self.report: dict = {
            "out": str(out),
            "checks": [],
            "blocked": [],
            "scenarios": {},
            "shots": [],
            "console_errors": [],
        }
        self.failed = 0
        user_env = self._read_user_env()
        self.user_env = user_env
        self.upstream = user_env["UA_LLM_BASE_URL"]

    @staticmethod
    def _read_user_env() -> dict[str, str]:
        path = Path(os.environ.get("LOCALAPPDATA", "")) / "UniversalAgent" / ".env"
        values: dict[str, str] = {}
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
        """记录因后端能力缺失而无法在本阶段验收的子项（不计入前端失败数）。"""
        self.report["blocked"].append({"name": name, "detail": detail_text})
        print("BLOCKED " + name + (f" · {detail_text}" if detail_text else ""), flush=True)

    def make_ws(self, name: str, extra: dict[str, str]) -> Path:
        ws = (self.out / "ws" / name / "ws").resolve()
        if ws.exists() and (ws / ".ua").exists():
            raise RuntimeError(f"workspace {ws} 已被使用过；请换一个新的 --out 目录")
        ws.mkdir(parents=True, exist_ok=True)
        keep = [
            "UA_LLM_API_KEY",
            "UA_LLM_MODEL",
            "UA_LLM_PROVIDER",
            "UA_LLM_SESSION_HEADER",
            "UA_LLM_TIMEOUT",
            "UA_LLM_USAGE_SCHEMA",
            "UA_LLM_MAX_TOKENS",
            "UA_LLM_IMAGES",
        ]
        env = {k: self.user_env[k] for k in keep if k in self.user_env}
        env.update(
            {
                "UA_LLM_BASE_URL": f"http://127.0.0.1:{PROXY_PORT}/v1",
                "UA_WORKSPACES": str(ws),
                "UA_LLM_CONTEXT_WINDOW": "64000",
            }
        )
        env.update(extra)
        (ws / ".env").write_text(
            "\n".join(f"{k}={v}" for k, v in env.items()) + "\n", encoding="utf-8"
        )
        return ws

    def start_proxy(self) -> None:
        log = open(self.logs / "proxy.log", "w", encoding="utf-8")
        proc = subprocess.Popen(
            [
                PY,
                str(FE / "e2e" / "fe03_llm_proxy.py"),
                "--port",
                str(PROXY_PORT),
                "--upstream",
                self.upstream,
                "--log",
                str(self.proxy_log),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(ROOT),
            env=self.clean_env(),
        )
        self.procs.append(("proxy", proc))
        wait_until(lambda: self._port_open(PROXY_PORT), 15, "llm proxy")

    @staticmethod
    def _port_open(port: int) -> bool:
        import socket

        with socket.socket() as sock:
            sock.settimeout(0.5)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def start_backend(self, name: str, ws: Path, port: int) -> None:
        log_path = self.logs / f"{name}-backend.log"
        log = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(
            [
                PY,
                str(FE / "e2e" / "fe03_backend_launch.py"),
                "--src",
                SRC,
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
        self.procs.append((name, proc))
        wait_until(lambda: self._health(port), 40, f"backend {name} health")

    @staticmethod
    def _health(port: int) -> bool:
        try:
            status, _ = api(port, "/healthz", timeout=2)
            return status == 200
        except Exception:
            return False

    def stop_all(self) -> None:
        for name, proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=12)
                except Exception:
                    proc.kill()
            print(f"[stop] {name} exit={proc.poll()}", flush=True)
        self.procs.clear()


# ——————————————————————————————— 浏览器 ———————————————————————————————


class Browser:
    def __init__(self, harness: Harness, playwright) -> None:
        args = {"executable_path": CHROME} if CHROME and Path(CHROME).exists() else {}
        self.browser = playwright.chromium.launch(**args)
        self.harness = harness

    def page(self, width: int = 1440, height: int = 920):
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
        page.screenshot(path=str(path))
        self.harness.report["shots"].append(name)

    def close(self) -> None:
        self.browser.close()


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def goto_session(page, port: int, sid: str) -> None:
    page.goto(f"{base_url(port)}/?session={sid}", wait_until="load")
    page.wait_for_selector(".topbar", timeout=15000)
    page.wait_for_selector(".chat", timeout=15000)
    page.wait_for_timeout(600)


def fill_goal_editor(page, objective: str, path: str, max_rounds: str = "2") -> None:
    dialog = page.get_by_role("dialog", name="目标设置")
    dialog.wait_for(state="visible", timeout=10000)
    dialog.get_by_label("目标内容").fill(objective)
    dialog.get_by_label("轮次上限").fill(max_rounds)
    dialog.get_by_role("button", name="添加验收条件").click()
    dialog.get_by_label("验收条件 1 路径").fill(path)
    dialog.get_by_role("button", name="创建目标").click()
    dialog.wait_for(state="detached", timeout=15000)


def send_message(page, text: str) -> None:
    box = page.get_by_label("输入消息")
    box.fill(text)
    box.press("Enter")


def wait_turn_done(page, port: int, sid: str, turn: int, timeout: float = 120.0) -> dict:
    def done():
        data = detail(port, sid)
        events = data["events"]
        ended = any(
            e["type"] == "turn/end" and (e.get("data") or {}).get("turn") == turn for e in events
        )
        status = ok(port, f"/sessions/{sid}/status")
        if ended and status.get("status") != "running":
            return data
        return None

    data = wait_until(done, timeout, f"turn {turn} end", interval=1.0)
    page.wait_for_timeout(700)
    return data


# ——————————————————————————————— E2E-01 ———————————————————————————————


def e2e01(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-01 后台真实持续运行 =====", flush=True)
    port = PORTS["e2e01"]
    ws = h.make_ws(
        "e2e01",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "1",
            "UA_TASK_DRIVER_POLL_S": "0.5",
            "UA_APPROVAL_TIMEOUT": "15",
            "UA_TASK_DRIVER_MAX_CONCURRENT": "1",
            "UA_MAX_STEPS": "12",
        },
    )
    h.start_backend("e2e01", ws, port)
    scenario = h.report["scenarios"].setdefault("E2E-01", {})

    objective = (
        "第一步只调用一次 write_file 工具创建文件 out-e2e01.txt，内容为 done；"
        "创建之前不要调用 read_file、get_goal、shell 或任何其他工具。"
        '创建成功后调用 update_goal(action="complete") 声明完成，不要调用其他工具。'
    )
    # 真实模型有随机性：若它在创建文件之前先调 read_file（后端会判该轮有失败工具 → 核验未通过），
    # 换一个新会话重试（同一隔离工作区，目标互不共享）。最多 3 次，并在报告中记录重试次数。
    attempts: list[dict] = []
    chosen = None
    for attempt in range(1, 4):
        context, page, _errors = browser.page()
        sid = None
        closed_events = 0
        closed_snapshot = None
        try:
            page.goto(base_url(port) + "/", wait_until="load")
            page.wait_for_selector(".topbar", timeout=15000)
            page.get_by_role("button", name="新建会话").click()
            page.wait_for_selector(".goal--empty", timeout=10000)
            sid = page.evaluate("() => new URLSearchParams(window.location.search).get('session')")
            page.get_by_role("button", name="设定目标").click()
            fill_goal_editor(page, objective, "out-e2e01.txt")
            page.wait_for_selector(".goal--active", timeout=10000)
            if attempt == 1:
                browser.shot(page, "e2e01-01-before-close.png")
            before = detail(port, sid)
            closed_events = len(before["events"])
            closed_snapshot = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "events": closed_events,
                "task": before.get("task"),
                "goal_phase": (before.get("goal") or {}).get("phase"),
            }
        finally:
            context.close()  # 关闭浏览器：后端必须继续推进
        print(
            f"[e2e01] attempt={attempt} session={sid} closed at events={closed_events}", flush=True
        )
        try:
            task, after = wait_terminal(port, sid, timeout=220)
        except Exception as exc:
            attempts.append({"attempt": attempt, "session_id": sid, "error": str(exc)})
            print(f"[e2e01] attempt={attempt} wait failed: {exc}", flush=True)
            continue
        goal = after.get("goal") or {}
        verification = goal.get("verification") or {}
        verified = (
            task.get("status") == "complete"
            and verification.get("state") == "verified"
            and task.get("completion_verified") is True
        )
        attempts.append(
            {
                "attempt": attempt,
                "session_id": sid,
                "closed_events": closed_events,
                "task": task,
                "verification": verification,
                "events": len(after["events"]),
                "tools": [
                    {"name": t["name"], "code": t["code"]} for t in pair_tools(after["events"])
                ],
                "verified": verified,
            }
        )
        chosen = (sid, closed_events, closed_snapshot, task, after)
        if verified:
            break
    scenario["attempts"] = attempts
    if chosen is None:
        h.check("E2E-01 后端自主推进至完成", False, "三次尝试均未等到终态")
        return
    sid, closed_events, chosen_snapshot, task, after = chosen
    scenario["session_id"] = sid
    scenario["retries"] = len(attempts) - 1

    try:
        scenario["closed_at"] = chosen_snapshot or {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "events": closed_events,
            "task": None,
            "goal_phase": None,
        }
        scenario["backend_result"] = {
            "task": task,
            "goal": after.get("goal"),
            "events": len(after["events"]),
            "turns": [
                {
                    "turn": e["data"].get("turn"),
                    "trigger": e["data"].get("trigger"),
                    "permission": e["data"].get("permission"),
                }
                for e in after["events"]
                if e["type"] == "turn/start"
            ],
            "tools": [
                {"name": t["name"], "code": t["code"], "text": t["text"][:120]}
                for t in pair_tools(after["events"])
            ],
        }
        h.check(
            "E2E-01 关闭页面后后端继续推进（新增事件）",
            len(after["events"]) > closed_events,
            f"{closed_events} -> {len(after['events'])}",
        )
        turns = scenario["backend_result"]["turns"]
        h.check(
            "E2E-01 由后台任务驱动器续跑（turn/start trigger=driver）",
            any(t.get("trigger") == "driver" for t in turns),
            json.dumps(turns, ensure_ascii=False),
        )
        goal = after.get("goal") or {}
        verification = goal.get("verification") or {}
        h.check(
            "E2E-01 目标完成且程序核验通过",
            task.get("status") == "complete"
            and verification.get("state") == "verified"
            and task.get("completion_verified") is True,
            f"task={task} verification={verification} attempts={len(attempts)}",
        )
        h.check(
            "E2E-01 轮次计数准确（rounds_started=1）",
            goal.get("rounds_started") == 1,
            str(goal.get("rounds_started")),
        )
        evidence = verification.get("evidence") or []
        h.check(
            "E2E-01 核验证据包含验收条件",
            any("acceptance:file_exists:out-e2e01.txt" in item for item in evidence),
            str(evidence),
        )
        file_ok = (ws / "out-e2e01.txt").exists() and (ws / "out-e2e01.txt").read_text(
            encoding="utf-8"
        ).strip() == "done"
        h.check(
            "E2E-01 工作区文件真实落地（out-e2e01.txt=done）",
            file_ok,
            str(
                (ws / "out-e2e01.txt").read_text(encoding="utf-8")
                if (ws / "out-e2e01.txt").exists()
                else "missing"
            ),
        )
        calls = read_proxy(h.proxy_log)
        flash_calls = [
            c for c in calls if c.get("model") == MODEL_A and c.get("upstream_status") == 200
        ]
        h.check(
            "E2E-01 真实模型调用成功（proxy 200）",
            len(flash_calls) > 0,
            f"calls={len(flash_calls)} models={sorted({c.get('model') for c in calls})}",
        )
        scenario["proxy_calls"] = len(flash_calls)
    except Exception as exc:
        h.check("E2E-01 后端自主推进至完成", False, str(exc))
        return

    # —— 重开页面恢复：目标条 / 对话 / 检视面板 / 任务中心 ——
    context, page, errors2 = browser.page()
    try:
        goto_session(page, port, sid)
        page.wait_for_selector(".goal", timeout=10000)
        phase_text = page.locator(".goal__phase").inner_text()
        h.check(
            "E2E-01 重开页面目标条显示「已完成（已核验）」",
            phase_text == "已完成（已核验）",
            phase_text,
        )
        page.get_by_role("button", name="展开目标详情").click()
        goal_full = page.locator(".goal__full").inner_text()
        h.check(
            "E2E-01 目标详情包含 verified / 程序核验 / 证据 / 轮次",
            "verified" in goal_full
            and "程序核验" in goal_full
            and "acceptance:file_exists:out-e2e01.txt" in goal_full
            and "已续跑 1/2 轮" in goal_full,
            goal_full.replace("\n", " ")[:260],
        )
        # 回看历史时过程块默认折叠，先逐块展开，核对续跑注记与工具卡都还在。
        chat_toggles = page.locator(".chat .process__toggle", has_text="展开过程")
        for idx in range(chat_toggles.count()):
            chat_toggles.nth(idx).click()
            page.wait_for_timeout(200)
        chat_text = page.locator(".chat").inner_text()
        h.check(
            "E2E-01 历史对话保留后台续跑注记与工具卡",
            ("后台任务自动续跑" in chat_text or "后台任务续跑指令" in chat_text)
            and "write_file" in chat_text
            and "out-e2e01.txt" in chat_text,
            chat_text[:260].replace("\n", " "),
        )
        inspector_text = page.locator(".inspector").inner_text()
        h.check(
            "E2E-01 检视面板显示已验证与同一证据",
            "已完成（已核验）" in inspector_text
            and "verified" in inspector_text
            and "acceptance:file_exists:out-e2e01.txt" in inspector_text,
            inspector_text.replace("\n", " ")[:240],
        )
        browser.shot(page, "e2e01-02-reopened-chat.png")
        page.get_by_role("button", name="任务", exact=True).click()
        page.wait_for_selector(".taskdetail", timeout=15000)
        page.wait_for_timeout(1000)
        task_center = page.locator(".taskcenter, .tasks, main").first.inner_text()
        h.check(
            "E2E-01 任务中心卡片与详情显示已完成（已核验）",
            "已完成（已核验）" in task_center
            and "acceptance:file_exists:out-e2e01.txt" in task_center,
            task_center.replace("\n", " ")[:300],
        )
        browser.shot(page, "e2e01-03-task-center.png")
        h.check("E2E-01 页面无 console/page 错误", not errors2, "; ".join(errors2[:3]))
    except Exception as exc:
        h.check("E2E-01 重开页面恢复展示", False, str(exc))
    finally:
        context.close()


# ——————————————————————————————— E2E-02 ———————————————————————————————


def _pick_permission(page, label: str) -> None:
    radio = page.get_by_role("radio", name=label)
    if radio.get_attribute("aria-checked") != "true":
        radio.click()
        page.wait_for_timeout(200)


def _wait_dialog(page, timeout: float = 45.0):
    page.wait_for_selector(".dialog", timeout=int(timeout * 1000))
    return page.locator(".dialog")


def e2e02(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-02 实时审批与权限 =====", flush=True)
    port = PORTS["e2e02"]
    ws = h.make_ws(
        "e2e02",
        {
            "UA_PERMISSION": "ask",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "8",
            "UA_MAX_STEPS": "8",
        },
    )
    h.start_backend("e2e02", ws, port)
    scenario = h.report["scenarios"].setdefault("E2E-02", {})
    context, page, errors = browser.page()
    try:
        page.goto(base_url(port) + "/", wait_until="load")
        page.wait_for_selector(".topbar", timeout=15000)
        page.get_by_role("button", name="新建会话").click()
        page.wait_for_selector(".goal--empty", timeout=10000)
        sid = page.evaluate("() => new URLSearchParams(window.location.search).get('session')")
        scenario["session_id"] = sid
        _pick_permission(page, "询问")

        # (1) 允许 + 页面刷新后的待审批恢复
        prompt_allow = '请只调用一次 write_file 工具：path="allow-e2e02.txt"，content="allow"（相对工作区路径）。写入后立即停止并回复“已写入”。不要调用 shell、read_file 或其他工具。'
        send_message(page, prompt_allow)
        dialog = _wait_dialog(page)
        dialog_text = dialog.inner_text()
        h.check(
            "E2E-02 实时触发审批弹窗（询问档位 write_file）",
            "write_file" in dialog_text and "需要确认工具调用" in dialog_text,
            dialog_text.replace("\n", " ")[:160],
        )
        pending_shape = ok(port, f"/sessions/{sid}/approvals")
        scenario["approvals_payload_keys"] = (
            sorted(pending_shape[0].keys()) if pending_shape else []
        )
        h.check(
            "E2E-02 /approvals 路由不含 must_confirm（APPROVAL-META-01 仍缺）",
            bool(pending_shape) and "must_confirm" not in pending_shape[0],
            str(scenario["approvals_payload_keys"]),
        )
        browser.shot(page, "e2e02-01-approval-dialog.png")

        page.get_by_role("button", name="允许", exact=True).click()
        data = wait_turn_done(page, port, sid, 1)
        events = approvals_events(data["events"])
        tools = pair_tools(data["events"])
        wf = next((t for t in reversed(tools) if t["name"] == "write_file"), None)
        file_path = ws / "allow-e2e02.txt"
        h.check(
            "E2E-02 允许后真实执行并落盘",
            bool(wf)
            and wf["code"] is None
            and file_path.exists()
            and file_path.read_text(encoding="utf-8").strip() == "allow",
            f"tool={wf} file={file_path.exists()}",
        )
        h.check(
            "E2E-02 允许事件与后端裁决一致（approved=true）",
            any(d.get("approved") is True for d in events["decided"]),
            json.dumps(events["decided"], ensure_ascii=False),
        )
        page.wait_for_timeout(500)
        browser.shot(page, "e2e02-03-allowed.png")

        # (1b) 页面刷新后的待审批恢复探针。
        # 实测（FE-03）：后端 `/stream` 检测到断连后会 cancel 正在等待审批的 turn 并清空
        # broker 待审批列表，刷新后 `/approvals` 返回 []，因此该子项在当前后端 BLOCKED；
        # 这里同时验证前端不会在后端已无待审批时凭空显示弹窗。
        prompt_reload = '请只调用一次 write_file 工具：path="reload-e2e02.txt"，content="reload"（相对工作区路径）。写入后立即停止并回复“已写入”。不要调用 shell、read_file 或其他工具。'
        send_message(page, prompt_reload)
        _wait_dialog(page)
        pending_before = ok(port, f"/sessions/{sid}/approvals")
        browser.shot(page, "e2e02-02-pending-before-reload.png")
        page.reload(wait_until="load")
        page.wait_for_selector(".topbar", timeout=15000)
        page.wait_for_timeout(3500)
        pending_after = ok(port, f"/sessions/{sid}/approvals")
        dialog_after = page.locator(".dialog").count()
        d_after = detail(port, sid)
        scenario["reload_recovery"] = {
            "session_id": sid,
            "pending_before": len(pending_before),
            "pending_after": len(pending_after),
            "dialog_after_reload": dialog_after,
            "task_after": d_after.get("task"),
            "last_event": (d_after["events"][-1]["type"] if d_after.get("events") else None),
            "supported": bool(pending_after),
        }
        browser.shot(page, "e2e02-02b-after-reload.png")
        if pending_after:
            h.check(
                "E2E-02 页面刷新后待审批弹窗恢复",
                dialog_after > 0,
                f"pending_after={len(pending_after)} dialog={dialog_after}",
            )
        else:
            h.check(
                "E2E-02 刷新后前端不显示幽灵审批弹窗（与后端空待审批一致）",
                dialog_after == 0,
                f"pending_before={len(pending_before)} pending_after={len(pending_after)} dialog_after={dialog_after}",
            )
            h.blocked(
                "E2E-02 页面刷新后的待审批恢复",
                f"后端在 /stream 断连时取消 turn 并清空待审批：刷新前 {len(pending_before)} 条 → 刷新后 {len(pending_after)} 条；"
                "前端刷新后无待审批可恢复（需后端保留运行中的 turn 或提供待审批持久化/恢复接口）",
            )

        # 刷新探针所在的会话 turn 已被后端取消；另开新会话继续拒绝 / 超时 / 只读 / 收窄场景。
        page.goto(base_url(port) + "/", wait_until="load")
        page.wait_for_selector(".topbar", timeout=15000)
        page.get_by_role("button", name="新建会话").click()
        page.wait_for_selector(".goal--empty", timeout=10000)
        sid = page.evaluate("() => new URLSearchParams(window.location.search).get('session')")
        scenario["session_id_b"] = sid
        _pick_permission(page, "询问")

        # (2) 拒绝
        prompt_reject = '请只调用一次 write_file 工具：path="reject-e2e02.txt"，content="reject"（相对工作区路径）。写入后立即停止并回复“已写入”。不要调用 shell、read_file 或其他工具。'
        send_message(page, prompt_reject)
        dialog = _wait_dialog(page)
        browser.shot(page, "e2e02-04-reject-dialog.png")
        dialog.get_by_role("button", name="拒绝", exact=True).click()
        # 若模型重试再次弹窗，继续拒绝
        deadline = time.time() + 60
        while time.time() < deadline:
            page.wait_for_timeout(600)
            st = ok(port, f"/sessions/{sid}/status")
            if st.get("status") != "running":
                break
            if page.locator(".dialog").count() > 0:
                page.locator(".dialog").get_by_role("button", name="拒绝", exact=True).click()
        data = wait_turn_done(page, port, sid, 1)
        events = approvals_events(data["events"])
        tools = pair_tools(data["events"])
        rejects = [t for t in tools if t["name"] == "write_file" and t["code"] == "TOOL_DENIED"]
        h.check(
            "E2E-02 拒绝后工具被拒（TOOL_DENIED）且文件未创建",
            len(rejects) > 0 and not (ws / "reject-e2e02.txt").exists(),
            f"rejects={len(rejects)} file={(ws / 'reject-e2e02.txt').exists()}",
        )
        h.check(
            "E2E-02 拒绝事件与后端裁决一致（approved=false）",
            any(d.get("approved") is False for d in events["decided"]),
            json.dumps(events["decided"], ensure_ascii=False),
        )
        page.wait_for_timeout(500)
        browser.shot(page, "e2e02-05-rejected.png")

        # (3) 超时（不做任何点击，等待后端 8s 超时）
        prompt_timeout = '请只调用一次 write_file 工具：path="timeout-e2e02.txt"，content="timeout"（相对工作区路径）。写入后立即停止并回复“已写入”。不要调用 shell、read_file 或其他工具。'
        send_message(page, prompt_timeout)
        _wait_dialog(page)
        timed_out = wait_until(
            lambda: next(
                (
                    d
                    for d in approvals_events(detail(port, sid)["events"])["decided"]
                    if "timed out" in (d.get("note") or "")
                ),
                None,
            ),
            25,
            "approval timeout",
            interval=0.8,
        )
        h.check(
            "E2E-02 审批超时由后端裁决（note=timed out after 8.0s）",
            "timed out after 8.0s" in (timed_out.get("note") or ""),
            str(timed_out.get("note")),
        )
        # 等本轮结束（若模型重试再次弹窗则拒绝掉，不再制造第二个超时）
        deadline = time.time() + 70
        while time.time() < deadline:
            page.wait_for_timeout(600)
            st = ok(port, f"/sessions/{sid}/status")
            if st.get("status") != "running":
                break
            if page.locator(".dialog").count() > 0:
                page.locator(".dialog").get_by_role("button", name="拒绝", exact=True).click()
        data = wait_turn_done(page, port, sid, 2)
        events = approvals_events(data["events"])
        tools = pair_tools(data["events"])
        timeout_results = [
            t
            for t in tools
            if t["name"] == "write_file" and "timed out after 8.0s" in (t["text"] or "")
        ]
        h.check(
            "E2E-02 超时后工具被拒（approval for write_file timed out after 8.0s）且文件未创建",
            len(timeout_results) > 0
            and timeout_results[0]["code"] == "TOOL_DENIED"
            and not (ws / "timeout-e2e02.txt").exists(),
            f"results={len(timeout_results)} file={(ws / 'timeout-e2e02.txt').exists()}",
        )
        page.wait_for_timeout(800)
        # 折叠块收着一轮过程，先展开最后一轮，再核对「超时裁决」在页面上如实可见；
        # 同时看最后一条助手回答没有谎称已写入。
        toggles = page.locator(".chat .process__toggle", has_text="展开过程")
        if toggles.count() > 0:
            toggles.last.click()
            page.wait_for_timeout(600)
        chat_text = page.locator(".chat").inner_text()
        answer_texts = page.locator(".chat .msg:not(.msg--user)").all_inner_texts()
        last_answer = answer_texts[-1] if answer_texts else ""
        h.check(
            "E2E-02 前端如实展示超时裁决注记",
            "timed out after 8.0s" in chat_text
            and ("超时" in last_answer or "未获批准" in last_answer),
            f"expanded_has_note={'timed out after 8.0s' in chat_text} answer={last_answer[-120:].replace(chr(10), ' ')}",
        )
        browser.shot(page, "e2e02-06-timeout.png")

        # (4) 只读权限：写工具不弹审批直接拒绝
        asked_before_ro = len(approvals_events(detail(port, sid)["events"])["asked"])
        _pick_permission(page, "只读")
        prompt_ro = '请只调用一次 write_file 工具：path="readonly-e2e02.txt"，content="readonly"（相对工作区路径）。然后回复结果。'
        send_message(page, prompt_ro)
        data = wait_turn_done(page, port, sid, 3)
        tools = pair_tools(data["events"])
        events = approvals_events(data["events"])
        turn_starts = [e["data"] for e in data["events"] if e["type"] == "turn/start"]
        turn4 = next((t for t in turn_starts if t.get("turn") == 3), {})
        ro_denied = [
            t
            for t in tools
            if t["name"] == "write_file"
            and t["code"] == "TOOL_DENIED"
            and "mode=readonly blocks write tool" in (t["text"] or "")
        ]
        h.check(
            "E2E-02 只读档位：turn/start 记录 permission=readonly",
            turn4.get("permission") == "readonly",
            json.dumps(turn4, ensure_ascii=False),
        )
        h.check(
            "E2E-02 只读档位：写工具被策略拒绝且未产生新审批请求",
            len(ro_denied) > 0
            and not (ws / "readonly-e2e02.txt").exists()
            and len(events["asked"]) == asked_before_ro,
            f"denied={len(ro_denied)} asked_before={asked_before_ro} asked_after={len(events['asked'])}",
        )
        page.wait_for_timeout(400)
        browser.shot(page, "e2e02-07-readonly.png")

        # (5) 权限收窄：页面选全自动不能突破服务端询问档位（allow 被收窄为 ask）
        _pick_permission(page, "全自动")
        prompt_widen = '请只调用一次 write_file 工具：path="widen-e2e02.txt"，content="widen"（相对工作区路径）。写入后立即停止并回复“已写入”。不要调用 shell 或其他工具。'
        send_message(page, prompt_widen)
        dialog = _wait_dialog(page)
        dialog_text = dialog.inner_text()
        browser.shot(page, "e2e02-08-narrowed-dialog.png")
        dmid = detail(port, sid)
        ts = [e["data"] for e in dmid["events"] if e["type"] == "turn/start"]
        turn5 = next((t for t in ts if t.get("turn") == 4), {})
        h.check(
            "E2E-02 权限收窄：页面全自动 + 服务端 ask → 实际权限 ask 并触发审批",
            turn5.get("permission") == "ask" and "write_file" in dialog_text,
            f"turn5={turn5} dialog={dialog_text.replace(chr(10), ' ')[:120]}",
        )
        dialog.get_by_role("button", name="拒绝", exact=True).click()
        deadline = time.time() + 60
        while time.time() < deadline:
            page.wait_for_timeout(600)
            st = ok(port, f"/sessions/{sid}/status")
            if st.get("status") != "running":
                break
            if page.locator(".dialog").count() > 0:
                page.locator(".dialog").get_by_role("button", name="拒绝", exact=True).click()
        wait_turn_done(page, port, sid, 4)
        h.check("E2E-02 权限收窄：被拒后文件未创建", not (ws / "widen-e2e02.txt").exists())
        h.check("E2E-02 页面无 console/page 错误", not errors, "; ".join(errors[:3]))
    except Exception as exc:
        h.check("E2E-02 实时审批与权限流程", False, str(exc))
        scenario["error"] = str(exc)
    finally:
        context.close()

    # —— (6) 必须人工确认（后台无人值守守卫 must_confirm）：独立隔离后端 ——
    port_b = PORTS["e2e02b"]
    ws_b = h.make_ws(
        "e2e02b",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "1",
            "UA_TASK_DRIVER_POLL_S": "0.5",
            "UA_APPROVAL_TIMEOUT": "25",
            "UA_MAX_STEPS": "10",
        },
    )
    h.start_backend("e2e02b", ws_b, port_b)
    context, page, errors_b = browser.page()
    try:
        page.goto(base_url(port_b) + "/", wait_until="load")
        page.wait_for_selector(".topbar", timeout=15000)
        page.get_by_role("button", name="新建会话").click()
        page.wait_for_selector(".goal--empty", timeout=10000)
        sid_b = page.evaluate("() => new URLSearchParams(window.location.search).get('session')")
        scenario["must_confirm_session"] = sid_b
        _pick_permission(page, "全自动")
        objective = (
            "第一步只调用一次 shell 工具执行命令：echo fe03-bg-ok > bg-e2e02b.txt 。"
            "在此之前不要调用 read_file、list_dir、get_goal 或任何其他工具（文件还不存在，先读会失败）。"
            '命令成功后调用 update_goal(action="complete") 声明完成，不要做其他事情。'
        )
        page.get_by_role("button", name="设定目标").click()
        fill_goal_editor(page, objective, "bg-e2e02b.txt", max_rounds="2")

        # 驱动轮次在后台以 permission=allow 运行，但 shell(EXEC) 被后台守卫强制 ASK+must_confirm。
        dialog = _wait_dialog(page, timeout=40)
        dtext = dialog.inner_text()
        browser.shot(page, "e2e02-09-must-confirm.png")
        pending_now = ok(port_b, f"/sessions/{sid_b}/approvals")
        h.check(
            "E2E-02 后台守卫必须人工确认：不自动放行（仍弹审批框且原因为逐次确认）",
            dialog.is_visible() and "后台无人值守" in dtext and "逐次人工确认" in dtext,
            dtext.replace("\n", " ")[:160],
        )
        d_now = detail(port_b, sid_b)
        ev_now = approvals_events(d_now["events"])
        scenario["must_confirm_pending"] = {
            "detail_asked_count_while_pending": len(ev_now["asked"]),
            "approvals_payload_keys": sorted(pending_now[0].keys()) if pending_now else [],
            "dialog_shows_forced_note": "必须逐次确认" in dtext,
            "dialog_session_allow_buttons": dialog.get_by_role(
                "button", name="本会话全部允许"
            ).count(),
        }
        h.check(
            "E2E-02 全自动档位下必须确认项未被前端自动批准（decided 为空）",
            len(ev_now["asked"]) == 0 and len(ev_now["decided"]) == 0,
            f"decided={ev_now['decided']}",
        )
        h.check(
            "E2E-02 APPROVAL-META-01：/approvals 仍不含 must_confirm",
            bool(pending_now) and "must_confirm" not in pending_now[0],
            str(sorted(pending_now[0].keys()) if pending_now else []),
        )
        if not scenario["must_confirm_pending"]["dialog_shows_forced_note"]:
            h.blocked(
                "E2E-02 弹窗对 must_confirm 隐藏「本会话全部允许」并显示逐次确认说明",
                "进行中会话的 GET /sessions/{id} 读取磁盘日志（待审批期间 approval/asked 尚未落盘），"
                "/approvals 又不返回 must_confirm，前端在待审批瞬间拿不到该标记；"
                "安全底线仍成立：全自动档位不会自动批准（须 must_confirm===false 才自动批准），且后端对 must_confirm 不记忆本会话授权",
            )

        # 逐次人工允许（若模型重复调用 shell，继续逐次允许）
        allowed_clicks = 0
        deadline = time.time() + 120
        while time.time() < deadline:
            page.wait_for_timeout(700)
            d_now = detail(port_b, sid_b)
            task_now = d_now.get("task") or {}
            if task_now.get("status") in TERMINAL:
                break
            if page.locator(".dialog").count() > 0:
                if allowed_clicks < 3:
                    page.locator(".dialog").get_by_role("button", name="允许", exact=True).click()
                    allowed_clicks += 1
                    page.wait_for_timeout(500)
                else:
                    page.locator(".dialog").get_by_role("button", name="拒绝", exact=True).click()
        task_b, data_b = wait_terminal(port_b, sid_b, timeout=150)
        ev_b = approvals_events(data_b["events"])
        tools_b = pair_tools(data_b["events"])
        shell_tool = next((t for t in tools_b if t["name"] == "shell"), None)
        f_b = ws_b / "bg-e2e02b.txt"
        scenario["must_confirm_resolved"] = {
            "asked": ev_b["asked"],
            "decided": ev_b["decided"],
            "allowed_clicks": allowed_clicks,
            "shell_tools": [
                {"code": t["code"], "text": (t["text"] or "")[:120]}
                for t in tools_b
                if t["name"] == "shell"
            ],
        }
        asked_flagged = [
            a
            for a in ev_b["asked"]
            if a.get("must_confirm") is True and "后台无人值守" in (a.get("reason") or "")
        ]
        h.check(
            f"E2E-02 后端 approval/asked 落盘 must_confirm=true（三轮共 {len(ev_b['asked'])} 次询问）",
            len(asked_flagged) >= 1 and len(asked_flagged) == len(ev_b["asked"]),
            json.dumps(ev_b["asked"], ensure_ascii=False)[:220],
        )
        h.check(
            "E2E-02 逐次允许后 shell 真实执行并落盘",
            shell_tool is not None
            and shell_tool["code"] is None
            and f_b.exists()
            and "fe03-bg-ok" in f_b.read_text(encoding="utf-8", errors="replace"),
            f"shell={shell_tool} file={f_b.exists()}",
        )
        h.check(
            "E2E-02 后端裁决与前端展示一致（approved=true，must_confirm 逐次）",
            any(d.get("approved") is True for d in ev_b["decided"]),
            json.dumps(ev_b["decided"], ensure_ascii=False)[:200],
        )
        h.check(
            "E2E-02 后台任务最终完成并通过核验",
            task_b.get("status") == "complete"
            and (data_b.get("goal") or {}).get("verification", {}).get("state") == "verified",
            f"task={task_b}",
        )
        page.wait_for_timeout(800)
        browser.shot(page, "e2e02-10-must-confirm-resolved.png")
        h.check(
            "E2E-02 must_confirm 场景无 console/page 错误", not errors_b, "; ".join(errors_b[:3])
        )
    except Exception as exc:
        h.check("E2E-02 必须人工确认（must_confirm）流程", False, str(exc))
        scenario["error_must_confirm"] = str(exc)
    finally:
        context.close()


# ——————————————————————————————— E2E-03 ———————————————————————————————


def e2e03(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-03 真实任务完成核验 =====", flush=True)
    port = PORTS["e2e03"]
    ws = h.make_ws(
        "e2e03",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "1",
            "UA_TASK_DRIVER_POLL_S": "0.5",
            "UA_APPROVAL_TIMEOUT": "15",
            "UA_MAX_STEPS": "12",
        },
    )
    h.start_backend("e2e03", ws, port)
    scenario = h.report["scenarios"].setdefault("E2E-03", {})
    cases: dict[str, dict] = scenario.setdefault("cases", {})

    def snapshot(
        sid: str, task: dict, data: dict, conditions: list[dict], extra: dict | None = None
    ) -> dict:
        goal = data.get("goal") or {}
        verification = goal.get("verification") or {}
        snap = {
            "session_id": sid,
            "conditions": conditions,
            "task": task,
            "goal_id": goal.get("id"),
            "goal_phase": goal.get("phase"),
            "goal_revision": goal.get("revision"),
            "verification": verification,
            "acceptance": goal.get("acceptance"),
            "tools": [
                {"name": t["name"], "code": t["code"], "text": (t["text"] or "")[:120]}
                for t in pair_tools(data["events"])
            ],
        }
        if extra:
            snap.update(extra)
        return snap

    def run_pass_case(
        name: str,
        title: str,
        objective: str,
        conditions: list[dict],
        kind: str,
        file_path: str,
        expect_text: str,
    ) -> None:
        """带权威验收条件创建目标 → 模型真实写文件并声明完成 → 后台驱动器程序核验通过。最多 2 次尝试。"""
        last: dict = {}
        for attempt in range(1, 3):
            try:
                sid = create_session(port, title)
                create_goal(
                    port, sid, objective, conditions, max_rounds=2, note=f"FE-03 E2E-03 {name}"
                )
                task, data = wait_terminal(port, sid, timeout=220)
                file = ws / file_path
                content = (
                    file.read_text(encoding="utf-8", errors="replace") if file.exists() else None
                )
                last = snapshot(
                    sid,
                    task,
                    data,
                    conditions,
                    {
                        "title": title,
                        "attempt": attempt,
                        "file_exists": file.exists(),
                        "file_content": content,
                    },
                )
                cases[name] = last
                if (
                    task.get("status") == "complete"
                    and task.get("completion_verified") is True
                    and content is not None
                    and expect_text in content
                ):
                    break
            except Exception as exc:
                last = {"error": str(exc), "attempt": attempt}
                cases[name] = last
        verification = last.get("verification") or {}
        task_last = last.get("task") or {}
        h.check(
            f"E2E-03 [{name}] 任务状态=complete",
            task_last.get("status") == "complete",
            f"task={task_last} attempt={last.get('attempt')}",
        )
        h.check(
            f"E2E-03 [{name}] completion_verified=True",
            task_last.get("completion_verified") is True,
            str(task_last.get("completion_verified")),
        )
        evidence = verification.get("evidence") or []
        h.check(
            f"E2E-03 [{name}] 核验 verified + 程序来源 + 证据标签",
            verification.get("state") == "verified"
            and verification.get("source") == "program"
            and any(f"acceptance:{kind}:{file_path}" in item for item in evidence),
            json.dumps(verification, ensure_ascii=False)[:220],
        )
        h.check(
            f"E2E-03 [{name}] 工作区文件满足验收条件",
            bool(last.get("file_exists")) and expect_text in (last.get("file_content") or ""),
            f"file={file_path} content={last.get('file_content')!r}",
        )

    def run_amend_fail_case(
        name: str,
        title: str,
        objective: str,
        condition: dict,
        file_path: str,
        expect_content: str,
        expect_reason: str,
    ) -> None:
        """模型真实写文件并声明完成（创建目标时不带验收条件，避免模型因"目标与条件矛盾"而拒绝执行）
        → 用户经官方接口 `POST /sessions/{id}/goal/acceptance` 补设权威验收条件（CAS + 作废旧核验）
        → 后端按工作区真实文件重新核验，判为未通过并给出具体原因。
        """
        last: dict = {}
        for attempt in range(1, 3):
            try:
                sid = create_session(port, title)
                create_goal(port, sid, objective, [], max_rounds=2, note=f"FE-03 E2E-03 {name}")
                task0, d0 = wait_terminal(port, sid, timeout=220)
                g0 = d0.get("goal") or {}
                file = ws / file_path
                content = (
                    file.read_text(encoding="utf-8", errors="replace") if file.exists() else None
                )
                if g0.get("phase") != "complete" or content is None:
                    last = snapshot(
                        sid,
                        task0,
                        d0,
                        [],
                        {
                            "title": title,
                            "attempt": attempt,
                            "error": f"模型未按预期完成并创建文件（phase={g0.get('phase')}, file={content!r}）",
                            "file_exists": file.exists(),
                            "file_content": content,
                        },
                    )
                    cases[name] = last
                    continue
                amended = ok(
                    port,
                    f"/sessions/{sid}/goal/acceptance",
                    "POST",
                    {
                        "goal_id": g0.get("id"),
                        "revision": g0.get("revision"),
                        "conditions": [condition],
                        "source": "user:api",
                        "note": f"FE-03 E2E-03 {name}：补设权威验收条件",
                    },
                )["goal"]
                data = wait_until(
                    lambda sid=sid: (
                        lambda dd: (
                            dd if (dd.get("task") or {}).get("status") == "unverified" else None
                        )
                    )(detail(port, sid)),
                    20,
                    f"{name} unverified",
                    interval=0.5,
                )
                task = data.get("task") or {}
                goal = data.get("goal") or {}
                verification = goal.get("verification") or {}
                reason = task.get("reason") or ""
                last = snapshot(
                    sid,
                    task,
                    data,
                    [condition],
                    {
                        "title": title,
                        "attempt": attempt,
                        "amended_from_revision": g0.get("revision"),
                        "amended_revision": amended.get("revision"),
                        "amended_verification": amended.get("verification"),
                        "file_exists": file.exists(),
                        "file_content": content,
                        "reason": reason,
                    },
                )
                cases[name] = last
                if expect_reason in reason:
                    break
            except Exception as exc:
                last = {"error": str(exc), "attempt": attempt}
                cases[name] = last
        task_last = last.get("task") or {}
        verification = last.get("verification") or {}
        reason = task_last.get("reason") or ""
        h.check(
            f"E2E-03 [{name}] 模型真实写文件并声明完成（phase=complete）",
            last.get("goal_phase") == "complete"
            and expect_content in (last.get("file_content") or ""),
            f"phase={last.get('goal_phase')} content={last.get('file_content')!r} tools={[t['name'] for t in last.get('tools', [])]}",
        )
        h.check(
            f"E2E-03 [{name}] 补设验收条件后未通过核验（task.status=unverified, completion_verified=False）",
            task_last.get("status") == "unverified"
            and task_last.get("completion_verified") is False,
            f"task={task_last}",
        )
        h.check(
            f"E2E-03 [{name}] 失败原因准确：{expect_reason}",
            expect_reason in reason and "验收条件" in reason,
            f"reason={reason}",
        )
        h.check(
            f"E2E-03 [{name}] 目标核验未被程序写伪为 verified（goal.verification 为空，结论来自实时投影）",
            last.get("goal_phase") == "complete" and verification.get("state") != "verified",
            json.dumps(verification, ensure_ascii=False)[:140],
        )
        h.check(
            f"E2E-03 [{name}] 补设验收条件走 CAS 版本递增（revision +1）",
            isinstance(last.get("amended_revision"), int)
            and last.get("amended_revision") == (last.get("amended_from_revision") or 0) + 1,
            f"from={last.get('amended_from_revision')} to={last.get('amended_revision')}",
        )

    # —— 1) 程序核验通过：FILE_EXISTS / FILE_EQUALS / FILE_CONTAINS ——
    run_pass_case(
        "FILE_EXISTS_pass",
        "E2E-03 FILE_EXISTS 通过",
        "请先调用 get_goal 读取当前目标 revision；然后只调用一次 write_file 工具创建 e2e03-exists-ok.txt，内容为 ok；"
        '不要调用 shell。完成后调用 update_goal(action="complete", revision=上一步读到的 revision) 声明完成。',
        [{"kind": "file_exists", "path": "e2e03-exists-ok.txt"}],
        "file_exists",
        "e2e03-exists-ok.txt",
        "ok",
    )
    run_pass_case(
        "FILE_EQUALS_pass",
        "E2E-03 FILE_EQUALS 通过",
        "请先调用 get_goal 读取当前目标 revision；然后只调用一次 write_file 工具创建 e2e03-eq-ok.txt，内容严格为 exact-value（不要额外换行或空格）；"
        '不要调用 shell。完成后调用 update_goal(action="complete", revision=上一步读到的 revision) 声明完成。',
        [{"kind": "file_equals", "path": "e2e03-eq-ok.txt", "value": "exact-value"}],
        "file_equals",
        "e2e03-eq-ok.txt",
        "exact-value",
    )
    run_pass_case(
        "FILE_CONTAINS_pass",
        "E2E-03 FILE_CONTAINS 通过",
        "请先调用 get_goal 读取当前目标 revision；然后只调用一次 write_file 工具创建 e2e03-contains-ok.txt，内容严格为 prefix target suffix；"
        '不要调用 shell。完成后调用 update_goal(action="complete", revision=上一步读到的 revision) 声明完成。',
        [{"kind": "file_contains", "path": "e2e03-contains-ok.txt", "value": "target"}],
        "file_contains",
        "e2e03-contains-ok.txt",
        "target",
    )

    # —— 2) 未通过核验：文件缺失 / 内容错误 / 缺少关键字 / 模型错误声明完成 ——
    run_amend_fail_case(
        "FILE_EXISTS_missing",
        "E2E-03 FILE_EXISTS 缺失",
        "请只调用一次 write_file 工具创建 e2e03-other.txt，内容为 ok；不要创建其他文件。"
        '写完后立即调用 update_goal(action="complete") 声明完成，不要调用 shell、read_file 或其他工具。',
        {"kind": "file_exists", "path": "e2e03-missing.txt"},
        "e2e03-other.txt",
        "ok",
        "文件不存在：e2e03-missing.txt",
    )
    run_amend_fail_case(
        "FILE_EQUALS_wrong",
        "E2E-03 FILE_EQUALS 内容错误",
        "请只调用一次 write_file 工具创建 e2e03-eq-wrong.txt，内容严格为 wrong-value；"
        '写完后立即调用 update_goal(action="complete") 声明完成，不要调用 shell、read_file 或其他工具。',
        {"kind": "file_equals", "path": "e2e03-eq-wrong.txt", "value": "expected-value"},
        "e2e03-eq-wrong.txt",
        "wrong-value",
        "的内容与验收条件不一致",
    )
    run_amend_fail_case(
        "FILE_CONTAINS_missing",
        "E2E-03 FILE_CONTAINS 缺失",
        "请只调用一次 write_file 工具创建 e2e03-contains-wrong.txt，内容严格为 no keyword here；"
        '写完后立即调用 update_goal(action="complete") 声明完成，不要调用 shell、read_file 或其他工具。',
        {"kind": "file_contains", "path": "e2e03-contains-wrong.txt", "value": "target"},
        "e2e03-contains-wrong.txt",
        "no keyword here",
        "未包含验收条件要求的内容",
    )
    run_amend_fail_case(
        "MODEL_FALSE_CLAIM",
        "E2E-03 模型错误声明完成",
        "请只调用一次 write_file 工具创建 e2e03-false-claim.txt，内容为 claim done；"
        '然后在回复中明确声称“全部要求已完成”，并调用 update_goal(action="complete") 声明完成；不要调用 shell、read_file 或其他工具。',
        {"kind": "file_equals", "path": "e2e03-false-claim.txt", "value": "real-done"},
        "e2e03-false-claim.txt",
        "claim done",
        "的内容与验收条件不一致",
    )

    # —— 3) revision / goal_id 冲突（真实 409；目标已完成但未通过核验） ——
    wrong_case = cases.get("FILE_EQUALS_wrong") or {}
    conflict_sid = wrong_case.get("session_id")
    if conflict_sid:
        d = detail(port, conflict_sid)
        g = d.get("goal") or {}
        rev = g.get("revision")
        s_bad_rev, b_bad_rev = api(
            port,
            f"/sessions/{conflict_sid}/goal/confirm",
            "POST",
            {
                "goal_id": g.get("id"),
                "revision": (rev or 0) + 5,
                "note": "bad rev",
            },
        )
        s_bad_id, b_bad_id = api(
            port,
            f"/sessions/{conflict_sid}/goal/confirm",
            "POST",
            {
                "goal_id": "g999",
                "revision": rev,
                "note": "bad id",
            },
        )
        d_after = detail(port, conflict_sid)
        scenario["conflict"] = {
            "session_id": conflict_sid,
            "goal_id": g.get("id"),
            "revision": rev,
            "bad_revision": [s_bad_rev, b_bad_rev],
            "bad_goal_id": [s_bad_id, b_bad_id],
            "task_after": d_after.get("task"),
            "goal_revision_after": (d_after.get("goal") or {}).get("revision"),
        }
        h.check(
            "E2E-03 revision 冲突返回 409 GOAL_REVISION_MISMATCH 且状态未变",
            s_bad_rev == 409
            and (b_bad_rev.get("detail") or {}).get("code") == "GOAL_REVISION_MISMATCH"
            and (d_after.get("goal") or {}).get("revision") == rev
            and (d_after.get("task") or {}).get("status") == "unverified",
            json.dumps(b_bad_rev, ensure_ascii=False)[:220],
        )
        h.check(
            "E2E-03 goal_id 冲突返回 409 GOAL_ID_MISMATCH 且状态未变",
            s_bad_id == 409
            and (b_bad_id.get("detail") or {}).get("code") == "GOAL_ID_MISMATCH"
            and (d_after.get("goal") or {}).get("revision") == rev
            and (d_after.get("task") or {}).get("status") == "unverified",
            json.dumps(b_bad_id, ensure_ascii=False)[:220],
        )

    # —— 4) UI 一致性：程序核验通过（FILE_CONTAINS_pass） ——
    pass_case = cases.get("FILE_CONTAINS_pass") or {}
    if pass_case.get("session_id"):
        sid = pass_case["session_id"]
        context, page, errors = browser.page()
        try:
            goto_session(page, port, sid)
            page.wait_for_selector(".goal", timeout=10000)
            phase_text = page.locator(".goal__phase").inner_text()
            h.check(
                "E2E-03 程序核验通过：GoalBar 显示已完成（已核验）",
                phase_text == "已完成（已核验）",
                phase_text,
            )
            page.get_by_role("button", name="展开目标详情").click()
            gf = page.locator(".goal__full").inner_text()
            h.check(
                "E2E-03 程序核验通过：GoalBar 含 verified/程序核验/证据/原因",
                "verified" in gf
                and "程序核验" in gf
                and "acceptance:file_contains:e2e03-contains-ok.txt" in gf
                and "声明完成" in gf,
                gf.replace("\n", " ")[:260],
            )
            insp = page.locator(".inspector").inner_text()
            h.check(
                "E2E-03 程序核验通过：检视面板结论与证据同源",
                "已完成（已核验）" in insp
                and "verified" in insp
                and "acceptance:file_contains:e2e03-contains-ok.txt" in insp,
                insp.replace("\n", " ")[:260],
            )
            browser.shot(page, "e2e03-01-verified-chat-inspector.png")
            page.get_by_role("button", name="任务", exact=True).click()
            page.wait_for_selector(".taskcard", timeout=15000)
            page.locator(".taskcard", has_text=sid).click()
            page.wait_for_selector(".taskdetail", timeout=10000)
            page.wait_for_timeout(800)
            detail_text = page.locator(".taskdetail").inner_text()
            h.check(
                "E2E-03 程序核验通过：任务中心详情与 GoalBar/检视面板一致",
                "已完成（已核验）" in detail_text
                and "verified" in detail_text
                and "acceptance:file_contains:e2e03-contains-ok.txt" in detail_text,
                detail_text.replace("\n", " ")[:300],
            )
            browser.shot(page, "e2e03-02-verified-task-center.png")
            h.check("E2E-03 程序核验通过：页面无 console 错误", not errors, "; ".join(errors[:3]))
        except Exception as exc:
            h.check("E2E-03 程序核验通过 UI 一致性", False, str(exc))
        finally:
            context.close()

    # —— 5) UI 一致性：未通过核验（FILE_EXISTS_missing）+ 人工确认 ——
    missing_case = cases.get("FILE_EXISTS_missing") or {}
    if missing_case.get("session_id"):
        sid = missing_case["session_id"]
        context, page, errors = browser.page()
        try:
            goto_session(page, port, sid)
            page.wait_for_selector(".goal", timeout=10000)
            phase_text = page.locator(".goal__phase").inner_text()
            h.check(
                "E2E-03 未通过核验：GoalBar 显示已声明完成（未通过核验），不显示已完成（已核验）",
                phase_text == "已声明完成（未通过核验）"
                and "已完成（已核验）" not in page.locator(".goal").inner_text(),
                phase_text,
            )
            page.get_by_role("button", name="展开目标详情").click()
            gf = page.locator(".goal__full").inner_text()
            h.check(
                "E2E-03 未通过核验：GoalBar 详情显示 unverified/程序核验/具体原因",
                "unverified" in gf and "程序核验" in gf and "文件不存在：e2e03-missing.txt" in gf,
                gf.replace("\n", " ")[:260],
            )
            insp = page.locator(".inspector").inner_text()
            h.check(
                "E2E-03 未通过核验：检视面板显示 unverified 与同一原因，且无已完成（已核验）",
                "unverified" in insp
                and "文件不存在：e2e03-missing.txt" in insp
                and "已完成（已核验）" not in insp,
                insp.replace("\n", " ")[:260],
            )
            browser.shot(page, "e2e03-03-unverified-chat-inspector.png")

            page.get_by_role("button", name="任务", exact=True).click()
            page.wait_for_selector(".taskcard", timeout=15000)
            page.locator(".taskcard", has_text=sid).click()
            page.wait_for_selector(".taskdetail", timeout=10000)
            page.wait_for_timeout(800)
            card_text = page.locator(".taskcard.is-on").inner_text()
            detail_text = page.locator(".taskdetail").inner_text()
            h.check(
                "E2E-03 未通过核验：任务中心卡片与详情均显示待核验/unverified 与同一原因",
                "待核验" in card_text
                and "文件不存在：e2e03-missing.txt" in card_text
                and "待核验" in detail_text
                and "unverified" in detail_text
                and "文件不存在：e2e03-missing.txt" in detail_text
                and "已完成（已核验）" not in detail_text,
                f"card={card_text.replace(chr(10), ' ')[:120]} | detail={detail_text.replace(chr(10), ' ')[:200]}",
            )

            # 人工确认（UI 真实点击）：带当前 revision
            page.get_by_label("人工确认备注").fill("FE-03 E2E-03 人工确认完成")
            page.get_by_role("button", name="确认已完成").click()
            d_conf = wait_until(
                lambda: (
                    lambda dd: (
                        dd
                        if (dd.get("goal") or {}).get("verification", {}).get("state") == "verified"
                        else None
                    )
                )(detail(port, sid)),
                20,
                "manual confirm",
                interval=0.8,
            )
            g = d_conf["goal"]
            v = g["verification"]
            scenario["manual_confirm"] = {"session_id": sid, "goal": g}
            h.check(
                "E2E-03 人工确认成功：verified + manual + manual_confirmation 证据 + 审计锚点",
                v.get("state") == "verified"
                and v.get("source") == "manual"
                and "manual_confirmation" in (v.get("evidence") or [])
                and v.get("confirmed_goal_id") == g.get("id")
                and v.get("confirmed_revision") == g.get("revision") - 1,
                json.dumps(v, ensure_ascii=False)[:260],
            )
            page.wait_for_timeout(1200)
            detail2 = page.locator(".taskdetail").inner_text()
            h.check(
                "E2E-03 人工确认后任务中心详情立即显示已完成（已核验）/人工确认/证据",
                "已完成（已核验）" in detail2
                and "manual" in detail2
                and "人工确认" in detail2
                and "manual_confirmation" in detail2,
                detail2.replace("\n", " ")[:300],
            )
            browser.shot(page, "e2e03-04-manual-confirmed-task-center.png")

            # 已核验后再次确认 → 409 GOAL_ALREADY_VERIFIED
            s_dup, b_dup = api(
                port,
                f"/sessions/{sid}/goal/confirm",
                "POST",
                {
                    "goal_id": g.get("id"),
                    "revision": g.get("revision"),
                    "note": "dup",
                },
            )
            h.check(
                "E2E-03 已核验后再次确认返回 409 GOAL_ALREADY_VERIFIED",
                s_dup == 409 and (b_dup.get("detail") or {}).get("code") == "GOAL_ALREADY_VERIFIED",
                json.dumps(b_dup, ensure_ascii=False)[:200],
            )

            # 回到对话：GoalBar 与检视面板与任务中心一致（人工确认）
            goto_session(page, port, sid)
            page.wait_for_selector(".goal", timeout=10000)
            phase2 = page.locator(".goal__phase").inner_text()
            page.get_by_role("button", name="展开目标详情").click()
            gf2 = page.locator(".goal__full").inner_text()
            insp2 = page.locator(".inspector").inner_text()
            h.check(
                "E2E-03 人工确认后 GoalBar 显示已完成（已核验）/人工确认/证据",
                phase2 == "已完成（已核验）"
                and "verified" in gf2
                and "人工确认" in gf2
                and "manual_confirmation" in gf2,
                f"{phase2} | {gf2.replace(chr(10), ' ')[:200]}",
            )
            h.check(
                "E2E-03 人工确认后检视面板与 GoalBar 一致",
                "已完成（已核验）" in insp2
                and "manual_confirmation" in insp2
                and "人工确认" in insp2,
                insp2.replace("\n", " ")[:200],
            )
            browser.shot(page, "e2e03-05-manual-confirmed-chat.png")
            h.check(
                "E2E-03 未通过核验/人工确认场景无 console 错误", not errors, "; ".join(errors[:3])
            )
        except Exception as exc:
            h.check("E2E-03 未通过核验与人工确认 UI 一致性", False, str(exc))
        finally:
            context.close()

    # 历史会话重读一致：再拉一次后端详情，确认落盘与之前一致
    if pass_case.get("session_id"):
        d2 = detail(port, pass_case["session_id"])
        h.check(
            "E2E-03 历史会话重读一致：verified 目标与任务投影保持一致",
            (d2.get("goal") or {}).get("verification", {}).get("state") == "verified"
            and (d2.get("task") or {}).get("status") == "complete",
            json.dumps(
                {
                    "verification": (d2.get("goal") or {}).get("verification", {}).get("state"),
                    "task": d2.get("task"),
                },
                ensure_ascii=False,
            ),
        )


# ——————————————————————————————— E2E-04 ———————————————————————————————


def e2e04(h: Harness, browser: Browser) -> None:
    print("\n===== E2E-04 真实模型切换与任务连续性 =====", flush=True)
    port = PORTS["e2e04"]
    ws = h.make_ws(
        "e2e04",
        {
            "UA_PERMISSION": "allow",
            "UA_TASK_DRIVER": "0",
            "UA_APPROVAL_TIMEOUT": "15",
            "UA_MAX_STEPS": "12",
            "UA_LLM_MODEL": MODEL_A,
        },
    )
    h.start_backend("e2e04", ws, port)
    scenario = h.report["scenarios"].setdefault("E2E-04", {})
    proxy_pos = len(read_proxy(h.proxy_log))
    try:
        settings_a = ok(port, "/settings")
        h.check(
            "E2E-04 初始模型为 A", settings_a.get("model") == MODEL_A, str(settings_a.get("model"))
        )
        sid = create_session(port, "E2E-04 真实模型切换")
        goal = create_goal(
            port,
            sid,
            "模型切换连续性验证：先创建 first.txt，再创建 second.txt",
            [{"kind": "file_exists", "path": "second.txt"}],
            max_rounds=3,
            note="FE-03 E2E-04",
        )["goal"]
        goal_id = goal["id"]
        scenario.update(
            {"session_id": sid, "goal_id": goal_id, "model_a": MODEL_A, "model_b": MODEL_B}
        )

        # Turn 1 @ Model A
        prompt1 = (
            '请严格按顺序执行：1) 调用 todo_write 写入两项计划：["创建 first.txt", "创建 second.txt"]，第一项 in_progress、第二项 pending；'
            "2) 调用 write_file 在工作区创建 first.txt，内容为 alpha。本轮只做第 1 项，不要创建 second.txt，完成后简短回复。不要调用 shell。"
        )
        ok(
            port,
            f"/sessions/{sid}/messages",
            "POST",
            {"text": prompt1, "permission": "allow", "max_steps": 12},
            timeout=180,
        )
        d1 = detail(port, sid)
        calls_after_1 = settle_proxy(h.proxy_log)[proxy_pos:]
        turn1_models = sorted(
            {c.get("model") for c in calls_after_1 if c.get("upstream_status") == 200}
        )
        h.check(
            "E2E-04 第 1 轮发生真实模型 A 调用",
            len(calls_after_1) > 0 and turn1_models == [MODEL_A],
            f"calls={len(calls_after_1)} models={turn1_models}",
        )
        h.check(
            "E2E-04 第 1 轮工具成功（first.txt=alpha）",
            (ws / "first.txt").exists()
            and (ws / "first.txt").read_text(encoding="utf-8").strip() == "alpha",
            (ws / "first.txt").read_text(encoding="utf-8")
            if (ws / "first.txt").exists()
            else "missing",
        )
        todos1 = d1.get("todos") or []
        h.check(
            "E2E-04 第 1 轮后 Todo 已落盘（≥2 项）",
            len(todos1) >= 2,
            json.dumps(todos1, ensure_ascii=False),
        )
        events1 = len(d1["events"])
        rev1 = (d1.get("goal") or {}).get("revision")
        scenario["after_turn1"] = {
            "events": events1,
            "revision": rev1,
            "todos": len(todos1),
            "models": turn1_models,
            "calls": len(calls_after_1),
        }

        # 切换模型 A → B（真实 PATCH /settings + reload_llm）
        switched = ok(port, "/settings", "PATCH", {"model": MODEL_B})
        h.check(
            "E2E-04 PATCH /settings 切换模型到 B",
            switched.get("model") == MODEL_B,
            str(switched.get("model")),
        )
        settings_b = ok(port, "/settings")
        h.check(
            "E2E-04 GET /settings 持久化为 B",
            settings_b.get("model") == MODEL_B,
            str(settings_b.get("model")),
        )
        proxy_pos_b = len(settle_proxy(h.proxy_log))

        # Turn 2 @ Model B：继续同一目标，沿用上下文与工具
        prompt2 = (
            "继续第 2 项：1) 调用 read_file 读取 first.txt 确认内容；2) 调用 write_file 在工作区创建 second.txt，内容为 beta；"
            '3) 调用 get_goal 读取 revision，再调用 update_goal(action="complete", revision=读到的值) 声明完成；4) 把 todo 第二项标为 completed。不要调用 shell。'
        )
        ok(
            port,
            f"/sessions/{sid}/messages",
            "POST",
            {"text": prompt2, "permission": "allow", "max_steps": 14},
            timeout=180,
        )
        task2, d2 = wait_terminal(port, sid, timeout=60)
        calls_after_2 = settle_proxy(h.proxy_log)[proxy_pos_b:]
        turn2_models = sorted(
            {c.get("model") for c in calls_after_2 if c.get("upstream_status") == 200}
        )
        h.check(
            "E2E-04 切换后第 2 轮真实调用模型 B（proxy 记录全部为 B 且 200）",
            len(calls_after_2) > 0
            and turn2_models == [MODEL_B]
            and all(c.get("upstream_status") == 200 for c in calls_after_2),
            f"calls={len(calls_after_2)} statuses={[c.get('upstream_status') for c in calls_after_2]} models={turn2_models}",
        )

        goal2 = d2.get("goal") or {}
        events2 = d2["events"]
        turns = [e["data"].get("turn") for e in events2 if e["type"] == "turn/start"]
        tools2 = pair_tools(events2)
        h.check(
            "E2E-04 session_id 连续（同一会话）",
            d2["meta"]["session_id"] == sid,
            d2["meta"]["session_id"],
        )
        h.check(
            "E2E-04 goal_id 连续（同一目标）",
            goal2.get("id") == goal_id and goal2.get("phase") == "complete",
            f"id={goal2.get('id')} phase={goal2.get('phase')}",
        )
        h.check(
            "E2E-04 轮次与事件日志连续（2 个 turn，seq 连续无重置）",
            turns == [1, 2]
            and len(events2) > events1
            and [e["seq"] for e in events2] == list(range(len(events2))),
            f"turns={turns} events={len(events2)}",
        )
        h.check(
            "E2E-04 Todo 保留（第 2 轮结束时仍有 ≥2 项且已完成）",
            len(d2.get("todos") or []) >= 2
            and all(t.get("status") == "completed" for t in (d2.get("todos") or [])[:2]),
            json.dumps(d2.get("todos"), ensure_ascii=False),
        )
        history_ok = (
            any(e["type"] == "user/message" for e in events2)
            and sum(1 for e in events2 if e["type"] == "assistant/message") >= 2
        )
        h.check(
            "E2E-04 历史消息保留（两轮 user/assistant 都在）",
            history_ok,
            f"assistant={sum(1 for e in events2 if e['type'] == 'assistant/message')}",
        )
        tool_names_turn2 = [
            t["name"]
            for t in tools2
            if t["name"] in {"read_file", "write_file", "update_goal", "todo_write", "get_goal"}
        ]
        read_ok = any(
            t["name"] == "read_file" and t["code"] is None and "alpha" in (t["text"] or "")
            for t in tools2
        )
        second_ok = (
            (ws / "second.txt").exists()
            and (ws / "second.txt").read_text(encoding="utf-8").strip() == "beta"
            and any(t["name"] == "write_file" and t["code"] is None for t in tools2)
        )
        h.check(
            "E2E-04 上下文可继续使用（第 2 轮 read_file 读回第 1 轮写入的 alpha）",
            read_ok,
            str([t for t in tools2 if t["name"] == "read_file"][-1:])[:200],
        )
        ver_state = (goal2.get("verification") or {}).get("state")
        second_content = (
            (ws / "second.txt").read_text(encoding="utf-8").strip()
            if (ws / "second.txt").exists()
            else None
        )
        h.check(
            "E2E-04 工具可继续调用且目标推进到完成（second.txt=beta）",
            second_ok,
            f"tools={tool_names_turn2} second={second_content!r}",
        )
        # 前台轮次（driver=0）里后端 GET /sessions/{id} 会实时核验并在 task 投影返回
        # completion_verified=true，但不会落盘 goal/change verify（goal.verification 仍为
        # declared）——前端三处统一用 task 投影展示「已完成（已核验）」并注明来自实时核验。
        h.check(
            "E2E-04 任务投影实时核验通过（task.complete + completion_verified=true）",
            task2.get("status") == "complete" and task2.get("completion_verified") is True,
            f"task={task2} goal.verification={ver_state}",
        )
        scenario["after_turn2"] = {
            "events": len(events2),
            "revision": goal2.get("revision"),
            "task": task2,
            "verification": goal2.get("verification"),
            "verification_state": ver_state,
            "todos": d2.get("todos"),
            "models": turn2_models,
            "proxy_calls_turn2": len(calls_after_2),
            "tools": tool_names_turn2,
        }

        # UI 重开确认：两轮历史 + Todo + 已完成（已核验）
        context, page, errors = browser.page()
        try:
            goto_session(page, port, sid)
            page.wait_for_selector(".goal", timeout=10000)
            phase = page.locator(".goal__phase").inner_text()
            chat_text = page.locator(".chat").inner_text()
            body = page.locator("body").inner_text()
            h.check(
                "E2E-04 重开页面：目标已完成（已核验）且两轮历史/Todo 可见",
                phase == "已完成（已核验）"
                and "first.txt" in chat_text
                and "second.txt" in chat_text
                and "创建 first.txt" in body,
                f"phase={phase}",
            )
            browser.shot(page, "e2e04-01-model-switch-continuity.png")
            h.check("E2E-04 页面无 console 错误", not errors, "; ".join(errors[:3]))
        finally:
            context.close()
    except Exception as exc:
        h.check("E2E-04 真实模型切换流程", False, str(exc))
        scenario["error"] = str(exc)


# ——————————————————————————————— main ———————————————————————————————


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(FE / "e2e" / "out" / "fe03"))
    parser.add_argument("--only", default="e2e01,e2e02,e2e03,e2e04")
    args = parser.parse_args()
    out = Path(args.out)
    if not out.is_absolute():
        out = (ROOT / out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    only = {item.strip() for item in args.only.split(",") if item.strip()}

    h = Harness(out)
    started = time.time()
    try:
        h.start_proxy()
        with sync_playwright() as p:
            browser = Browser(h, p)
            try:
                if "e2e01" in only:
                    e2e01(h, browser)
                if "e2e02" in only:
                    e2e02(h, browser)
                if "e2e03" in only:
                    e2e03(h, browser)
                if "e2e04" in only:
                    e2e04(h, browser)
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
            f"\n[fe03] ok={h.failed == 0} failed={h.failed} checks={len(h.report['checks'])} duration={h.report['duration_s']}s -> {out / 'report.json'}",
            flush=True,
        )
    return 0 if h.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
