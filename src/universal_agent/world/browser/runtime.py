"""内置浏览器运行时：基于 Playwright（可选依赖）的无头 Chromium 会话封装。

设计约束：

- `playwright` 是可选依赖（`pip install playwright && python -m playwright install chromium`）。
  本模块只在第一次真正执行浏览器操作时才动态导入它，未安装不会影响 Runtime 启动；
  装配层用 `playwright_available()` 决定是否把浏览器工具注册给模型。
- 每个会话一个独立的浏览器上下文（独立登录态），首次 `navigate` 时创建；同时最多保留
  `max_contexts` 个会话上下文，超出按最近使用时间淘汰，避免长期运行积累僵尸进程。
- 页面内容都是**不可信输入**：快照与只读结果在工具层标注 `untrusted_observation`，这里只
  负责采集与裁剪。
- 只允许 `http` / `https` / `about:blank` / `data:`；`file:`、`javascript:` 与字面量内网
  地址（localhost / 私有网段 / 链路本地 / 保留地址）一律拒绝（与 web_fetch 的边界一致：
  只挡字面量地址，不做 DNS rebinding 级防护）。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import json
import re
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.text import clip_inline
from universal_agent.kernel.trajectory import publish_trajectory
from universal_agent.model.types import JsonValue
from universal_agent.world.web.providers.http import is_private_url

UNTRUSTED = "untrusted_observation"

# 页面采集与返回上限。
DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 800
NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 5_000
WAIT_POLL_S = 0.2
MAX_CONTEXTS = 8
MAX_SNAPSHOT_HISTORY = 4
MAX_SUMMARY_TEXT = 4_000
MAX_SNAPSHOT_TEXT = 30_000
MAX_CHANGED_TEXT = 4_000
MAX_CHANGED_ITEMS = 50
MAX_LINKS = 200
MAX_CONTROLS = 200
MAX_HIDDEN_LINKS = 20
HIDDEN_LINK_CHARS = 300
HIDDEN_SHELL_CHARS = 80
MAX_URL_CHARS = 2_048
# 批量步骤（browser_batch）的限制。
MAX_BATCH_STEPS = 8
MAX_BATCH_TEXT_CHARS = 120
MAX_BATCH_SCROLL_PX = 3_000
_BATCH_ACTIONS = frozenset({"type", "select", "click", "hover", "scroll", "wait"})
_BATCH_STATES = frozenset({"present", "visible", "hidden", "enabled"})
_STEP_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_SENSITIVE_BATCH_RE = re.compile(
    r"(?i)(?:token|password|passwd|secret|bearer|auth|credential|otp|api[_ -]?key|验证码|密码|密钥)"
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONG_DIGITS_RE = re.compile(r"(?:\d[ -]?){7,}")
_LONG_TOKEN_RE = re.compile(r"[\w-]{22,}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\u202a-\u202e\u2066-\u2069]")

_ALLOWED_SCHEMES = frozenset({"http", "https", "data", "about"})
_KEY_MODIFIERS: dict[str, str] = {
    "ctrl": "Control",
    "control": "Control",
    "shift": "Shift",
    "alt": "Alt",
    "option": "Alt",
    "meta": "Meta",
    "cmd": "Meta",
    "command": "Meta",
    "win": "Meta",
}
_WAIT_STATE_LABELS = {
    "present": "出现",
    "visible": "可见",
    "hidden": "隐藏或移除",
    "enabled": "可用",
}


class BrowserError(Exception):
    """浏览器操作失败；`code` 用于映射到工具回执里的 ErrorCode。"""

    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.TOOL_FAILED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class BrowserUnavailableError(BrowserError):
    """Playwright 未安装或浏览器无法启动。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.CONFIG_INVALID)


class BrowserWaitTimeoutError(BrowserError):
    """导航、等待条件或动作超时。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.TOOL_TIMEOUT)


@dataclass(slots=True)
class PageInfo:
    url: str
    title: str
    status: int = 0
    mode: str = "tab"
    note: str = ""


@dataclass(slots=True)
class ActionInfo:
    action: str
    target: str
    detail: str = ""


@dataclass(slots=True)
class ScrollInfo:
    scroll_y: int
    scroll_height: int
    target: str


@dataclass(slots=True)
class ScreenshotInfo:
    path: str
    absolute_path: str
    media_type: str = "image/png"
    bytes: int = 0
    width: int = 0
    height: int = 0
    url: str = ""
    title: str = ""


@dataclass(slots=True)
class HiddenReadResult:
    url: str
    title: str
    text: str
    links: list[str] = field(default_factory=list)
    truncated: bool = False
    settled: bool = False
    elapsed_ms: int = 0


@dataclass(slots=True)
class SnapshotResult:
    snapshot: str
    mode: str
    title: str
    url: str
    text: str = ""
    chars: int = 0
    truncated: bool = False
    controls: list[dict[str, JsonValue]] = field(default_factory=list)
    links: list[dict[str, JsonValue]] = field(default_factory=list)
    total_controls: int = 0
    total_links: int = 0
    cursor: int = 0
    limit: int = 30
    next_cursor: int | None = None
    unchanged: bool = False
    since: str = ""
    changed: dict[str, JsonValue] | None = None


@dataclass(slots=True)
class BatchResult:
    complete: bool
    steps: list[dict[str, JsonValue]] = field(default_factory=list)
    observation: SnapshotResult | None = None


def _new_snapshot_history() -> deque[tuple[str, dict[str, Any]]]:
    return deque(maxlen=MAX_SNAPSHOT_HISTORY)


@dataclass(slots=True)
class _SessionBrowser:
    context: Any
    page: Any
    mode: str = "tab"
    last_used: float = 0.0
    snapshots: deque[tuple[str, dict[str, Any]]] = field(default_factory=_new_snapshot_history)
    session_id: str = ""


def playwright_available() -> bool:
    """`playwright` 包是否可导入（浏览器二进制是否安装要等真正启动时才知道）。"""
    return importlib.util.find_spec("playwright") is not None


def _clip(value: object, limit: int = 200) -> str:
    return clip_inline(str(value), limit)


def _looks_like_timeout(exc: BaseException) -> bool:
    return "Timeout" in type(exc).__name__


def check_url(url: str) -> str:
    """校验模型给的网址；不合法抛 `BrowserError(TOOL_INVALID_ARGUMENTS)`。"""
    raw = (url or "").strip()
    if not raw:
        raise BrowserError("网址不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    if len(raw) > MAX_URL_CHARS:
        raise BrowserError(
            f"网址过长（最多 {MAX_URL_CHARS} 字符）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise BrowserError(
            "只支持 http/https 网页；不支持 file:、javascript: 等本地协议（本地文件请用 read_file）。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    if scheme == "data":
        return raw
    if scheme == "about":
        if raw.lower() != "about:blank":
            raise BrowserError("about: 只支持 about:blank。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        return raw
    host = (parts.hostname or "").lower().strip("[]")
    if not host:
        raise BrowserError(
            "网址缺少主机名（例如 https://example.com）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    if is_private_url(raw):
        raise BrowserError(
            f"出于安全考虑，不能访问本机或内网地址：{host}。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    return raw


def _batch_text_allowed(value: str) -> bool:
    """批量步骤里的 type/select 文本限制：拒绝敏感内容，避免模型代填凭据。"""
    if _CONTROL_RE.search(value):
        return False
    if _SENSITIVE_BATCH_RE.search(value):
        return False
    if _EMAIL_RE.search(value):
        return False
    if _LONG_DIGITS_RE.search(value):
        return False
    return not _LONG_TOKEN_RE.search(value)


def validate_batch_steps(steps: Sequence[Mapping[str, Any]]) -> None:
    """整批校验；任何一步无效都整批未发送。"""
    if not steps or len(steps) > MAX_BATCH_STEPS:
        raise BrowserError(
            f"批量步骤数必须在 1–{MAX_BATCH_STEPS} 之间（整批未发送）。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    seen: set[str] = set()

    def fail(index: int, message: str) -> BrowserError:
        return BrowserError(
            f"第 {index} 步参数无效：{message}（整批未发送）。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )

    for index, step in enumerate(steps, start=1):
        step_id = step.get("id")
        if not isinstance(step_id, str) or not _STEP_ID_RE.match(step_id):
            raise fail(index, "id 必须是 1–32 位字母、数字、下划线或连字符")
        if step_id in seen:
            raise fail(index, f"id {step_id!r} 重复")
        seen.add(step_id)
        action = step.get("action")
        if not isinstance(action, str) or action not in _BATCH_ACTIONS:
            raise fail(index, f"不支持的 action {action!r}")
        selector = str(step.get("selector") or "").strip()
        text = str(step.get("text") or "")
        value = str(step.get("value") or "")
        verify = str(step.get("verify") or "").strip()
        if verify and len(verify) > 300:
            raise fail(index, "verify 选择器过长（最多 300 字符）")
        if action == "wait":
            if not selector:
                raise fail(index, "wait 步骤需要 selector")
            state = step.get("state", "present")
            if state not in _BATCH_STATES:
                raise fail(index, f"state 只接受 {'/'.join(sorted(_BATCH_STATES))}")
            timeout_ms = step.get("timeout_ms")
            if timeout_ms is not None and (
                isinstance(timeout_ms, bool)
                or not isinstance(timeout_ms, int)
                or timeout_ms < 200
                or timeout_ms > 10_000
            ):
                raise fail(index, "timeout_ms 必须是 200–10000 的整数")
            continue
        if action == "scroll":
            by_px = step.get("by_px")
            if (
                isinstance(by_px, bool)
                or not isinstance(by_px, int)
                or by_px == 0
                or abs(by_px) > MAX_BATCH_SCROLL_PX
            ):
                raise fail(
                    index, f"scroll 步骤需要非零整数 by_px（绝对值 ≤ {MAX_BATCH_SCROLL_PX}）"
                )
            continue
        if action in {"type", "select"}:
            if not selector:
                raise fail(index, f"{action} 步骤需要 selector")
            payload = text if action == "type" else value
            label = "text" if action == "type" else "value"
            if not payload:
                raise fail(index, f"{action} 步骤需要非空 {label}")
            if len(payload) > MAX_BATCH_TEXT_CHARS:
                raise fail(index, f"{label} 最多 {MAX_BATCH_TEXT_CHARS} 个字符")
            if not _batch_text_allowed(payload):
                raise fail(
                    index,
                    f"{label} 含敏感或可疑内容（密码/验证码/卡号/邮箱/长令牌等），请改用单步工具",
                )
            continue
        if action == "hover":
            if not selector:
                raise fail(index, "hover 步骤需要 selector")
            continue
        # click：selector 与 text 二选一。
        if bool(selector) == bool(text.strip()):
            raise fail(index, "click 步骤的 selector 与 text 必须二选一")
        if len(text) > MAX_BATCH_TEXT_CHARS:
            raise fail(index, f"text 最多 {MAX_BATCH_TEXT_CHARS} 个字符")


_JS_CLEAN_HELPER = r"""  const clean = (value) => String(value || '')
    .replace(/\u00a0/g, ' ')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n[ \t]+/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();"""

_JS_VISIBLE_EXPR = (
    "el.getClientRects().length > 0 &&\n"
    "      getComputedStyle(el).visibility !== 'hidden' "
    "&& getComputedStyle(el).display !== 'none'"
)

_JS_SNAPSHOT = (
    r"""
(rootSelector) => {
  let root = document.body || document.documentElement;
  if (rootSelector) {
    let matches;
    try {
      matches = document.querySelectorAll(rootSelector);
    } catch (e) {
      return {error: 'bad_root'};
    }
    if (matches.length === 0) return {error: 'root_not_found'};
    if (matches.length > 1) return {error: 'root_not_unique', count: matches.length};
    root = matches[0];
  }
"""
    + _JS_CLEAN_HELPER
    + r"""
  const cssPath = (el) => {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      try {
        const byId = '#' + CSS.escape(el.id);
        if (document.querySelectorAll(byId).length === 1) return byId;
      } catch (e) {}
    }
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && node !== document.documentElement) {
      if (node.id) {
        try {
          const idSel = '#' + CSS.escape(node.id);
          if (document.querySelectorAll(idSel).length === 1) {
            parts.unshift(idSel);
            return parts.join(' > ');
          }
        } catch (e) {}
      }
      let part = node.tagName.toLowerCase();
      let nth = 1;
      let sibling = node;
      while ((sibling = sibling.previousElementSibling)) {
        if (sibling.tagName === node.tagName) nth += 1;
      }
      part += ':nth-of-type(' + nth + ')';
      parts.unshift(part);
      node = node.parentElement;
    }
    parts.unshift('html');
    return parts.join(' > ');
  };
  const isVisible = (el) => {
    try {
      if (!el) return false;
      return """
    + _JS_VISIBLE_EXPR
    + r""";
    } catch (e) {
      return false;
    }
  };
  if (!root) {
    return {title: document.title || '', url: location.href, text: '', links: [], controls: []};
  }
  const text = clean(root.innerText || root.textContent || '');
  const links = [];
  const seen = new Set();
  for (const anchor of root.querySelectorAll('a[href]')) {
    if (!isVisible(anchor)) continue;
    const href = anchor.href || '';
    if (!href || seen.has(href)) continue;
    seen.add(href);
    const label = clean(anchor.innerText || anchor.getAttribute('aria-label') || '');
    links.push({text: label.slice(0, 120), href});
    if (links.length >= 200) break;
  }
  const controls = [];
  const controlSelector = 'input, textarea, select, button, [role="button"], [contenteditable="true"]';
  for (const el of root.querySelectorAll(controlSelector)) {
    if (!isVisible(el)) continue;
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && String(el.getAttribute('type') || '').toLowerCase() === 'hidden') continue;
    let label = String(
      el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || ''
    ).trim();
    if (!label && el.labels && el.labels.length > 0) label = clean(el.labels[0].innerText || '');
    if (!label && tag === 'button') label = clean(el.innerText || '');
    if (!label && tag === 'select') label = String(el.getAttribute('name') || '').trim();
    const item = {
      tag: tag,
      type: tag === 'input' ? String(el.getAttribute('type') || 'text').toLowerCase() : tag,
      selector: cssPath(el),
      label: clean(label).slice(0, 80),
      name: String(el.getAttribute('name') || '').slice(0, 60),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
    };
    controls.push(item);
    if (controls.length >= 200) break;
  }
  return {
    title: document.title || '',
    url: location.href,
    text: text,
    links: links,
    controls: controls,
  };
}
"""
)

_HIDDEN_READ_JS = (
    r"""
() => {
"""
    + _JS_CLEAN_HELPER
    + r"""
  const text = clean(document.body ? document.body.innerText : '');
  const links = [];
  for (const anchor of document.querySelectorAll('a[href]')) {
    const href = anchor.href || '';
    if (href && links.indexOf(href) < 0) links.push(href);
    if (links.length >= 50) break;
  }
  return {title: document.title || '', url: location.href, text: text, links: links};
}
"""
)

_JS_WAIT_PROBE = (
    r"""
(args) => {
  const selector = args.selector || '';
  const state = args.state || 'present';
  const text = args.text || '';
  const url = args.url || '';
  let ok = true;
  if (selector) {
    let el = null;
    try {
      el = document.querySelector(selector);
    } catch (e) {
      return false;
    }
    const visible = !!el && """
    + _JS_VISIBLE_EXPR
    + r""";
    if (state === 'present') ok = ok && !!el;
    else if (state === 'visible') ok = ok && visible;
    else if (state === 'hidden') ok = ok && !visible;
    else if (state === 'enabled') {
      ok = ok && !!el && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
    }
  }
  if (text) ok = ok && ((document.body ? document.body.innerText : '').indexOf(text) >= 0);
  if (url) ok = ok && (location.href.indexOf(url) >= 0);
  return ok;
}
"""
)

_JS_VISIBLE_PROBE = (
    r"""
(selector) => {
  try {
    const el = document.querySelector(selector);
    if (!el) return false;
    return """
    + _JS_VISIBLE_EXPR
    + r""";
  } catch (e) {
    return false;
  }
}
"""
)

_JS_SCROLL = r"""
(args) => {
  const selector = args.selector || '';
  const position = args.position || '';
  const byPx = args.byPx;
  if (selector) {
    let el = null;
    try {
      el = document.querySelector(selector);
    } catch (e) {
      return {ok: false, message: '选择器无效'};
    }
    if (!el) return {ok: false, message: '未找到元素 ' + selector};
    el.scrollIntoView({block: 'center', inline: 'nearest'});
  } else if (byPx !== null && byPx !== undefined) {
    window.scrollBy(0, byPx);
  } else {
    const height = Math.round((document.documentElement && document.documentElement.scrollHeight) || 0);
    window.scrollTo(0, position === 'top' ? 0 : height);
  }
  return {
    ok: true,
    scrollY: Math.round(window.scrollY || (document.documentElement ? document.documentElement.scrollTop : 0) || 0),
    scrollHeight: Math.round((document.documentElement && document.documentElement.scrollHeight) || 0),
  };
}
"""

_JS_SELECT_OPTIONS = """
(el) => el.tagName === 'SELECT'
  ? [...el.options].map(o => ({value: o.value, label: (o.textContent || '').trim()}))
  : null
"""

# 有头模式下读窗口位置：桌宠要用真实屏幕坐标走过去，而不是把视口坐标硬套到桌面上。
# 坐标单位是 CSS px；100% 缩放下与物理像素一致，缩放显示时会按比例偏移（近似即可）。
_JS_PAGE_ORIGIN = """
() => ({
  sx: window.screenX || 0,
  sy: window.screenY || 0,
  ow: window.outerWidth || 0,
  oh: window.outerHeight || 0,
  iw: window.innerWidth || 0,
  ih: window.innerHeight || 0,
})
"""

# 轨迹里展示的输入文本上限（工具回执仍只回字数；轨迹是给本机用户看的旁路）。
_TRACE_TEXT_LIMIT = 80


def _rect_payload(box: Any) -> dict[str, float] | None:
    """Playwright `bounding_box()` 结果 → 可 JSON 化的视口矩形；形状不符返回 None。"""
    if not isinstance(box, Mapping):
        return None
    try:
        x = float(box["x"])
        y = float(box["y"])
        width = float(box["width"])
        height = float(box["height"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"x": round(x, 1), "y": round(y, 1), "w": round(width, 1), "h": round(height, 1)}


def _page_origin(raw: Any) -> dict[str, float] | None:
    """`_JS_PAGE_ORIGIN` 的返回值 → 视口左上角的屏幕坐标（去掉窗口外框/工具栏偏移）。"""
    if not isinstance(raw, Mapping):
        return None
    try:
        sx = float(raw["sx"])
        sy = float(raw["sy"])
        ow = float(raw["ow"])
        oh = float(raw["oh"])
        iw = float(raw["iw"])
        ih = float(raw["ih"])
    except (KeyError, TypeError, ValueError):
        return None
    if iw <= 0 or ih <= 0:
        return None
    left = max(0.0, (ow - iw) / 2.0)
    top = max(0.0, oh - ih)
    return {"x": round(sx + left, 1), "y": round(sy + top, 1)}


class BrowserRuntime:
    """会话级无头浏览器服务。

    构造是轻量的：不导入 Playwright、不启动浏览器；第一次操作时才启动。测试可以子类化并
    覆写公开方法，无需真实浏览器即可验证工具层。
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        attachments: Any | None = None,
        max_contexts: int = MAX_CONTEXTS,
        nav_timeout_ms: int = NAV_TIMEOUT_MS,
        action_timeout_ms: int = ACTION_TIMEOUT_MS,
        wait_poll_s: float = WAIT_POLL_S,
    ) -> None:
        self._headless = headless
        self._attachments = attachments
        self._max_contexts = max(1, max_contexts)
        self._nav_timeout_ms = nav_timeout_ms
        self._action_timeout_ms = action_timeout_ms
        self._wait_poll_s = wait_poll_s
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._sessions: dict[str, _SessionBrowser] = {}
        self._start_lock = asyncio.Lock()
        self._closed = False

    # —— 生命周期 ——

    async def _ensure_started(self) -> Any:
        if self._closed:
            raise BrowserError("浏览器服务已关闭，无法继续操作。")
        async with self._start_lock:
            if self._browser is not None:
                return self._browser
            try:
                module = importlib.import_module("playwright.async_api")
            except ImportError as exc:
                raise BrowserUnavailableError(
                    "浏览器不可用：未安装 playwright（pip install playwright && "
                    "python -m playwright install chromium）。"
                ) from exc
            starter = module.async_playwright
            try:
                self._playwright = await starter().start()
                self._browser = await self._playwright.chromium.launch(headless=self._headless)
            except Exception as exc:
                playwright = self._playwright
                self._playwright = None
                self._browser = None
                if playwright is not None:
                    with contextlib.suppress(Exception):
                        await playwright.stop()
                raise BrowserUnavailableError(
                    f"浏览器启动失败：{_clip(exc, 240)}。"
                    "请确认已执行 python -m playwright install chromium。"
                ) from exc
            return self._browser

    async def aclose(self) -> None:
        """关闭所有会话上下文、浏览器与 Playwright 驱动；可重复调用。"""
        self._closed = True
        states = list(self._sessions.values())
        self._sessions.clear()
        for state in states:
            with contextlib.suppress(Exception):
                await state.context.close()
        browser, playwright = self._browser, self._playwright
        self._browser = None
        self._playwright = None
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        if playwright is not None:
            with contextlib.suppress(Exception):
                await playwright.stop()

    # —— 会话上下文 ——

    def _require_session(self, session_id: str) -> _SessionBrowser:
        state = self._sessions.get(session_id)
        if state is None:
            raise BrowserError("当前会话还没有打开网页；请先调用 browser_navigate 打开浏览器。")
        return state

    async def _evict_if_needed(self) -> None:
        while len(self._sessions) >= self._max_contexts:
            oldest_id = min(self._sessions, key=lambda key: self._sessions[key].last_used)
            oldest = self._sessions.pop(oldest_id)
            with contextlib.suppress(Exception):
                await oldest.context.close()

    async def _ensure_session(self, session_id: str, mode: str = "tab") -> _SessionBrowser:
        existing = self._sessions.get(session_id)
        if existing is not None:
            existing.last_used = time.monotonic()
            return existing
        browser = await self._ensure_started()
        await self._evict_if_needed()
        try:
            context = await browser.new_context(
                viewport={
                    "width": DEFAULT_VIEWPORT_WIDTH,
                    "height": DEFAULT_VIEWPORT_HEIGHT,
                }
            )
        except Exception as exc:
            raise BrowserError(f"创建浏览器上下文失败：{_clip(exc, 200)}") from exc
        try:
            page = await context.new_page()
        except Exception as exc:
            with contextlib.suppress(Exception):
                await context.close()
            raise BrowserError(f"创建浏览器页面失败：{_clip(exc, 200)}") from exc
        state = _SessionBrowser(
            context=context,
            page=page,
            mode=mode,
            last_used=time.monotonic(),
            session_id=session_id,
        )
        self._sessions[session_id] = state
        return state

    # —— 底层动作错误包装 ——

    def _action_error(self, action: str, exc: BaseException) -> BrowserError:
        if _looks_like_timeout(exc):
            return BrowserWaitTimeoutError(
                f"{action}超时（{self._action_timeout_ms / 1000:g}s）：目标元素不存在、不可见或不可用。"
            )
        return BrowserError(f"{action}失败：{_clip(exc, 300)}")

    async def _unique_locator(self, page: Any, selector: str) -> Any:
        locator = page.locator(selector)
        try:
            count = int(await locator.count())
        except Exception as exc:
            raise BrowserError(
                f"选择器无效：{_clip(selector, 120)}（{_clip(exc, 120)}）",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            ) from exc
        if count == 0:
            raise BrowserError(f"未找到匹配 {_clip(selector, 120)!r} 的元素。")
        if count > 1:
            raise BrowserError(
                f"选择器 {_clip(selector, 120)!r} 匹配到 {count} 个元素，请使用唯一选择器。"
            )
        return locator

    async def _locator_by_text(self, page: Any, text: str) -> tuple[Any, str]:
        try:
            locator = page.get_by_text(text, exact=True)
            count = int(await locator.count())
            if count == 0:
                locator = page.get_by_text(text, exact=False)
                count = int(await locator.count())
        except Exception as exc:
            raise BrowserError(f"按文本查找元素失败：{_clip(exc, 200)}") from exc
        if count == 0:
            raise BrowserError(f"未找到包含文本「{_clip(text, 40)}」的可见元素。")
        if count > 1:
            raise BrowserError(
                f"文本「{_clip(text, 40)}」匹配到 {count} 个元素，请改用唯一 selector。"
            )
        return locator, f"text={text}"

    # —— 导航 ——

    async def _goto(self, page: Any, url: str) -> Any:
        try:
            return await page.goto(url, wait_until="domcontentloaded", timeout=self._nav_timeout_ms)
        except Exception as exc:
            if _looks_like_timeout(exc):
                raise BrowserWaitTimeoutError(
                    f"打开网页超时（{self._nav_timeout_ms / 1000:g}s）：{_clip(url, 200)}"
                ) from exc
            raise BrowserError(f"打开网页失败：{_clip(exc, 300)}") from exc

    async def _page_info(self, page: Any, response: Any, *, mode: str, note: str = "") -> PageInfo:
        title = ""
        with contextlib.suppress(Exception):
            title = str(await page.title() or "")
        status = 0
        if response is not None:
            with contextlib.suppress(Exception):
                status = int(response.status)
        url = ""
        with contextlib.suppress(Exception):
            url = str(page.url or "")
        return PageInfo(url=url, title=title, status=status, mode=mode, note=note)

    async def _trace(
        self,
        state: _SessionBrowser,
        kind: str,
        *,
        target: str = "",
        locator: Any | None = None,
        preview: str = "",
        **extra: Any,
    ) -> None:
        """把一次真实浏览器动作送到轨迹总线（桌宠可视化用）。

        纯旁路：定位/调用失败一律吞掉，绝不影响浏览器动作本身。payload 带三样东西
        让消费方能"走到真实位置"：视口尺寸、目标元素的视口矩形（`box`）、有头模式
        下视口原点的屏幕坐标（`origin`，无头时为 None，由消费方映射到虚拟舞台）。
        """
        with contextlib.suppress(Exception):
            box: dict[str, float] | None = None
            if locator is not None:
                with contextlib.suppress(Exception):
                    box = _rect_payload(await locator.bounding_box())
            origin: dict[str, float] | None = None
            if not self._headless:
                with contextlib.suppress(Exception):
                    origin = _page_origin(await state.page.evaluate(_JS_PAGE_ORIGIN))
            payload: dict[str, Any] = {
                "target": _clip(target, 120),
                "viewport": {
                    "w": DEFAULT_VIEWPORT_WIDTH,
                    "h": DEFAULT_VIEWPORT_HEIGHT,
                },
                "box": box,
                "origin": origin,
                "preview": _clip(preview, _TRACE_TEXT_LIMIT),
            }
            payload.update(extra)
            publish_trajectory(
                f"browser_{kind}", payload, session_id=state.session_id, source="browser"
            )

    async def navigate(self, session_id: str, url: str, *, mode: str = "tab") -> PageInfo:
        if mode not in {"tab", "background"}:
            raise BrowserError(
                "mode 只接受 tab 或 background。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        target = check_url(url)
        state = await self._ensure_session(session_id, mode)
        await self._trace(state, "navigate", target=target)
        response = await self._goto(state.page, target)
        state.last_used = time.monotonic()
        return await self._page_info(state.page, response, mode=state.mode)

    async def back(self, session_id: str) -> PageInfo:
        state = self._require_session(session_id)
        try:
            response = await state.page.go_back(
                wait_until="domcontentloaded", timeout=self._nav_timeout_ms
            )
        except Exception as exc:
            raise BrowserError(f"后退失败：{_clip(exc, 300)}") from exc
        state.last_used = time.monotonic()
        note = "没有上一页历史，当前页面未变化。" if response is None else ""
        return await self._page_info(state.page, response, mode=state.mode, note=note)

    async def forward(self, session_id: str) -> PageInfo:
        state = self._require_session(session_id)
        try:
            response = await state.page.go_forward(
                wait_until="domcontentloaded", timeout=self._nav_timeout_ms
            )
        except Exception as exc:
            raise BrowserError(f"前进失败：{_clip(exc, 300)}") from exc
        state.last_used = time.monotonic()
        note = "没有下一页历史，当前页面未变化。" if response is None else ""
        return await self._page_info(state.page, response, mode=state.mode, note=note)

    async def reload(self, session_id: str) -> PageInfo:
        state = self._require_session(session_id)
        try:
            response = await state.page.reload(
                wait_until="domcontentloaded", timeout=self._nav_timeout_ms
            )
        except Exception as exc:
            raise BrowserError(f"重新加载失败：{_clip(exc, 300)}") from exc
        state.last_used = time.monotonic()
        return await self._page_info(state.page, response, mode=state.mode)

    # —— 页面采集（快照 / 隐藏读共用）——

    async def _capture_page(self, page: Any, root: str) -> dict[str, Any]:
        try:
            data: Any = await page.evaluate(_JS_SNAPSHOT, root)
        except Exception as exc:
            raise BrowserError(f"读取页面失败：{_clip(exc, 300)}") from exc
        if not isinstance(data, dict):
            raise BrowserError("读取页面失败：页面返回了无法识别的结构。")
        error = data.get("error")
        if error == "bad_root":
            raise BrowserError(
                f"root 选择器无效：{_clip(root, 120)}", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if error == "root_not_found":
            raise BrowserError(f"未找到 root 元素：{_clip(root, 120)}")
        if error == "root_not_unique":
            raise BrowserError(f"root 选择器匹配到 {data.get('count')} 个元素，请使用唯一选择器。")
        raw_links = data.get("links")
        links: list[dict[str, JsonValue]] = []
        if isinstance(raw_links, list):
            for entry in raw_links[:MAX_LINKS]:
                if not isinstance(entry, dict):
                    continue
                links.append(
                    {
                        "text": str(entry.get("text") or ""),
                        "href": str(entry.get("href") or ""),
                    }
                )
        raw_controls = data.get("controls")
        controls: list[dict[str, JsonValue]] = []
        if isinstance(raw_controls, list):
            for entry in raw_controls[:MAX_CONTROLS]:
                if not isinstance(entry, dict):
                    continue
                controls.append(
                    {
                        "tag": str(entry.get("tag") or ""),
                        "type": str(entry.get("type") or ""),
                        "selector": str(entry.get("selector") or ""),
                        "label": str(entry.get("label") or ""),
                        "name": str(entry.get("name") or ""),
                        "disabled": bool(entry.get("disabled")),
                    }
                )
        return {
            "title": _clip(data.get("title") or "", 200),
            "url": str(data.get("url") or ""),
            "text": str(data.get("text") or ""),
            "links": links,
            "controls": controls,
        }

    @staticmethod
    def _remember(state: _SessionBrowser, data: dict[str, Any]) -> str:
        token = uuid.uuid4().hex[:12]
        state.snapshots.appendleft((token, data))
        return token

    @staticmethod
    def _canonical(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)

    @staticmethod
    def _lookup_baseline(state: _SessionBrowser, since: str) -> tuple[str, dict[str, Any]] | None:
        for token, data in state.snapshots:
            if token == since:
                return token, data
        return None

    @staticmethod
    def _changed_fields(data: dict[str, Any], base: dict[str, Any]) -> dict[str, JsonValue]:
        changed: dict[str, JsonValue] = {}
        if data.get("title") != base.get("title"):
            changed["title"] = str(data["title"])
        if data.get("url") != base.get("url"):
            changed["url"] = str(data["url"])
        if data.get("text") != base.get("text"):
            changed["text"] = str(data["text"])[:MAX_CHANGED_TEXT]
        if BrowserRuntime._canonical(data.get("links")) != BrowserRuntime._canonical(
            base.get("links")
        ):
            fresh_links = data.get("links") or []
            changed["links"] = list(fresh_links)[:MAX_CHANGED_ITEMS]
        if BrowserRuntime._canonical(data.get("controls")) != BrowserRuntime._canonical(
            base.get("controls")
        ):
            fresh_controls = data.get("controls") or []
            changed["controls"] = list(fresh_controls)[:MAX_CHANGED_ITEMS]
        return changed

    async def snapshot(
        self,
        session_id: str,
        *,
        mode: str = "summary",
        root: str = "",
        since: str = "",
        cursor: int = 0,
        limit: int = 30,
    ) -> SnapshotResult:
        if mode not in {"summary", "controls", "text", "links", "changes"}:
            raise BrowserError(
                "mode 只接受 summary/controls/text/links/changes。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if cursor < 0 or cursor > 1000:
            raise BrowserError("cursor 必须在 0–1000 之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        if limit < 1 or limit > 30:
            raise BrowserError("limit 必须在 1–30 之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        root = root.strip()
        if len(root) > 300:
            raise BrowserError(
                "root 选择器过长（最多 300 字符）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        since = since.strip()
        if mode == "changes" and not since:
            raise BrowserError(
                "mode=changes 需要 since（上一份快照的 snapshot 标识）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        state = self._require_session(session_id)
        data = await self._capture_page(state.page, root)
        state.last_used = time.monotonic()
        full_text = str(data["text"])
        total_controls = len(data["controls"])
        total_links = len(data["links"])
        title = str(data["title"])
        url = str(data["url"])
        if mode == "changes":
            baseline = self._lookup_baseline(state, since)
            if baseline is None:
                raise BrowserError(
                    "快照基线已失效或不存在，请重新调用 browser_snapshot 获取最新快照。",
                    code=ErrorCode.TOOL_INVALID_ARGUMENTS,
                )
            base_token, base_data = baseline
            if self._canonical(data) == self._canonical(base_data):
                return SnapshotResult(
                    snapshot=base_token,
                    mode="changes",
                    title=title,
                    url=url,
                    total_controls=total_controls,
                    total_links=total_links,
                    unchanged=True,
                    since=base_token,
                )
            token = self._remember(state, data)
            changed = self._changed_fields(data, base_data)
            return SnapshotResult(
                snapshot=token,
                mode="changes",
                title=title,
                url=url,
                total_controls=total_controls,
                total_links=total_links,
                since=base_token,
                changed=changed,
            )
        token = self._remember(state, data)
        if mode == "controls":
            page_items = list(data["controls"][cursor : cursor + limit])
            next_cursor = cursor + limit if cursor + limit < total_controls else None
            return SnapshotResult(
                snapshot=token,
                mode="controls",
                title=title,
                url=url,
                controls=page_items,
                total_controls=total_controls,
                total_links=total_links,
                cursor=cursor,
                limit=limit,
                next_cursor=next_cursor,
            )
        if mode == "links":
            page_links = list(data["links"][cursor : cursor + limit])
            next_cursor = cursor + limit if cursor + limit < total_links else None
            return SnapshotResult(
                snapshot=token,
                mode="links",
                title=title,
                url=url,
                links=page_links,
                total_controls=total_controls,
                total_links=total_links,
                cursor=cursor,
                limit=limit,
                next_cursor=next_cursor,
            )
        max_chars = MAX_SNAPSHOT_TEXT if mode == "text" else MAX_SUMMARY_TEXT
        shown = full_text[:max_chars]
        return SnapshotResult(
            snapshot=token,
            mode=mode,
            title=title,
            url=url,
            text=shown,
            chars=len(shown),
            truncated=len(full_text) > max_chars,
            total_controls=total_controls,
            total_links=total_links,
        )

    # —— 截图 / 关闭 ——

    async def screenshot(self, session_id: str) -> ScreenshotInfo:
        state = self._require_session(session_id)
        try:
            data: Any = await state.page.screenshot(type="png", timeout=self._action_timeout_ms)
        except Exception as exc:
            raise self._action_error("截图", exc) from exc
        if not data:
            raise BrowserError("截图失败：页面返回了空图片。")
        sink = self._attachments
        if sink is None:
            raise BrowserError("截图失败：运行时未配置附件存储。", code=ErrorCode.CONFIG_INVALID)
        try:
            ref = sink.save_png(data)
            absolute_path = sink.absolute(ref)
        except Exception as exc:
            raise BrowserError(f"保存截图失败：{_clip(exc, 200)}") from exc
        width = int(getattr(ref, "width", 0) or 0)
        height = int(getattr(ref, "height", 0) or 0)
        title = ""
        with contextlib.suppress(Exception):
            title = str(await state.page.title() or "")
        url = ""
        with contextlib.suppress(Exception):
            url = str(state.page.url or "")
        state.last_used = time.monotonic()
        return ScreenshotInfo(
            path=str(getattr(ref, "path", "") or ""),
            absolute_path=str(absolute_path),
            media_type="image/png",
            bytes=len(data),
            width=width,
            height=height,
            url=url,
            title=title,
        )

    async def close(self, session_id: str) -> bool:
        state = self._sessions.pop(session_id, None)
        if state is None:
            return False
        with contextlib.suppress(Exception):
            await state.context.close()
        return True

    # —— 交互动作（公开入口先校验参数，再走内部实现）——

    async def _click(self, state: _SessionBrowser, *, selector: str, text: str) -> ActionInfo:
        selector = selector.strip()
        text = text.strip()
        if bool(selector) == bool(text):
            raise BrowserError(
                "selector 与 text 必须二选一（不能同时给或都不给）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if selector:
            locator = await self._unique_locator(state.page, selector)
            target = selector
        else:
            locator, target = await self._locator_by_text(state.page, text)
        await self._trace(state, "click", target=target, locator=locator)
        try:
            await locator.click(timeout=self._action_timeout_ms)
        except Exception as exc:
            raise self._action_error("点击", exc) from exc
        state.last_used = time.monotonic()
        return ActionInfo(action="click", target=target)

    async def click(self, session_id: str, *, selector: str = "", text: str = "") -> ActionInfo:
        state = self._require_session(session_id)
        return await self._click(state, selector=selector, text=text)

    async def _type_text(self, state: _SessionBrowser, *, selector: str, text: str) -> ActionInfo:
        selector = selector.strip()
        if not selector:
            raise BrowserError("selector 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        locator = await self._unique_locator(state.page, selector)
        await self._trace(state, "type", target=selector, locator=locator, preview=text)
        try:
            await locator.fill(text, timeout=self._action_timeout_ms)
            await locator.evaluate("el => el.dispatchEvent(new Event('change', {bubbles: true}))")
        except Exception as exc:
            raise self._action_error("输入", exc) from exc
        state.last_used = time.monotonic()
        # 回执只给字数，不回显输入内容（可能是密码/验证码）。
        return ActionInfo(action="type", target=selector, detail=f"已输入 {len(text)} 个字符")

    async def type_text(self, session_id: str, *, selector: str, text: str) -> ActionInfo:
        state = self._require_session(session_id)
        return await self._type_text(state, selector=selector, text=text)

    async def _press_key(
        self, state: _SessionBrowser, *, key: str, modifiers: Sequence[str]
    ) -> ActionInfo:
        key = key.strip()
        if not key:
            raise BrowserError("key 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        parts: list[str] = []
        for raw in modifiers:
            mapped = _KEY_MODIFIERS.get(str(raw).strip().lower())
            if mapped is not None and mapped not in parts:
                parts.append(mapped)
        parts.append(key)
        combo = "+".join(parts)
        await self._trace(state, "key", target=combo)
        try:
            await state.page.keyboard.press(combo)
        except Exception as exc:
            raise self._action_error("按键", exc) from exc
        state.last_used = time.monotonic()
        return ActionInfo(action="press_key", target=combo)

    async def press_key(
        self, session_id: str, *, key: str, modifiers: Sequence[str] = ()
    ) -> ActionInfo:
        state = self._require_session(session_id)
        return await self._press_key(state, key=key, modifiers=modifiers)

    @staticmethod
    def _describe_wait(*, selector: str, state: str, text: str, url: str) -> str:
        parts: list[str] = []
        if selector:
            label = _WAIT_STATE_LABELS.get(state, "出现")
            parts.append(f"元素 {selector} {label}")
        if text:
            parts.append(f"页面出现文本「{_clip(text, 60)}」")
        if url:
            parts.append(f"地址包含 {url}")
        return "，且".join(parts)

    async def _wait_page(
        self,
        state: _SessionBrowser,
        *,
        selector: str = "",
        state_name: str = "present",
        text: str = "",
        url: str = "",
        timeout_ms: int = 5000,
    ) -> ActionInfo:
        selector = selector.strip()
        if not (selector or text or url):
            raise BrowserError(
                "至少给出 selector / text / url 之一。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if timeout_ms < 200 or timeout_ms > 60_000:
            raise BrowserError(
                "timeout_ms 必须在 200–60000 之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if state_name not in _WAIT_STATE_LABELS:
            raise BrowserError(
                "state 只接受 present/visible/hidden/enabled。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        description = self._describe_wait(selector=selector, state=state_name, text=text, url=url)
        args = {"selector": selector, "state": state_name, "text": text, "url": url}
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            try:
                satisfied = bool(await state.page.evaluate(_JS_WAIT_PROBE, args))
            except Exception as exc:
                raise BrowserError(f"等待条件检查失败：{_clip(exc, 200)}") from exc
            if satisfied:
                state.last_used = time.monotonic()
                return ActionInfo(action="wait", target=description)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserWaitTimeoutError(
                    f"等待超时（{timeout_ms}ms）：未满足条件：{description}。"
                )
            await asyncio.sleep(min(self._wait_poll_s, remaining))

    async def wait(
        self,
        session_id: str,
        *,
        selector: str = "",
        state: str = "present",
        text: str = "",
        url: str = "",
        timeout_ms: int = 5000,
    ) -> ActionInfo:
        session = self._require_session(session_id)
        return await self._wait_page(
            session,
            selector=selector,
            state_name=state,
            text=text,
            url=url,
            timeout_ms=timeout_ms,
        )

    async def _scroll(
        self, state: _SessionBrowser, *, selector: str, by_px: int | None, position: str
    ) -> ScrollInfo:
        selector = selector.strip()
        position = position.strip().lower()
        provided = int(bool(selector)) + int(by_px is not None) + int(bool(position))
        if provided != 1:
            raise BrowserError(
                "selector / by_px / position 必须三选一。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if by_px is not None and by_px == 0:
            raise BrowserError("by_px 不能为 0。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        if position and position not in {"top", "bottom"}:
            raise BrowserError(
                "position 只接受 top 或 bottom。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        args = {"selector": selector, "byPx": by_px, "position": position}
        try:
            result: Any = await state.page.evaluate(_JS_SCROLL, args)
        except Exception as exc:
            raise BrowserError(f"滚动失败：{_clip(exc, 200)}") from exc
        if not isinstance(result, dict) or not result.get("ok"):
            message = result.get("message") if isinstance(result, dict) else "未知原因"
            raise BrowserError(f"滚动失败：{message}")
        state.last_used = time.monotonic()
        if selector:
            target = selector
        elif by_px is not None:
            target = f"{by_px:+d}px"
        else:
            target = position
        await self._trace(state, "scroll", target=target, by_px=by_px, position=position)
        return ScrollInfo(
            scroll_y=int(result.get("scrollY") or 0),
            scroll_height=int(result.get("scrollHeight") or 0),
            target=target,
        )

    async def scroll(
        self,
        session_id: str,
        *,
        selector: str = "",
        by_px: int | None = None,
        position: str = "",
    ) -> ScrollInfo:
        state = self._require_session(session_id)
        return await self._scroll(state, selector=selector, by_px=by_px, position=position)

    async def _hover(self, state: _SessionBrowser, *, selector: str) -> ActionInfo:
        selector = selector.strip()
        if not selector:
            raise BrowserError("selector 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        locator = await self._unique_locator(state.page, selector)
        await self._trace(state, "hover", target=selector, locator=locator)
        try:
            await locator.hover(timeout=self._action_timeout_ms)
        except Exception as exc:
            raise self._action_error("悬停", exc) from exc
        state.last_used = time.monotonic()
        return ActionInfo(action="hover", target=selector)

    async def hover(self, session_id: str, *, selector: str) -> ActionInfo:
        state = self._require_session(session_id)
        return await self._hover(state, selector=selector)

    async def _select(
        self, state: _SessionBrowser, *, selector: str, value: str, label: str
    ) -> ActionInfo:
        selector = selector.strip()
        if not selector:
            raise BrowserError("selector 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        if not value and not label:
            raise BrowserError("value 与 label 至少给一个。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        locator = await self._unique_locator(state.page, selector)
        await self._trace(state, "select", target=selector, locator=locator, preview=label or value)
        try:
            infos: Any = await locator.evaluate(_JS_SELECT_OPTIONS)
        except Exception as exc:
            raise BrowserError(f"读取下拉框选项失败：{_clip(exc, 200)}") from exc
        if infos is None:
            raise BrowserError(
                "该元素不是原生下拉框（自定义下拉请用 browser_click 展开再点子项）。"
            )
        options = (
            [item for item in infos if isinstance(item, dict)] if isinstance(infos, list) else []
        )
        hit: dict[str, Any] | None = None
        if value:
            hit = next((item for item in options if str(item.get("value", "")) == value), None)
        if hit is None and label:
            wanted = label.strip()
            hit = next(
                (item for item in options if str(item.get("label", "")).strip() == wanted),
                None,
            )
            if hit is None:
                hit = next(
                    (item for item in options if wanted in str(item.get("label", ""))),
                    None,
                )
        if hit is None:
            preview = "；".join(
                f"{item.get('value', '')!s}={item.get('label', '')!s}" for item in options[:10]
            )
            raise BrowserError(f"没有匹配的选项（value/label）。可用选项：{preview or '（空）'}")
        try:
            await locator.select_option(value=str(hit.get("value", "")))
        except Exception as exc:
            raise self._action_error("选择选项", exc) from exc
        state.last_used = time.monotonic()
        return ActionInfo(
            action="select",
            target=selector,
            detail=f"已选择「{_clip(hit.get('label', ''), 40)}」（共 {len(options)} 个选项）",
        )

    async def select(
        self, session_id: str, *, selector: str, value: str = "", label: str = ""
    ) -> ActionInfo:
        state = self._require_session(session_id)
        return await self._select(state, selector=selector, value=value, label=label)

    async def evaluate(self, session_id: str, *, script: str) -> Any:
        state = self._require_session(session_id)
        if not script or not script.strip():
            raise BrowserError("script 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        try:
            result: Any = await state.page.evaluate(script)
        except Exception as exc:
            raise BrowserError(f"脚本执行失败：{_clip(exc, 300)}") from exc
        state.last_used = time.monotonic()
        return result

    async def resize(self, session_id: str, *, width: int, height: int) -> None:
        state = self._require_session(session_id)
        if width < 200 or width > 8000 or height < 200 or height > 8000:
            raise BrowserError(
                "视口宽高必须在 200–8000 像素之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        try:
            await state.page.set_viewport_size({"width": width, "height": height})
        except Exception as exc:
            raise BrowserError(f"调整视口失败：{_clip(exc, 200)}") from exc
        state.last_used = time.monotonic()

    # —— 批量步骤 ——

    async def _selector_visible(self, state: _SessionBrowser, selector: str) -> bool:
        try:
            return bool(await state.page.evaluate(_JS_VISIBLE_PROBE, selector))
        except Exception as exc:
            raise BrowserError(f"选择器无效：{_clip(selector, 120)}") from exc

    async def _run_batch_step(
        self, state: _SessionBrowser, step: Mapping[str, Any], index: int
    ) -> dict[str, JsonValue]:
        step_id = str(step.get("id") or f"s{index}")
        action = str(step.get("action") or "")
        selector = str(step.get("selector") or "").strip()
        text = str(step.get("text") or "")
        value = str(step.get("value") or "")
        verify = str(step.get("verify") or "").strip()

        def failed(reason: str) -> dict[str, JsonValue]:
            return {
                "id": step_id,
                "action": action,
                "status": "failed",
                "reason": reason,
            }

        try:
            if action == "wait":
                state_name = str(step.get("state") or "present")
                timeout_ms = step.get("timeout_ms")
                await self._wait_page(
                    state,
                    selector=selector,
                    state_name=state_name,
                    timeout_ms=int(timeout_ms) if isinstance(timeout_ms, int) else 5000,
                )
                return {"id": step_id, "action": action, "status": "verified"}
            if verify:
                if await self._selector_visible(state, verify):
                    return failed(
                        f"验证目标 {verify} 在动作前已可见；verify 必须指向动作后才出现的新元素"
                    )
            if action == "click":
                if selector:
                    await self._click(state, selector=selector, text="")
                elif text:
                    await self._click(state, selector="", text=text)
                else:
                    return failed("click 步骤需要 selector 或 text")
            elif action == "type":
                await self._type_text(state, selector=selector, text=text)
            elif action == "select":
                await self._select(state, selector=selector, value=value, label="")
            elif action == "hover":
                await self._hover(state, selector=selector)
            elif action == "scroll":
                by_px = step.get("by_px")
                await self._scroll(
                    state,
                    selector="",
                    by_px=int(by_px) if isinstance(by_px, int) else None,
                    position="",
                )
            else:
                return failed(f"不支持的批量动作：{action!r}")
            if not verify:
                return {"id": step_id, "action": action, "status": "ok"}
            try:
                await self._wait_page(state, selector=verify, state_name="visible", timeout_ms=3000)
            except BrowserError as exc:
                return failed(exc.message)
            return {"id": step_id, "action": action, "status": "verified"}
        except BrowserError as exc:
            return failed(exc.message)
        except Exception as exc:
            return failed(f"步骤执行异常：{_clip(exc, 200)}")

    async def batch(
        self,
        session_id: str,
        steps: Sequence[Mapping[str, Any]],
        *,
        after: str = "snapshot",
    ) -> BatchResult:
        if after not in {"snapshot", "changes", "none"}:
            raise BrowserError(
                "after 只接受 snapshot / changes / none。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        validate_batch_steps(steps)
        state = self._require_session(session_id)
        baseline: str | None = None
        if after == "changes":
            baseline_data = await self._capture_page(state.page, "")
            baseline = self._remember(state, baseline_data)
        receipts: list[dict[str, JsonValue]] = []
        complete = True
        for index, step in enumerate(steps, start=1):
            receipt = await self._run_batch_step(state, step, index)
            receipts.append(receipt)
            if receipt.get("status") not in {"ok", "verified"}:
                complete = False
                break
        observation: SnapshotResult | None = None
        if complete and after == "snapshot":
            observation = await self.snapshot(session_id, mode="summary")
        elif complete and after == "changes" and baseline is not None:
            observation = await self.snapshot(session_id, mode="changes", since=baseline)
        state.last_used = time.monotonic()
        return BatchResult(complete=complete, steps=receipts, observation=observation)

    # —— 隐藏浏览器只读 ——

    async def hidden_read(
        self, url: str, *, wait_ms: int = 5000, max_chars: int = 12000
    ) -> HiddenReadResult:
        target = check_url(url)
        if urlsplit(target).scheme.lower() not in {"http", "https"}:
            raise BrowserError(
                "hidden_browser_read 只支持 http/https 公网网页。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if wait_ms < 200 or wait_ms > 60_000:
            raise BrowserError(
                "wait_ms 必须在 200–60000 之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if max_chars < 200 or max_chars > 60_000:
            raise BrowserError(
                "max_chars 必须在 200–60000 之间。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        browser = await self._ensure_started()
        started = time.monotonic()
        try:
            context = await browser.new_context(
                viewport={"width": DEFAULT_VIEWPORT_WIDTH, "height": DEFAULT_VIEWPORT_HEIGHT}
            )
        except Exception as exc:
            raise BrowserError(f"创建隐藏浏览器上下文失败：{_clip(exc, 200)}") from exc
        try:
            try:
                page = await context.new_page()
            except Exception as exc:
                raise BrowserError(f"创建隐藏浏览器页面失败：{_clip(exc, 200)}") from exc
            try:
                await page.goto(
                    target,
                    wait_until="domcontentloaded",
                    timeout=max(self._nav_timeout_ms, wait_ms),
                )
            except Exception as exc:
                if _looks_like_timeout(exc):
                    raise BrowserWaitTimeoutError(
                        f"打开网页超时（{max(self._nav_timeout_ms, wait_ms) / 1000:g}s）：{_clip(target, 200)}"
                    ) from exc
                raise BrowserError(f"打开网页失败：{_clip(exc, 300)}") from exc
            deadline = time.monotonic() + wait_ms / 1000.0
            previous: str | None = None
            settled = False
            title = ""
            final_url = target
            text = ""
            raw_links: list[Any] = []
            while True:
                try:
                    data: Any = await page.evaluate(_HIDDEN_READ_JS)
                except Exception as exc:
                    raise BrowserError(f"读取页面失败：{_clip(exc, 200)}") from exc
                if isinstance(data, dict):
                    title = str(data.get("title") or "")
                    final_url = str(data.get("url") or final_url)
                    text = str(data.get("text") or "")
                    raw = data.get("links")
                    raw_links = list(raw) if isinstance(raw, list) else []
                if text.strip() and previous is not None and text == previous:
                    settled = True
                    break
                previous = text
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(self._wait_poll_s, remaining))
            elapsed_ms = int((time.monotonic() - started) * 1000)
            truncated = len(text) > max_chars
            shown = text[:max_chars] if truncated else text
            links: list[str] = []
            for raw in raw_links[:MAX_HIDDEN_LINKS]:
                href = str(raw)
                links.append(
                    href if len(href) <= HIDDEN_LINK_CHARS else href[:HIDDEN_LINK_CHARS] + "…"
                )
            return HiddenReadResult(
                url=final_url,
                title=_clip(title, 200),
                text=shown,
                links=links,
                truncated=truncated,
                settled=settled,
                elapsed_ms=elapsed_ms,
            )
        finally:
            with contextlib.suppress(Exception):
                await context.close()


__all__ = [
    "ACTION_TIMEOUT_MS",
    "MAX_SNAPSHOT_TEXT",
    "MAX_SUMMARY_TEXT",
    "NAV_TIMEOUT_MS",
    "UNTRUSTED",
    "ActionInfo",
    "BatchResult",
    "BrowserError",
    "BrowserRuntime",
    "BrowserUnavailableError",
    "BrowserWaitTimeoutError",
    "HiddenReadResult",
    "PageInfo",
    "ScreenshotInfo",
    "ScrollInfo",
    "SnapshotResult",
    "check_url",
    "playwright_available",
    "validate_batch_steps",
]
