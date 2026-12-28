"""桌宠入口与主循环：装配后端客户端、场景、渲染器与 Win32 覆盖层。

用法：`python -m universal_agent.interfaces.desktop.pet`
（`--snapshot out.png` 只渲染一张演示帧后退出，不连后端、不开窗口，冒烟/截图用。）

线程模型：

- 主线程：Win32 消息泵 + 场景状态机 + 渲染 + 帧推送（单线程读写 `Scene`，无需锁）；
- 后台线程：任务执行（消费会话 SSE）、审批/问答轮询、轨迹 SSE 长连接，全部通过
  `queue.Queue` 把事件交回主线程，绝不直接碰 `Scene` 或窗口。
"""

from __future__ import annotations

import argparse
import contextlib
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

from universal_agent.interfaces.desktop.pet.client import BackendClient, BackendError
from universal_agent.interfaces.desktop.pet.scene import MenuItem, Rect, Region, Scene

EventQueue = queue.Queue[dict[str, Any]]

_POLL_S = 0.6
_ASSETS = Path(__file__).resolve().parents[1] / "assets"
_SPRITE = _ASSETS / "whale-girl.png"


# ———————————————————————————— 后端交互编排 ————————————————————————————


class PetController:
    """后台线程编排：发任务、收流、轮询审批/问答、转发轨迹。只通过队列与主线程通信。"""

    def __init__(
        self,
        client: BackendClient,
        events: EventQueue,
        *,
        home: Path,
        data_dir: Path,
        host: str,
    ) -> None:
        self._client = client
        self._events = events
        self._home = home
        self._data_dir = data_dir
        self._host = host
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.session_id = ""
        self._active = False
        self._approval_sig: tuple[str, ...] | None = None
        self._question_sig: tuple[tuple[str, int], ...] | None = None

    # —— 生命周期 ——

    def start(self) -> None:
        threading.Thread(target=self._trajectory_loop, name="pet-trajectory", daemon=True).start()
        threading.Thread(target=self._poll_loop, name="pet-poller", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def _active_session(self) -> str:
        with self._lock:
            return self.session_id if self._active else ""

    # —— 发任务 ——

    def submit(self, text: str) -> bool:
        with self._lock:
            if self._active:
                return False
            self._active = True
            self._approval_sig = None
            self._question_sig = None
        threading.Thread(
            target=self._run_task, args=(text,), name="pet-task", daemon=True
        ).start()
        return True

    def _run_task(self, text: str) -> None:
        try:
            sid = self.session_id
            if not sid:
                sid = self._client.create_session()
                with self._lock:
                    self.session_id = sid
                self._events.put({"type": "session", "session_id": sid})
            self._client.stream_events(
                sid,
                text,
                on_event=lambda name, data: self._events.put(
                    {"type": "agent_event", "name": name, "data": data}
                ),
                stop=self._stop,
            )
        except BackendError as exc:
            self._events.put({"type": "error", "message": exc.message})
        except Exception as exc:  # 兜底：后台线程的意外不能让桌宠静默卡在"执行中"
            self._events.put({"type": "error", "message": f"桌宠后台出错：{exc}"})
        finally:
            self._events.put({"type": "stream_end"})
            with self._lock:
                self._active = False

    # —— 取消 / 审批 / 问答 ——

    def cancel(self) -> None:
        sid = self._active_session()
        if not sid:
            return

        def run() -> None:
            try:
                self._client.cancel(sid)
            except Exception as exc:
                self._events.put({"type": "notice", "message": f"取消请求没送达：{exc}"})
            finally:
                # 让轮询下一轮重新对齐（取消会拒绝待审批项）
                self._approval_sig = None
                self._question_sig = None

        threading.Thread(target=run, name="pet-cancel", daemon=True).start()

    def decide(self, call_id: str, approved: bool) -> None:
        sid = self._active_session()
        if not sid or not call_id:
            return

        def run() -> None:
            try:
                self._client.decide(sid, call_id, approved=approved)
            except Exception as exc:
                self._events.put({"type": "notice", "message": f"审批没送到：{exc}"})
            finally:
                # 无论成败都让轮询重报一次：失败时审批气泡要回来让用户再点
                self._approval_sig = None

        threading.Thread(target=run, name="pet-decide", daemon=True).start()

    def answer(self, question_id: str, answers: list[str]) -> None:
        sid = self._active_session()
        if not sid or not question_id:
            return

        def run() -> None:
            try:
                self._client.answer(sid, question_id, answers)
            except Exception as exc:
                self._events.put({"type": "notice", "message": f"回答没送到：{exc}"})
            finally:
                self._question_sig = None

        threading.Thread(target=run, name="pet-answer", daemon=True).start()

    # —— 轮询 ——

    def _poll_loop(self) -> None:
        while not self._stop.wait(_POLL_S):
            sid = self._active_session()
            if not sid:
                continue
            try:
                approvals = self._client.pending_approvals(sid)
                questions = self._client.pending_questions(sid)
            except Exception:
                continue
            sig_a = tuple(str(item.get("tool_call_id") or "") for item in approvals)
            if sig_a != self._approval_sig:
                self._approval_sig = sig_a
                self._events.put({"type": "approvals", "items": approvals})
            sig_q = tuple(
                (str(item.get("question_id") or ""), len(item.get("questions") or []))
                for item in questions
            )
            if sig_q != self._question_sig:
                self._question_sig = sig_q
                self._events.put({"type": "questions", "items": questions})

    # —— 轨迹长连接 ——

    def _trajectory_loop(self) -> None:
        cursor = 0
        failures = 0
        while not self._stop.is_set():
            try:
                for event in self._client.iter_trajectory(since=cursor, stop=self._stop):
                    seq = int(event.get("seq") or 0)
                    if seq > cursor:
                        cursor = seq
                    failures = 0
                    sid = self._active_session()
                    if sid and str(event.get("session_id") or "") == sid:
                        self._events.put({"type": "trajectory", "data": event})
            except BackendError:
                failures += 1
            except Exception:
                failures += 1
            if self._stop.is_set():
                return
            # 后端未起/刚重启：退避重连，别打成忙等
            self._stop.wait(min(2.0, 0.3 * max(1, failures)))

    # —— 打开完整工作台（双击桌宠 / 右键菜单） ——

    def open_workbench(self) -> None:
        def run() -> None:
            try:
                from universal_agent.interfaces.desktop.desktop import pair_admin_url, run_edge_app

                probe = self._client.base_url
                url = pair_admin_url(probe, self._data_dir, self._host, companion=False)
                run_edge_app(url, home=self._home)
            except Exception:
                pass

        threading.Thread(target=run, name="pet-workbench", daemon=True).start()


# ———————————————————————————— 主循环 ————————————————————————————


class PetApp:
    """把场景、渲染器、控制器与窗口粘在一起。只在主线程运行。"""

    def __init__(
        self,
        *,
        scene: Scene,
        renderer: Any,
        win32_mod: Any,
        overlay: Any,
        input_bar: Any,
        controller: PetController,
        bounds: tuple[int, int, int, int],
    ) -> None:
        self.scene = scene
        self.renderer = renderer
        self.win32 = win32_mod
        self.overlay = overlay
        self.input_bar = input_bar
        self.controller = controller
        self.view = scene.view
        self.bounds = bounds
        self.events: EventQueue = controller._events  # 与控制器共用同一队列
        self.last_image: Any = None
        self.next_frame = 0.0
        self.quit_flag = False
        self._dragging = False
        self._drag_off = (0.0, 0.0)
        self._press_pos: tuple[int, int] | None = None
        self._press_region: Region | None = None
        self._press_moved = False
        self._pid = win32_mod.own_process_id()
        self._last_fs_check = 0.0
        self._hidden_by_fullscreen = False
        self._esc_was_down = False
        self._input_closed_at = 0.0
        self._home_pos = (scene.pet_x, scene.pet_y)

    # —— 命中测试与鼠标 ——

    def on_hit_test(self, x: int, y: int) -> bool:
        img = self.last_image
        if img is None:
            return False
        lx, ly = x - self.view.x, y - self.view.y
        if not (0 <= lx < img.width and 0 <= ly < img.height):
            return False
        if img.getpixel((int(lx), int(ly)))[3] < 8:
            return False
        if self.scene.mode == "working":
            # 执行中只让气泡/按钮/菜单这些可点区域接收鼠标；桌宠立绘、纸笔、
            # 圆环、聚焦框一律透传，否则覆盖层会吞掉发往目标点的真实点击
            # （桌宠正好走到/站在自动化要点的位置时，点击就会打空）。
            region = self.scene.hit(x, y)
            return region is not None and region.name != "pet"
        return True

    def on_mouse(self, kind: str, x: int, y: int) -> None:
        now = time.time()
        if kind == "rclick":
            self._open_menu(x, y, now)
            return
        if kind == "down":
            region = self.scene.hit(x, y)
            if self.scene.menu is not None and (region is None or region.name != "menu"):
                self.scene.close_menu()
                self.next_frame = 0.0
                return
            self._press_pos = (x, y)
            self._press_region = region
            self._press_moved = False
            if region is not None and region.name == "pet":
                self._dragging = True
                self._drag_off = (self.scene.pet_x - x, self.scene.pet_y - y)
            return
        if kind == "move":
            if self._dragging and self._press_pos is not None:
                if abs(x - self._press_pos[0]) + abs(y - self._press_pos[1]) > 6:
                    self._press_moved = True
                self.scene.move_pet(x + self._drag_off[0], y + self._drag_off[1])
                self.next_frame = 0.0
            elif self.scene.menu is not None and self.scene.update_hover(x, y):
                self.next_frame = 0.0
            return
        if kind == "up":
            was_dragging = self._dragging
            self._dragging = False
            region = self._press_region
            moved = self._press_moved
            self._press_pos = None
            self._press_region = None
            self._press_moved = False
            if was_dragging and (moved or (region is not None and region.name == "pet")):
                if not moved:
                    # 在桌宠身上单击：收起气泡/菜单
                    if not self.scene.close_menu():
                        self.scene.dismiss_bubble()
                    self.next_frame = 0.0
                return
            if region is None:
                self.scene.dismiss_bubble()
                self.next_frame = 0.0
                return
            if region.name == "pet":
                return
            cmd = self.scene.click(region)
            if cmd is not None:
                self._execute(cmd)
            self.next_frame = 0.0
            return
        if kind == "dblclick":
            region = self.scene.hit(x, y)
            if region is not None and region.name == "pet":
                self.controller.open_workbench()
            return

    def on_hotkey(self) -> None:
        if self.input_bar.visible:
            self.input_bar.hide()
            self._input_closed_at = time.time()
            return
        self.scene.close_menu()
        self.input_bar.show()
        self.next_frame = 0.0

    def _open_menu(self, x: int, y: int, now: float) -> None:
        self.scene.open_menu(
            x,
            y,
            [
                MenuItem("workbench", "打开工作台"),
                MenuItem("recenter", "让桌宠站回来"),
                MenuItem("quit", "退出桌宠"),
            ],
            now,
        )
        self.next_frame = 0.0

    def _execute(self, cmd: dict[str, Any]) -> None:
        name = cmd.get("cmd")
        if name == "decide":
            self.controller.decide(str(cmd.get("call_id") or ""), bool(cmd.get("approved")))
        elif name == "answer":
            answers = [str(item) for item in cmd.get("answers") or []]
            self.controller.answer(str(cmd.get("question_id") or ""), answers)
        elif name == "menu":
            action = str(cmd.get("action") or "")
            self.scene.close_menu()
            if action == "workbench":
                self.controller.open_workbench()
            elif action == "recenter":
                self.scene.walk_target = self._home_pos
            elif action == "quit":
                self.quit_flag = True
        self.next_frame = 0.0

    # —— 输入条回调 ——

    def submit_text(self, text: str) -> None:
        now = time.time()
        cleaned = text.strip()
        if not cleaned:
            return
        pending = self.scene.pending_question
        if pending is not None and self.scene.working:
            answers = [part.strip() for part in cleaned.split("|")]
            expected = int(pending.get("count") or 1)
            if len(answers) != expected:
                self.scene.show_notice(
                    f"需要 {expected} 个回答，请用 | 分隔（你给了 {len(answers)} 个）。", now
                )
                self.next_frame = 0.0
                return
            self.scene.bubble = None
            self.scene.tool_label = "已提交回答"
            self.controller.answer(str(pending.get("question_id") or ""), answers)
            self.next_frame = 0.0
            return
        if self.scene.working:
            self.scene.show_notice("我还在做上一件事，等它结束或按 Esc 叫停。", now)
            self.next_frame = 0.0
            return
        if not self.controller.submit(cleaned):
            self.scene.show_notice("我还在做上一件事，等它结束或按 Esc 叫停。", now)
        else:
            self.scene.start_task(cleaned, now)
        self.next_frame = 0.0

    def input_cancelled(self) -> None:
        self._input_closed_at = time.time()

    # —— 事件回放 ——

    def drain_events(self) -> None:
        now = time.time()
        changed = False
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            changed = True
            self._apply_event(event, now)
        if changed:
            self.next_frame = 0.0

    def _apply_event(self, event: dict[str, Any], now: float) -> None:
        kind = str(event.get("type") or "")
        if kind == "agent_event":
            self.scene.handle_agent_event(str(event.get("name") or ""), event.get("data"), now)
        elif kind == "trajectory":
            data = event.get("data")
            if isinstance(data, dict):
                self.scene.handle_trajectory(data, now)
        elif kind == "approvals":
            self.scene.set_approvals(event.get("items"), now)
        elif kind == "questions":
            self.scene.set_questions(event.get("items"), now)
        elif kind == "error":
            message = str(event.get("message") or "未知错误")
            if self.scene.working or self.scene.mode in {"idle", "done"}:
                self.scene.fail(message, now)
            else:
                self.scene.show_notice(message, now)
        elif kind == "notice":
            self.scene.show_notice(str(event.get("message") or ""), now)
        elif kind == "session":
            self.scene.session_id = str(event.get("session_id") or "")

    # —— Esc 全局叫停 ——

    def check_escape(self, now: float) -> None:
        down = self.win32.esc_key_down()
        rising = down and not self._esc_was_down
        self._esc_was_down = down
        if not rising:
            return
        if now - self._input_closed_at < 0.25:
            return
        if self.input_bar.visible:
            self.input_bar.hide()
            self._input_closed_at = now
            return
        if self.scene.working:
            self.controller.cancel()
            self.scene.tool_label = "正在叫停"
            self.next_frame = 0.0
            return
        if self.scene.close_menu() or self.scene.dismiss_bubble():
            self.next_frame = 0.0

    # —— 全屏应用让位 ——

    def poll_fullscreen(self, now: float) -> None:
        if now - self._last_fs_check < 0.8:
            return
        self._last_fs_check = now
        fullscreen = self.win32.foreground_fullscreen(own_pid=self._pid)
        if fullscreen and self.overlay.visible:
            self.overlay.hide()
            self._hidden_by_fullscreen = True
            if self.input_bar.visible:
                self.input_bar.hide()
        elif not fullscreen and self._hidden_by_fullscreen:
            self._hidden_by_fullscreen = False
            self.overlay.show()
            self.next_frame = 0.0

    # —— 帧循环 ——

    def run(self) -> int:
        self.controller.start()
        try:
            while not self.quit_flag:
                self.drain_events()
                self.poll_fullscreen(time.time())
                self.win32.pump_messages()
                now = time.time()
                self.check_escape(now)
                self.scene.tick(now)
                if self.overlay.visible and now >= self.next_frame:
                    image = self.renderer.render(self.scene, now)
                    self.last_image = image
                    self.overlay.push_frame(image)
                    self.next_frame = now + self.scene.frame_interval()
                self.win32.sleep(0.008)
        finally:
            self.controller.stop()
            with contextlib.suppress(Exception):
                self.input_bar.destroy()
            with contextlib.suppress(Exception):
                self.overlay.destroy()
        return 0


# ———————————————————————————— 入口 ————————————————————————————


_PET_MUTEX_HANDLE: object = None


def _acquire_single_instance(home: Path) -> bool:
    """同一数据目录只允许一个桌宠进程，避免多次双击桌面端叠出多只桌宠。

    命名互斥体由桌宠进程持有至退出；主窗口关闭不影响它，右键「退出桌宠」才释放。
    """
    global _PET_MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    import ctypes
    import hashlib
    from ctypes import wintypes

    digest = hashlib.sha1(str(home.resolve()).encode("utf-8")).hexdigest()[:16]
    name = f"Local\\UniversalAgentPet_{digest}"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return True
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _PET_MUTEX_HANDLE = handle
    return True


def _resolve_backend(
    home_arg: str | None, host: str, *, allow_spawn: bool
) -> tuple[str, Path, Path] | None:
    """定位数据目录并确保后端健康；返回 `(base_url, home, data_dir)`，失败打印原因返回 None。"""
    from universal_agent.interfaces.api.server import (
        app_home,
        bootstrap_env,
        probe_backend,
        read_control,
        spawn_backend,
        wait_for_backend,
    )

    if home_arg:
        os.environ["UA_HOME"] = home_arg
    bootstrap_env()
    home = app_home()
    data_dir = Path(os.environ.get("UA_DATA_DIR", str(home / "data")))
    probe = probe_backend(data_dir, host)
    url: str | None = probe.url if probe.state == "running" else None
    if url is None:
        if not allow_spawn:
            print(f"后端未运行（状态：{probe.state}）。先启动桌面应用，或去掉 --no-spawn。", file=sys.stderr)
            return None
        force_new = probe.state in {"stale", "unreachable"}
        try:
            proc = spawn_backend(
                home=home, host=host, port=0, log_level="WARNING", debug=False, force_new=force_new
            )
            url = wait_for_backend(data_dir, host, proc=proc)
        except Exception as exc:
            print(f"拉起后端失败：{exc}", file=sys.stderr)
            return None
    info = read_control(data_dir)
    if info is None:
        print("读不到后端控制凭据（backend.json），无法连接。", file=sys.stderr)
        return None
    base = url or f"http://{host}:{info['port']}"
    return base, home, data_dir


def _snapshot(path: Path) -> int:
    """渲染一张"正在输入网页"的演示帧到 PNG（不需要后端/窗口，验证渲染管线用）。"""
    try:
        from universal_agent.interfaces.desktop.pet.render import Renderer
    except ImportError as exc:  # pragma: no cover - 取决于环境
        print(f"缺少 Pillow：{exc}。请安装：pip install Pillow", file=sys.stderr)
        return 2
    view = Rect(0.0, 0.0, 1920.0, 1080.0)
    scene = Scene(view, now=1000.0)
    renderer = Renderer(_SPRITE, (1920, 1080))
    now = 1000.0
    scene.start_task("帮我在网页里搜一下今天的天气", now)
    scene.step = 3
    scene.tool_label = "填写网页"
    scene.handle_agent_event(
        "agent/tool-start",
        {"step": 3, "name": "browser_type", "arguments": {"selector": "input[name=q]"}},
        now,
    )
    scene.handle_trajectory(
        {
            "kind": "browser_navigate",
            "payload": {
                "target": "https://www.bing.com",
                "viewport": {"w": 1280, "h": 800},
                "box": None,
                "origin": None,
            },
        },
        now,
    )
    scene.handle_trajectory(
        {
            "kind": "browser_type",
            "payload": {
                "target": "input[name=q]",
                "viewport": {"w": 1280, "h": 800},
                "box": {"x": 420, "y": 180, "w": 520, "h": 44},
                "origin": None,
                "preview": "今天天气",
            },
        },
        now,
    )
    scene.tick(now + 0.5)
    image = renderer.render(scene, now + 0.5)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    print(f"已写出演示帧：{path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="universal-agent-pet",
        description="桌面桌宠：Alt+空格 下指令，真实桌面/浏览器操作在桌面上演出来。",
    )
    parser.add_argument("--home", help="覆盖 UA_HOME（数据目录）")
    parser.add_argument("--host", default="127.0.0.1", help="后端监听地址（默认 127.0.0.1）")
    parser.add_argument(
        "--no-spawn", action="store_true", help="后端未运行时不自动拉起，直接报错退出"
    )
    parser.add_argument(
        "--snapshot", metavar="PNG", help="只渲染一张演示帧保存为 PNG 后退出（不连后端）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.snapshot:
        return _snapshot(Path(args.snapshot))
    if sys.platform != "win32":
        print("桌宠（透明覆盖层）目前只在 Windows 上可用。", file=sys.stderr)
        return 2
    try:
        from universal_agent.interfaces.desktop.pet import win32
        from universal_agent.interfaces.desktop.pet.render import Renderer
    except ImportError as exc:
        print(f"缺少依赖：{exc}。请安装 Pillow：pip install Pillow", file=sys.stderr)
        return 2

    resolved = _resolve_backend(args.home, args.host, allow_spawn=not args.no_spawn)
    if resolved is None:
        return 1
    base_url, home, data_dir = resolved
    if not _acquire_single_instance(home):
        return 0
    win32.dpi_aware()
    from universal_agent.interfaces.api.server import read_control

    info = read_control(data_dir)
    if info is None:
        print("读不到后端控制凭据（backend.json）。", file=sys.stderr)
        return 1
    client = BackendClient(base_url, str(info["token"]))

    bounds = win32.virtual_screen_rect()
    left, top, width, height = bounds
    view = Rect(float(left), float(top), float(width), float(height))
    pl, pt, pw, ph = win32.primary_monitor_rect()
    anchor = Rect(float(pl), float(pt), float(pw), float(ph))
    scene = Scene(view, anchor=anchor)
    renderer = Renderer(_SPRITE, (width, height))
    events: EventQueue = queue.Queue()
    controller = PetController(client, events, home=home, data_dir=data_dir, host=args.host)

    app_ref: dict[str, PetApp] = {}
    overlay = win32.PetOverlayWindow(
        bounds=bounds,
        on_hit_test=lambda x, y: app_ref["app"].on_hit_test(x, y) if "app" in app_ref else False,
        on_mouse=lambda kind, x, y: app_ref["app"].on_mouse(kind, x, y) if "app" in app_ref else None,
        on_hotkey=lambda: app_ref["app"].on_hotkey() if "app" in app_ref else None,
    )

    def on_submit(text: str) -> None:
        if "app" in app_ref:
            app_ref["app"].submit_text(text)

    def on_cancel() -> None:
        if "app" in app_ref:
            app_ref["app"].input_cancelled()

    input_bar = win32.InputBar(bounds=bounds, on_submit=on_submit, on_cancel=on_cancel)
    app = PetApp(
        scene=scene,
        renderer=renderer,
        win32_mod=win32,
        overlay=overlay,
        input_bar=input_bar,
        controller=controller,
        bounds=bounds,
    )
    app_ref["app"] = app
    return app.run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
