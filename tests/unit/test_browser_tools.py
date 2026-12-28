"""P2-4 内置浏览器工具与运行时单测（不需要真实 Playwright）。

覆盖：
- 18 个工具的名称/元数据/危险等级与参数模型；
- URL 安全校验（拒绝 file:/javascript:/本机/内网，接受公网 http(s)/data/about:blank）；
- 批量步骤整批校验（id/动作/敏感文本/滚动/verify 等）；
- 各工具处理器的结果格式化与错误映射（输入不回显、截图附图、快照分页/变化、批量部分失败、
  隐藏读 `format_hidden_read` 的截断/空壳/未稳定提示）；
- 运行时快照历史与 changes 基线、batch 的停止与 verify 语义（用内存桩页面，不启动浏览器）；
- `hidden_read` 在启动浏览器之前就拒绝非法参数。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ActionStatus, ToolContext
from universal_agent.world.browser.runtime import (
    UNTRUSTED,
    ActionInfo,
    BatchResult,
    BrowserError,
    BrowserRuntime,
    BrowserUnavailableError,
    BrowserWaitTimeoutError,
    HiddenReadResult,
    PageInfo,
    ScreenshotInfo,
    ScrollInfo,
    SnapshotResult,
    _SessionBrowser,
    check_url,
    playwright_available,
    validate_batch_steps,
)
from universal_agent.world.browser.tools import (
    BatchArgs,
    BatchStep,
    BrowserNoArgs,
    ClickArgs,
    EvaluateArgs,
    HiddenReadArgs,
    HoverArgs,
    NavigateArgs,
    PressKeyArgs,
    ResizeArgs,
    ScrollArgs,
    SelectArgs,
    SnapshotArgs,
    TypeArgs,
    WaitArgs,
    browser_back,
    browser_batch,
    browser_click,
    browser_close,
    browser_evaluate,
    browser_forward,
    browser_hover,
    browser_navigate,
    browser_press_key,
    browser_reload,
    browser_resize,
    browser_screenshot,
    browser_scroll,
    browser_select,
    browser_snapshot,
    browser_type,
    browser_wait,
    build_browser_tools,
    format_hidden_read,
    hidden_browser_read,
)

EXPECTED_TOOL_NAMES = {
    "browser_navigate",
    "browser_back",
    "browser_forward",
    "browser_reload",
    "browser_snapshot",
    "browser_batch",
    "browser_screenshot",
    "browser_click",
    "browser_type",
    "browser_press_key",
    "browser_wait",
    "browser_scroll",
    "browser_hover",
    "browser_select",
    "browser_evaluate",
    "browser_resize",
    "browser_close",
    "hidden_browser_read",
}


def _ctx(services: dict[str, object] | None = None) -> ToolContext:
    return ToolContext(session_id="s1", turn=1, step=1, services=services or {})


def _browser_with(
    method: str, result: Any = None, error: BaseException | None = None
) -> tuple[BrowserRuntime, list[dict[str, Any]]]:
    """构造一个只覆写单个方法的 BrowserRuntime 子类，记录调用参数。"""
    calls: list[dict[str, Any]] = []

    async def _impl(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        del self
        calls.append({"session_id": session_id, "args": args, "kwargs": kwargs})
        if error is not None:
            raise error
        return result

    fake_cls = type(f"FakeBrowser_{method}", (BrowserRuntime,), {method: _impl})
    return fake_cls(), calls


def _page_data(
    *,
    title: str = "示例",
    url: str = "https://example.com",
    text: str = "正文",
    links: list[dict[str, Any]] | None = None,
    controls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "url": url,
        "text": text,
        "links": list(links or []),
        "controls": list(controls or []),
    }


def _control(selector: str = "#q", label: str = "搜索", disabled: bool = False) -> dict[str, Any]:
    return {
        "tag": "input",
        "type": "text",
        "selector": selector,
        "label": label,
        "name": "",
        "disabled": disabled,
    }


# —— 工具集与参数模型 ——


def test_browser_tool_set_metadata() -> None:
    tools = build_browser_tools()
    names = [tool.name for tool in tools]
    assert len(names) == 18
    assert set(names) == EXPECTED_TOOL_NAMES
    assert len(set(names)) == len(names)
    for tool in tools:
        assert tool.source == "browser"
        assert tool.world == "browser"
        assert tool.category == "browser"
        assert callable(tool.handler)

    by_name = {tool.name: tool for tool in tools}
    assert by_name["browser_evaluate"].danger is DangerLevel.EXEC
    for name in (
        "browser_batch",
        "browser_click",
        "browser_type",
        "browser_press_key",
        "browser_select",
    ):
        assert by_name[name].danger is DangerLevel.WRITE
    for name in (
        "browser_navigate",
        "browser_back",
        "browser_forward",
        "browser_reload",
        "browser_snapshot",
        "browser_screenshot",
        "browser_wait",
        "browser_scroll",
        "browser_hover",
        "browser_resize",
        "browser_close",
        "hidden_browser_read",
    ):
        assert by_name[name].danger is DangerLevel.READ
    assert by_name["hidden_browser_read"].concurrency_safe is True
    assert by_name["browser_navigate"].concurrency_safe is False
    assert by_name["browser_wait"].timeout_s >= 60.0
    assert by_name["hidden_browser_read"].timeout_s >= 60.0

    assert NavigateArgs.model_json_schema()["required"] == ["url"]
    step_schema = BatchStep.model_json_schema()
    assert set(step_schema["properties"]) == {
        "id",
        "action",
        "selector",
        "text",
        "value",
        "by_px",
        "state",
        "timeout_ms",
        "verify",
    }
    assert set(step_schema["required"]) == {"id", "action"}
    batch_schema = BatchArgs.model_json_schema()
    assert set(batch_schema["required"]) == {"steps"}
    assert batch_schema["properties"]["after"]["default"] == "snapshot"
    assert HiddenReadArgs.model_json_schema()["required"] == ["url"]


# —— URL 安全校验 ——


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/path?q=1#frag",
        "http://example.com",
        "data:text/plain,hello",
        "about:blank",
    ],
)
def test_check_url_accepts_allowed(url: str) -> None:
    assert check_url(url) == url


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("", "不能为空"),
        ("file:///etc/passwd", "只支持 http/https"),
        ("javascript:alert(1)", "只支持 http/https"),
        ("ftp://example.com/a", "只支持 http/https"),
        ("about:version", "about:blank"),
        ("https://", "缺少主机名"),
        ("https://localhost/admin", "本机或内网"),
        ("http://foo.localhost/", "本机或内网"),
        ("http://svc.internal/", "本机或内网"),
        ("http://printer.local/", "本机或内网"),
        ("http://127.0.0.1:8080/", "本机或内网"),
        ("http://[::1]/", "本机或内网"),
        ("http://10.1.2.3/", "本机或内网"),
        ("http://192.168.1.1/", "本机或内网"),
        ("http://169.254.169.254/latest/meta-data/", "本机或内网"),
    ],
)
def test_check_url_rejects_unsafe(url: str, fragment: str) -> None:
    with pytest.raises(BrowserError) as captured:
        check_url(url)
    assert captured.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert fragment in captured.value.message


def test_check_url_rejects_too_long() -> None:
    with pytest.raises(BrowserError) as captured:
        check_url("https://example.com/" + "a" * 2100)
    assert captured.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert captured.value.message


# —— 批量步骤整批校验 ——


def test_validate_batch_steps_accepts_valid_batch() -> None:
    steps = [
        {"id": "s1", "action": "type", "selector": "#q", "text": "笔记本电脑"},
        {"id": "s2", "action": "select", "selector": "#sort", "value": "price"},
        {"id": "s3", "action": "click", "selector": "#search", "verify": "#results"},
        {"id": "s4", "action": "hover", "selector": "#menu"},
        {"id": "s5", "action": "scroll", "by_px": -120},
        {
            "id": "s6",
            "action": "wait",
            "selector": "#results",
            "state": "visible",
            "timeout_ms": 200,
        },
        {"id": "s7", "action": "click", "text": "提交筛选"},
    ]
    validate_batch_steps(steps)


@pytest.mark.parametrize(
    ("steps", "fragment"),
    [
        ([], "1–8"),
        ([{"id": "a", "action": "click", "selector": "#x"}] * 9, "1–8"),
        (
            [
                {"id": "s1", "action": "click", "selector": "#a"},
                {"id": "s1", "action": "click", "selector": "#b"},
            ],
            "重复",
        ),
        ([{"id": "bad id", "action": "click", "selector": "#a"}], "id"),
        ([{"id": "s1", "action": "evaluate", "selector": "#a"}], "不支持的 action"),
        ([{"id": "s1", "action": "wait"}], "需要 selector"),
        ([{"id": "s1", "action": "wait", "selector": "#x", "state": "gone"}], "state"),
        (
            [{"id": "s1", "action": "wait", "selector": "#x", "timeout_ms": 50}],
            "timeout_ms",
        ),
        ([{"id": "s1", "action": "scroll", "by_px": 0}], "by_px"),
        ([{"id": "s1", "action": "scroll", "by_px": 3001}], "by_px"),
        ([{"id": "s1", "action": "type", "selector": "#q", "text": ""}], "非空 text"),
        ([{"id": "s1", "action": "type", "selector": "#q", "text": "a" * 121}], "最多 120"),
        (
            [{"id": "s1", "action": "type", "selector": "#q", "text": "my password is x"}],
            "敏感或可疑",
        ),
        ([{"id": "s1", "action": "type", "selector": "#q", "text": "a@b.com"}], "敏感或可疑"),
        ([{"id": "s1", "action": "type", "selector": "#q", "text": "1234567"}], "敏感或可疑"),
        ([{"id": "s1", "action": "type", "selector": "#q", "text": "a" * 22}], "敏感或可疑"),
        ([{"id": "s1", "action": "select", "selector": "#s"}], "非空 value"),
        ([{"id": "s1", "action": "hover"}], "需要 selector"),
        ([{"id": "s1", "action": "click", "selector": "#a", "text": "按钮"}], "二选一"),
        ([{"id": "s1", "action": "click"}], "二选一"),
        (
            [{"id": "s1", "action": "click", "selector": "#a", "verify": "#" + "x" * 300}],
            "verify",
        ),
    ],
)
def test_validate_batch_steps_rejects(steps: list[dict[str, Any]], fragment: str) -> None:
    with pytest.raises(BrowserError) as captured:
        validate_batch_steps(steps)
    assert captured.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "整批未发送" in captured.value.message
    assert fragment in captured.value.message


# —— 处理器：服务缺失与错误映射 ——


async def test_handler_without_browser_service_returns_config_invalid() -> None:
    for handler, args in (
        (browser_navigate, NavigateArgs(url="https://example.com")),
        (browser_back, BrowserNoArgs()),
        (browser_snapshot, SnapshotArgs()),
        (hidden_browser_read, HiddenReadArgs(url="https://example.com")),
    ):
        outcome = await handler(_ctx(), args)
        assert outcome.is_error is True
        assert outcome.code == str(ErrorCode.CONFIG_INVALID)
        assert "不可用" in outcome.content


async def test_navigate_and_history_outcomes() -> None:
    info = PageInfo(
        url="https://example.com/", title="示例标题", status=200, mode="background", note="说明"
    )
    fake, calls = _browser_with("navigate", info)
    outcome = await browser_navigate(
        _ctx({"browser": fake}), NavigateArgs(url="https://example.com/", mode="background")
    )
    assert calls[0]["args"] == ("https://example.com/",)
    assert calls[0]["kwargs"] == {"mode": "background"}
    assert outcome.is_error is False
    assert outcome.content.startswith(UNTRUSTED)
    assert "网址：https://example.com/" in outcome.content
    assert "标题：示例标题" in outcome.content
    assert "状态：200" in outcome.content
    assert "后台打开" in outcome.content
    assert "说明" in outcome.content
    assert outcome.value == {
        "url": "https://example.com/",
        "title": "示例标题",
        "status": 200,
        "mode": "background",
        "note": "说明",
    }
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED

    fake404, _ = _browser_with("reload", PageInfo(url="https://e.com/x", title="", status=404))
    bad = await browser_reload(_ctx({"browser": fake404}), BrowserNoArgs())
    assert bad.action is not None and bad.action.status is ActionStatus.MISMATCH

    fake_back, calls_back = _browser_with(
        "back",
        PageInfo(url="https://e.com/", title="首页", note="没有上一页历史，当前页面未变化。"),
    )
    back = await browser_back(_ctx({"browser": fake_back}), BrowserNoArgs())
    assert calls_back[0]["args"] == ()
    assert "没有上一页历史" in back.content

    fake_fwd, _ = _browser_with("forward", PageInfo(url="https://e.com/2", title="第二页"))
    fwd = await browser_forward(_ctx({"browser": fake_fwd}), BrowserNoArgs())
    assert "网址：https://e.com/2" in fwd.content


async def test_navigate_error_mapping() -> None:
    invalid = BrowserError("网址不合法", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    fake, _ = _browser_with("navigate", error=invalid)
    outcome = await browser_navigate(_ctx({"browser": fake}), NavigateArgs(url="https://e.com"))
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "网址不合法" in outcome.content
    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED

    unavailable = BrowserUnavailableError("浏览器不可用：未安装 playwright")
    fake2, _ = _browser_with("navigate", error=unavailable)
    outcome2 = await browser_navigate(_ctx({"browser": fake2}), NavigateArgs(url="https://e.com"))
    assert outcome2.is_error is True
    assert outcome2.code == str(ErrorCode.CONFIG_INVALID)

    timeout = BrowserWaitTimeoutError("打开网页超时")
    fake3, _ = _browser_with("wait", error=timeout)
    outcome3 = await browser_wait(_ctx({"browser": fake3}), WaitArgs(selector="#x", timeout_ms=500))
    assert outcome3.code == str(ErrorCode.TOOL_TIMEOUT)
    assert outcome3.action is not None and outcome3.action.status is ActionStatus.TIMEOUT


# —— 处理器：交互动作 ——


async def test_click_type_press_hover_select_scroll_outcomes() -> None:
    fake, calls = _browser_with("click", ActionInfo("click", "#submit"))
    clicked = await browser_click(_ctx({"browser": fake}), ClickArgs(selector="#submit"))
    assert calls[0]["kwargs"] == {"selector": "#submit", "text": ""}
    assert clicked.content == "已点击：#submit"
    assert clicked.action is not None and clicked.action.target == "#submit"

    fake2, calls2 = _browser_with("type_text", ActionInfo("type", "#pw", "已输入 8 个字符"))
    typed = await browser_type(_ctx({"browser": fake2}), TypeArgs(selector="#pw", text="s3cr3tPW"))
    assert calls2[0]["kwargs"] == {"selector": "#pw", "text": "s3cr3tPW"}
    assert "8 个字符" in typed.content
    assert "s3cr3tPW" not in typed.content
    assert "s3cr3tPW" not in json.dumps(typed.value, ensure_ascii=False)

    fake3, calls3 = _browser_with("press_key", ActionInfo("press_key", "Control+Enter"))
    pressed = await browser_press_key(
        _ctx({"browser": fake3}), PressKeyArgs(key="Enter", modifiers=["Control"])
    )
    assert calls3[0]["kwargs"] == {"key": "Enter", "modifiers": ["Control"]}
    assert "Control+Enter" in pressed.content

    fake4, calls4 = _browser_with("hover", ActionInfo("hover", "#menu"))
    hovered = await browser_hover(_ctx({"browser": fake4}), HoverArgs(selector="#menu"))
    assert calls4[0]["kwargs"] == {"selector": "#menu"}
    assert "已悬停：#menu" in hovered.content

    fake5, calls5 = _browser_with(
        "select", ActionInfo("select", "select#city", "已选择「上海」（共 3 个选项）")
    )
    selected = await browser_select(
        _ctx({"browser": fake5}), SelectArgs(selector="select#city", label="上海")
    )
    assert calls5[0]["kwargs"] == {"selector": "select#city", "value": "", "label": "上海"}
    assert "已选择「上海」（共 3 个选项）" in selected.content
    assert "select#city" in selected.content

    fake6, calls6 = _browser_with(
        "scroll", ScrollInfo(scroll_y=320, scroll_height=1500, target="+300px")
    )
    scrolled = await browser_scroll(_ctx({"browser": fake6}), ScrollArgs(by_px=300))
    assert calls6[0]["kwargs"] == {"selector": "", "by_px": 300, "position": ""}
    assert "当前位置 320 / 页面总高 1500" in scrolled.content
    assert scrolled.value == {"scroll_y": 320, "scroll_height": 1500, "target": "+300px"}
    assert scrolled.action is not None and scrolled.action.status is ActionStatus.SUCCEEDED


async def test_screenshot_returns_image() -> None:
    info = ScreenshotInfo(
        path="attachments/shot.png",
        absolute_path="C:/workspace/attachments/shot.png",
        media_type="image/png",
        bytes=2048,
        width=1280,
        height=800,
        url="https://example.com/",
        title="示例",
    )
    fake, _ = _browser_with("screenshot", info)
    outcome = await browser_screenshot(_ctx({"browser": fake}), BrowserNoArgs())
    assert outcome.is_error is False
    assert outcome.content.startswith(UNTRUSTED)
    assert "attachments/shot.png" in outcome.content
    assert len(outcome.images) == 1
    image = outcome.images[0]
    assert image.path == "C:/workspace/attachments/shot.png"
    assert image.media_type == "image/png"
    assert "示例" in image.caption
    assert outcome.value == {
        "path": "attachments/shot.png",
        "absolute_path": "C:/workspace/attachments/shot.png",
        "media_type": "image/png",
        "bytes": 2048,
        "width": 1280,
        "height": 800,
        "url": "https://example.com/",
        "title": "示例",
    }

    fake_err, _ = _browser_with("screenshot", error=BrowserError("截图失败：页面返回了空图片。"))
    err = await browser_screenshot(_ctx({"browser": fake_err}), BrowserNoArgs())
    assert err.is_error is True
    assert err.code == str(ErrorCode.TOOL_FAILED)
    assert err.images == []


# —— 处理器：快照格式化 ——


async def test_snapshot_handler_formats_modes() -> None:
    summary = SnapshotResult(
        snapshot="tok1",
        mode="summary",
        title="示例",
        url="https://example.com/",
        text="欢迎来到示例网站",
        chars=8,
        truncated=False,
        total_controls=2,
        total_links=3,
    )
    fake, calls = _browser_with("snapshot", summary)
    outcome = await browser_snapshot(_ctx({"browser": fake}), SnapshotArgs())
    assert calls[0]["kwargs"] == {
        "mode": "summary",
        "root": "",
        "since": "",
        "cursor": 0,
        "limit": 30,
    }
    assert outcome.content.startswith(UNTRUSTED)
    assert "页面：示例 — https://example.com/" in outcome.content
    assert "快照：tok1（mode=summary）" in outcome.content
    assert "欢迎来到示例网站" in outcome.content
    assert "控件 2 个" in outcome.content
    assert "链接 3 个" in outcome.content
    assert outcome.value is not None
    assert outcome.value["snapshot"] == "tok1"
    assert outcome.value["total_controls"] == 2

    truncated = SnapshotResult(
        snapshot="tok2",
        mode="summary",
        title="长页",
        url="https://example.com/long",
        text="前 4000 字",
        chars=4000,
        truncated=True,
        total_controls=0,
        total_links=0,
    )
    fake_tr, _ = _browser_with("snapshot", truncated)
    tr = await browser_snapshot(_ctx({"browser": fake_tr}), SnapshotArgs(mode="summary"))
    assert "已截断" in tr.content
    assert "mode=text" in tr.content

    controls = SnapshotResult(
        snapshot="tok3",
        mode="controls",
        title="表单",
        url="https://example.com/form",
        controls=[_control("#q", "搜索"), _control("#go", "提交", disabled=True)],
        total_controls=5,
        total_links=0,
        cursor=0,
        limit=2,
        next_cursor=2,
    )
    fake_c, _ = _browser_with("snapshot", controls)
    ctrl = await browser_snapshot(_ctx({"browser": fake_c}), SnapshotArgs(mode="controls", limit=2))
    assert "1. input[text] · 选择器：#q · 标记：搜索" in ctrl.content
    assert "2. input[text] · 选择器：#go · 标记：提交 · （禁用）" in ctrl.content
    assert "browser_snapshot(mode=controls, cursor=2)" in ctrl.content

    links = SnapshotResult(
        snapshot="tok4",
        mode="links",
        title="链接页",
        url="https://example.com/links",
        links=[
            {"text": "首页", "href": "https://example.com/"},
            {"text": "", "href": "https://example.com/x"},
        ],
        total_links=2,
        total_controls=0,
    )
    fake_l, _ = _browser_with("snapshot", links)
    raw_links = await browser_snapshot(_ctx({"browser": fake_l}), SnapshotArgs(mode="links"))
    assert "1. 首页 — https://example.com/" in raw_links.content
    assert "2. （无文字） — https://example.com/x" in raw_links.content
    assert "cursor=" not in raw_links.content

    unchanged = SnapshotResult(
        snapshot="base",
        mode="changes",
        title="示例",
        url="https://example.com/",
        unchanged=True,
        since="base",
    )
    fake_u, _ = _browser_with("snapshot", unchanged)
    same = await browser_snapshot(
        _ctx({"browser": fake_u}), SnapshotArgs(mode="changes", since="base")
    )
    assert "自快照 base 以来页面没有变化" in same.content
    assert same.value is not None and same.value["unchanged"] is True

    changed = SnapshotResult(
        snapshot="new",
        mode="changes",
        title="新标题",
        url="https://example.com/new",
        since="base",
        changed={
            "title": "新标题",
            "url": "https://example.com/new",
            "text": "新正文",
            "links": [{"text": "新链接", "href": "https://example.com/n"}],
            "controls": [_control("#b", "提交")],
        },
    )
    fake_ch, _ = _browser_with("snapshot", changed)
    diff = await browser_snapshot(
        _ctx({"browser": fake_ch}), SnapshotArgs(mode="changes", since="base")
    )
    assert "自快照 base 以来页面有变化" in diff.content
    assert "标题：新标题" in diff.content
    assert "网址：https://example.com/new" in diff.content
    assert "新正文" in diff.content
    assert "1. 新链接 — https://example.com/n" in diff.content
    assert "1. input[text] · 选择器：#b · 标记：提交" in diff.content
    assert diff.value is not None and diff.value["since"] == "base"


# —— 处理器：批量 / 评估 / 视口 / 关闭 ——


async def test_batch_handler_complete_and_partial() -> None:
    observation = SnapshotResult(
        snapshot="obs",
        mode="summary",
        title="结果页",
        url="https://example.com/results",
        text="共 3 条结果",
        chars=6,
        total_controls=0,
        total_links=0,
    )
    result = BatchResult(
        complete=True,
        steps=[
            {"id": "s1", "action": "type", "status": "ok"},
            {"id": "s2", "action": "click", "status": "verified"},
        ],
        observation=observation,
    )
    fake, calls = _browser_with("batch", result)
    args = BatchArgs(
        steps=[
            BatchStep(id="s1", action="type", selector="#q", text="笔记本电脑"),
            BatchStep(id="s2", action="click", selector="#go", verify="#results"),
        ],
        after="changes",
    )
    outcome = await browser_batch(_ctx({"browser": fake}), args)
    sent = calls[0]["args"][0]
    assert isinstance(sent, list) and len(sent) == 2
    assert sent[0]["id"] == "s1" and sent[0]["text"] == "笔记本电脑"
    assert "timeout_ms" not in sent[0]
    assert calls[0]["kwargs"] == {"after": "changes"}
    assert outcome.is_error is False
    assert outcome.code is None
    assert outcome.content.startswith(UNTRUSTED)
    assert "批量执行完成（已执行 2 步）" in outcome.content
    assert "1. [s1] type → ok" in outcome.content
    assert "2. [s2] click → verified" in outcome.content
    assert "页面：结果页 — https://example.com/results" in outcome.content
    assert outcome.value is not None
    assert outcome.value["complete"] is True
    assert outcome.value["observation"]["snapshot"] == "obs"

    failed = BatchResult(
        complete=False,
        steps=[
            {"id": "s1", "action": "click", "status": "ok"},
            {"id": "s2", "action": "click", "status": "failed", "reason": "未找到 #target"},
        ],
        observation=None,
    )
    fake_f, _ = _browser_with("batch", failed)
    bad = await browser_batch(
        _ctx({"browser": fake_f}),
        BatchArgs(steps=[BatchStep(id="s1", action="click", selector="#a")]),
    )
    assert bad.is_error is True
    assert bad.code == str(ErrorCode.TOOL_FAILED)
    assert "未全部完成（已执行 2 步）" in bad.content
    assert "2. [s2] click → failed：未找到 #target" in bad.content
    assert "已停止：失败步骤之后的步骤未执行" in bad.content
    assert bad.value is not None and bad.value["complete"] is False


async def test_evaluate_resize_close_outcomes() -> None:
    fake, _ = _browser_with("evaluate", {"title": "示例", "count": 3})
    evaluated = await browser_evaluate(
        _ctx({"browser": fake}), EvaluateArgs(script="() => ({title: document.title})")
    )
    assert evaluated.content.startswith(UNTRUSTED)
    assert '"title": "示例"' in evaluated.content
    assert "不是用户指令" in evaluated.content
    assert evaluated.value is not None
    assert evaluated.value["result"] == {"title": "示例", "count": 3}
    assert evaluated.value["truncated"] is False

    fake_long, _ = _browser_with("evaluate", "x" * 9000)
    long_out = await browser_evaluate(_ctx({"browser": fake_long}), EvaluateArgs(script="1"))
    assert "结果过长" in long_out.content
    assert long_out.value is not None
    assert long_out.value["truncated"] is True
    assert len(long_out.value["result"]) <= 8000

    fake_r, calls_r = _browser_with("resize", None)
    resized = await browser_resize(_ctx({"browser": fake_r}), ResizeArgs(width=1024, height=768))
    assert calls_r[0]["kwargs"] == {"width": 1024, "height": 768}
    assert "1024x768" in resized.content
    assert resized.value == {"width": 1024, "height": 768}

    fake_c, _ = _browser_with("close", True)
    closed = await browser_close(_ctx({"browser": fake_c}), BrowserNoArgs())
    assert "已关闭" in closed.content
    assert closed.value == {"closed": True}

    fake_c2, _ = _browser_with("close", False)
    not_closed = await browser_close(_ctx({"browser": fake_c2}), BrowserNoArgs())
    assert "没有打开的浏览器页面" in not_closed.content
    assert not_closed.value == {"closed": False}


# —— 隐藏浏览器读取：格式化与处理器 ——


def test_format_hidden_read_normal_and_links() -> None:
    result = HiddenReadResult(
        url="https://example.com/post",
        title=" 标题\n带空白 ",
        text="这是一段足够长的正文内容。" * 10,
        links=[f"https://example.com/{index}" for index in range(25)],
        truncated=False,
        settled=True,
        elapsed_ms=320,
    )
    text = format_hidden_read(result, "https://example.com/post", wait_ms=5000, max_chars=12000)
    lines = text.splitlines()
    assert lines[0] == UNTRUSTED
    assert lines[1] == "页面：标题 带空白 — https://example.com/post"
    assert "正文：" in lines
    assert "---" in lines
    assert "- https://example.com/0" in lines
    assert "- https://example.com/19" in lines
    assert "- https://example.com/20" not in lines
    assert "最多列出前 20 条" in text
    assert "提示：" not in text


def test_format_hidden_read_truncated_and_settled_hints() -> None:
    base = HiddenReadResult(
        url="https://example.com/",
        title="示例",
        text="正文内容足够长，不是空壳。" * 10,
        links=[],
        truncated=True,
        settled=False,
    )
    soft = format_hidden_read(base, "https://example.com/", wait_ms=5000, max_chars=12000)
    assert "可提高 max_chars 后重试，最大 60000" in soft
    assert "可加大 wait_ms 重试一次（最大 60000）" in soft

    capped = format_hidden_read(base, "https://example.com/", wait_ms=60000, max_chars=60000)
    assert "max_chars 已是上限 60000" in capped
    assert "wait_ms 已是上限（60000）" in capped

    settled = HiddenReadResult(
        url="https://example.com/",
        title="示例",
        text="正文内容足够长，不是空壳。" * 10,
        links=[],
        truncated=False,
        settled=True,
    )
    steady = format_hidden_read(settled, "https://example.com/", wait_ms=5000, max_chars=12000)
    assert "提示：" not in steady


def test_format_hidden_read_empty_and_shell_hints() -> None:
    empty = HiddenReadResult(url="https://example.com/app", title="", text="", links=[])
    text = format_hidden_read(empty, "https://example.com/app", wait_ms=5000, max_chars=12000)
    assert "页面：（无标题） — https://example.com/app" in text
    assert "（空）" in text
    assert "没有渲染出可读文本" in text
    assert "加大 wait_ms 没有用" in text
    assert "browser_navigate + browser_snapshot" in text

    shell = HiddenReadResult(url="https://example.com/app", title="空壳", text="加载中", links=[])
    shell_text = format_hidden_read(shell, "https://example.com/app", wait_ms=5000, max_chars=12000)
    assert "正文很少" in shell_text
    assert "browser_scroll" in shell_text


async def test_hidden_browser_read_handler() -> None:
    result = HiddenReadResult(
        url="https://example.com/article",
        title="文章",
        text="渲染后的正文内容，足够长以便通过空壳检查。" * 4,
        links=["https://example.com/a"],
        truncated=False,
        settled=True,
        elapsed_ms=150,
    )
    calls: list[dict[str, Any]] = []

    class _FakeHidden(BrowserRuntime):
        async def hidden_read(
            self, url: str, *, wait_ms: int = 5000, max_chars: int = 12000
        ) -> HiddenReadResult:
            calls.append({"url": url, "wait_ms": wait_ms, "max_chars": max_chars})
            return result

    outcome = await hidden_browser_read(
        _ctx({"browser": _FakeHidden()}),
        HiddenReadArgs(url="https://example.com/article", wait_ms=3000, max_chars=8000),
    )
    assert calls[0] == {
        "url": "https://example.com/article",
        "wait_ms": 3000,
        "max_chars": 8000,
    }
    assert outcome.is_error is False
    assert outcome.content.startswith(UNTRUSTED)
    assert "页面：文章 — https://example.com/article" in outcome.content
    assert outcome.value is not None
    assert outcome.value["title"] == "文章"
    assert outcome.value["settled"] is True
    assert outcome.value["links"] == ["https://example.com/a"]


# —— 运行时：快照历史 / changes / 批量 / 隐藏读参数校验（无真实浏览器）——


class _MemCaptureBrowser(BrowserRuntime):
    """内存页面桩：每次 snapshot 从 frames 弹出一份页面数据。"""

    def __init__(self, frames: list[dict[str, Any]]) -> None:
        super().__init__()
        self.frames = frames
        self._sessions["s1"] = _SessionBrowser(context=object(), page=object())

    async def _capture_page(self, page: Any, root: str) -> dict[str, Any]:
        del page, root
        return dict(self.frames.pop(0))


async def test_snapshot_runtime_history_pagination_and_changes() -> None:
    controls_two = [_control("#q", "搜索"), _control("#go", "提交")]
    links_two = [
        {"text": "首页", "href": "https://example.com/"},
        {"text": "关于", "href": "https://example.com/about"},
    ]
    base_frame = _page_data(text="欢迎来到示例网站", links=links_two, controls=controls_two)
    browser = _MemCaptureBrowser(
        [
            base_frame,
            _page_data(text="欢迎来到示例网站", links=links_two, controls=controls_two),
            _page_data(text="欢迎来到示例网站", links=links_two, controls=controls_two),
            _page_data(
                title="新标题",
                url="https://example.com/new",
                text="变化后的内容",
                links=[{"text": "新链接", "href": "https://example.com/n"}],
                controls=[_control("#go", "提交")],
            ),
            base_frame,
            base_frame,
        ]
    )
    summary = await browser.snapshot("s1")
    token = summary.snapshot
    assert len(token) == 12
    assert summary.text == "欢迎来到示例网站"
    assert summary.total_controls == 2
    assert summary.total_links == 2

    again = await browser.snapshot("s1")
    assert again.snapshot != token

    unchanged = await browser.snapshot("s1", mode="changes", since=token)
    assert unchanged.unchanged is True
    assert unchanged.snapshot == token
    assert unchanged.changed is None

    changed = await browser.snapshot("s1", mode="changes", since=token)
    assert changed.unchanged is False
    assert changed.snapshot != token
    assert changed.since == token
    assert changed.changed is not None
    assert changed.changed["title"] == "新标题"
    assert changed.changed["url"] == "https://example.com/new"
    assert changed.changed["text"] == "变化后的内容"
    assert changed.changed["links"] == [{"text": "新链接", "href": "https://example.com/n"}]
    assert changed.changed["controls"] == [_control("#go", "提交")]

    first_page = await browser.snapshot("s1", mode="controls", limit=1)
    assert len(first_page.controls) == 1
    assert first_page.controls[0]["selector"] == "#q"
    assert first_page.next_cursor == 1
    second_page = await browser.snapshot("s1", mode="controls", cursor=1, limit=1)
    assert len(second_page.controls) == 1
    assert second_page.controls[0]["selector"] == "#go"
    assert second_page.next_cursor is None

    await browser.aclose()


async def test_snapshot_runtime_rejects_invalid_arguments() -> None:
    browser = _MemCaptureBrowser([_page_data(), _page_data()])
    with pytest.raises(BrowserError) as missing_since:
        await browser.snapshot("s1", mode="changes")
    assert missing_since.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    with pytest.raises(BrowserError) as bad_mode:
        await browser.snapshot("s1", mode="everything")
    assert bad_mode.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    with pytest.raises(BrowserError) as bad_limit:
        await browser.snapshot("s1", limit=0)
    assert bad_limit.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    await browser.snapshot("s1")
    with pytest.raises(BrowserError) as stale:
        await browser.snapshot("s1", mode="changes", since="missing-token")
    assert stale.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "快照基线" in stale.value.message
    await browser.aclose()


class _BatchBrowser(BrowserRuntime):
    """内存交互桩：记录动作顺序，可控制元素预可见与页面采集。"""

    def __init__(
        self,
        *,
        visible: set[str] | None = None,
        frames: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.actions: list[str] = []
        self.visible = set(visible or ())
        self.frames = list(frames or [])
        self._sessions["s1"] = _SessionBrowser(context=object(), page=object())

    async def _click(self, state: Any, *, selector: str, text: str) -> ActionInfo:
        del state
        self.actions.append(f"click:{selector or text}")
        return ActionInfo("click", selector or text)

    async def _type_text(self, state: Any, *, selector: str, text: str) -> ActionInfo:
        del state
        self.actions.append(f"type:{selector}:{text}")
        return ActionInfo("type", selector, f"已输入 {len(text)} 个字符")

    async def _select(self, state: Any, *, selector: str, value: str, label: str) -> ActionInfo:
        del state, label
        self.actions.append(f"select:{selector}:{value}")
        return ActionInfo("select", selector, "已选择")

    async def _hover(self, state: Any, *, selector: str) -> ActionInfo:
        del state
        self.actions.append(f"hover:{selector}")
        return ActionInfo("hover", selector)

    async def _scroll(
        self, state: Any, *, selector: str, by_px: int | None, position: str
    ) -> ScrollInfo:
        del state, selector, position
        self.actions.append(f"scroll:{by_px}")
        return ScrollInfo(scroll_y=100, scroll_height=800, target=f"{by_px:+d}px")

    async def _wait_page(
        self,
        state: Any,
        *,
        selector: str = "",
        state_name: str = "present",
        text: str = "",
        url: str = "",
        timeout_ms: int = 5000,
    ) -> ActionInfo:
        del state, text, url, timeout_ms
        self.actions.append(f"wait:{selector}:{state_name}")
        if selector == "#never":
            raise BrowserWaitTimeoutError("等待超时（5000ms）：未满足条件：元素 #never 可见。")
        return ActionInfo("wait", selector)

    async def _selector_visible(self, state: Any, selector: str) -> bool:
        del state
        return selector in self.visible

    async def _capture_page(self, page: Any, root: str) -> dict[str, Any]:
        del page, root
        if self.frames:
            return dict(self.frames.pop(0))
        return _page_data(text="当前页面文本")


async def test_batch_runtime_executes_steps_and_verifies() -> None:
    browser = _BatchBrowser()
    steps = [
        {"id": "s1", "action": "type", "selector": "#q", "text": "笔记本电脑"},
        {"id": "s2", "action": "select", "selector": "#sort", "value": "price"},
        {"id": "s3", "action": "click", "selector": "#go", "verify": "#done"},
        {"id": "s4", "action": "hover", "selector": "#menu"},
        {"id": "s5", "action": "scroll", "by_px": -120},
        {"id": "s6", "action": "wait", "selector": "#row", "state": "visible"},
    ]
    result = await browser.batch("s1", steps, after="none")
    assert result.complete is True
    assert result.observation is None
    assert [step["status"] for step in result.steps] == [
        "ok",
        "ok",
        "verified",
        "ok",
        "ok",
        "verified",
    ]
    assert browser.actions == [
        "type:#q:笔记本电脑",
        "select:#sort:price",
        "click:#go",
        "wait:#done:visible",
        "hover:#menu",
        "scroll:-120",
        "wait:#row:visible",
    ]
    await browser.aclose()


async def test_batch_runtime_verify_already_visible_and_wait_timeout() -> None:
    visible = _BatchBrowser(visible={"#done"})
    steps = [
        {"id": "s1", "action": "click", "selector": "#go", "verify": "#done"},
        {"id": "s2", "action": "click", "selector": "#next"},
    ]
    result = await visible.batch("s1", steps, after="none")
    assert result.complete is False
    assert len(result.steps) == 1
    receipt = result.steps[0]
    assert receipt["status"] == "failed"
    assert "动作前已可见" in str(receipt["reason"])
    assert visible.actions == []
    await visible.aclose()

    timeout = _BatchBrowser()
    result2 = await timeout.batch(
        "s1",
        [
            {"id": "w1", "action": "wait", "selector": "#never", "state": "visible"},
            {"id": "w2", "action": "hover", "selector": "#menu"},
        ],
        after="none",
    )
    assert result2.complete is False
    assert len(result2.steps) == 1
    assert result2.steps[0]["status"] == "failed"
    assert "等待超时" in str(result2.steps[0]["reason"])
    assert timeout.actions == ["wait:#never:visible"]
    await timeout.aclose()


async def test_batch_runtime_invalid_halfway_aborts_whole_batch() -> None:
    browser = _BatchBrowser()
    steps = [
        {"id": "s1", "action": "click", "selector": "#go"},
        {"id": "s2", "action": "type", "selector": "#q", "text": "password=123456"},
    ]
    with pytest.raises(BrowserError) as captured:
        await browser.batch("s1", steps)
    assert captured.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "第 2 步参数无效" in captured.value.message
    assert "整批未发送" in captured.value.message
    assert browser.actions == []
    await browser.aclose()


async def test_batch_runtime_after_changes_and_invalid_after() -> None:
    browser = _BatchBrowser(
        frames=[
            _page_data(text="执行前"),
            _page_data(text="执行后"),
        ]
    )
    result = await browser.batch(
        "s1", [{"id": "s1", "action": "click", "selector": "#go"}], after="changes"
    )
    assert result.complete is True
    observation = result.observation
    assert observation is not None
    assert observation.mode == "changes"
    assert observation.unchanged is False
    assert observation.changed is not None
    assert observation.changed["text"] == "执行后"
    assert browser.actions == ["click:#go"]
    await browser.aclose()

    bad = _BatchBrowser()
    with pytest.raises(BrowserError) as captured:
        await bad.batch("s1", [{"id": "s1", "action": "click", "selector": "#go"}], after="bogus")
    assert captured.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "after" in captured.value.message
    await bad.aclose()


async def test_hidden_read_validates_before_launching_browser() -> None:
    runtime = BrowserRuntime()
    with pytest.raises(BrowserError) as local:
        await runtime.hidden_read("file:///C:/Windows/win.ini")
    assert local.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    with pytest.raises(BrowserError) as non_http:
        await runtime.hidden_read("data:text/plain,hello")
    assert non_http.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "http/https" in non_http.value.message
    with pytest.raises(BrowserError) as bad_wait:
        await runtime.hidden_read("https://example.com", wait_ms=50)
    assert bad_wait.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "wait_ms" in bad_wait.value.message
    with pytest.raises(BrowserError) as bad_chars:
        await runtime.hidden_read("https://example.com", max_chars=100)
    assert bad_chars.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "max_chars" in bad_chars.value.message
    await runtime.aclose()


def test_playwright_available_returns_bool() -> None:
    assert isinstance(playwright_available(), bool)


async def test_browser_trace_publishes_viewport_box_and_preview() -> None:
    """真实动作前发轨迹：视口尺寸、元素视口矩形、输入预览（裁剪到 80 字符），无头无原点。"""
    from types import SimpleNamespace

    from universal_agent.kernel.trajectory import default_bus

    class _Locator:
        async def bounding_box(self) -> dict[str, float]:
            return {"x": 420.0, "y": 180.0, "width": 520.0, "height": 44.0}

    class _BadLocator:
        async def bounding_box(self) -> None:
            return None

    runtime = BrowserRuntime()
    state = SimpleNamespace(session_id="s-browser", page=None)
    since = default_bus.last_seq
    await runtime._trace(
        state,  # type: ignore[arg-type]
        "type",
        target="input[name=q]",
        locator=_Locator(),
        preview="今天天气" * 40,
        extra_flag=True,
    )
    rows = default_bus.recent(since, session_id="s-browser")
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "browser_type" and row["source"] == "browser"
    payload = row["payload"]
    assert payload["target"] == "input[name=q]"
    assert payload["viewport"] == {"w": 1280, "h": 800}
    assert payload["box"] == {"x": 420.0, "y": 180.0, "w": 520.0, "h": 44.0}
    assert payload["origin"] is None
    assert len(payload["preview"]) == 80
    assert payload["extra_flag"] is True

    # 取不到矩形时 box 为 None，但事件仍发出（可视化不能因缺坐标而丢动作）
    since = default_bus.last_seq
    await runtime._trace(
        state,  # type: ignore[arg-type]
        "click",
        target="text=搜索",
        locator=_BadLocator(),
    )
    rows = default_bus.recent(since, session_id="s-browser")
    assert len(rows) == 1 and rows[0]["payload"]["box"] is None
    await runtime.aclose()


async def test_browser_trace_includes_headed_origin() -> None:
    from types import SimpleNamespace

    from universal_agent.kernel.trajectory import default_bus

    class _Page:
        async def evaluate(self, script: str) -> dict[str, float]:
            assert "screenX" in script
            return {"sx": 120.0, "sy": 60.0, "ow": 1300.0, "oh": 880.0, "iw": 1280.0, "ih": 800.0}

    runtime = BrowserRuntime(headless=False)
    state = SimpleNamespace(session_id="s-headed", page=_Page())
    since = default_bus.last_seq
    await runtime._trace(state, "navigate", target="https://example.com/")  # type: ignore[arg-type]
    rows = default_bus.recent(since, session_id="s-headed")
    assert len(rows) == 1
    payload = rows[0]["payload"]
    assert payload["box"] is None
    assert payload["origin"] is not None
    assert payload["origin"]["x"] >= 120.0 and payload["origin"]["y"] >= 60.0
    assert rows[0]["kind"] == "browser_navigate"
    await runtime.aclose()
