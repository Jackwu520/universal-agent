"""deep link 直达（`mobile_open`）的契约测试。

守的契约：

1. **URI 校验在碰设备之前**：危险字符一律拒绝，命令根本不会发出去；
2. **没有处理者时明确报错**：`am` 退出码是 0 也不能当成功；
3. **判定分三路**：解析出包名 → 前台比对；没解析出 → 前台变化；
   本来就在目标 app → already_satisfied。
"""

from __future__ import annotations

import pytest

from universal_agent.extensions.capabilities.contracts.types import ToolContext, ToolDefinition
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.model import uri_problem
from universal_agent.extensions.worlds.mobile.services.caps import (
    MobileOpenArgs,
    build_mobile_tools,
)


def _tools(
    store: FakeMobileStore | None = None,
) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    fake = store or FakeMobileStore()
    tools = build_mobile_tools(fake, simulated=True)
    return {tool.name: tool for tool in tools}, fake


# —— uri_problem：纯函数，穷举每一条危险路径 ——


@pytest.mark.parametrize(
    ("uri", "why"),
    [
        ("", "为空"),
        ("nonsense-no-scheme", "缺少 scheme"),
        (":://x", "scheme"),
        ("1bad://x", "scheme"),  # scheme 不能数字开头
        ("sf://send&next=1", "&"),  # & 是设备端 shell 的分隔符
        ("sf://send me", "不允许的字符"),
        ('sf://a"b', "不允许的字符"),  # 双引号能逃出任何引用
        ("sf://a$b", "不允许的字符"),  # $ 会展开成变量
        ("sf://a;b", "不允许的字符"),
        ("sf://a|b", "不允许的字符"),
        ("sf://a`b", "不允许的字符"),
        ("sf://a\\b", "不允许的字符"),
        ("sf://x" + "0" * 600, "超过上限"),
    ],
)
def test_uri_problem_rejects_unsafe_or_malformed(uri: str, why: str) -> None:
    problem = uri_problem(uri)
    assert problem is not None
    assert why in problem


@pytest.mark.parametrize(
    "uri",
    [
        "sf-express://send",
        "taobao://item?id=1",
        "https://example.com/path",
        "myapp://user/%20%E5%BC%A0%E4%B8%89",  # URL 编码后的中文参数
        "weixin://dl/chat",
    ],
)
def test_uri_problem_allows_common_deeplinks(uri: str) -> None:
    assert uri_problem(uri) is None


# —— mobile_open 走 FakeMobileStore ——


async def test_mobile_open_reaches_target_and_reports_package() -> None:
    fake = FakeMobileStore()
    fake.register_uri("fake://settings", screen="settings", package="com.android.settings")
    tools, _ = _tools(fake)
    outcome = await tools["mobile_open"].handler(
        ToolContext(session_id="s_test", turn=0, step=0), MobileOpenArgs(uri="fake://settings")
    )

    assert outcome.is_error is False
    assert "已请求打开 fake://settings" in outcome.content
    assert outcome.value is not None
    assert outcome.value["verification"] == "reached"


async def test_mobile_open_when_already_on_target_is_already_satisfied() -> None:
    fake = FakeMobileStore()
    fake.use_screen("settings")  # 目标屏就是当前屏
    fake.register_uri("fake://settings", screen="settings", package="com.android.settings")
    tools, _ = _tools(fake)
    outcome = await tools["mobile_open"].handler(
        ToolContext(session_id="s_test", turn=0, step=0), MobileOpenArgs(uri="fake://settings")
    )

    assert outcome.is_error is False
    assert outcome.value is not None
    assert outcome.value["verification"] == "already_satisfied"


async def test_mobile_open_without_handler_fails_loudly() -> None:
    fake = FakeMobileStore()  # 没注册任何 URI
    tools, _ = _tools(fake)
    outcome = await tools["mobile_open"].handler(
        ToolContext(session_id="s_test", turn=0, step=0), MobileOpenArgs(uri="ghost://nowhere")
    )

    assert outcome.is_error is True
    assert "无法打开" in outcome.content


async def test_mobile_open_checks_uri_before_touching_device() -> None:
    fake = FakeMobileStore()
    tools, _ = _tools(fake)
    outcome = await tools["mobile_open"].handler(
        ToolContext(session_id="s_test", turn=0, step=0),
        MobileOpenArgs(uri="sf://send&extra=1"),
    )

    assert outcome.is_error is True
    # 设备一个调用都没收到：校验在前面挡住了
    assert fake.calls == []


async def test_mobile_open_without_parsed_package_falls_back_to_foreground() -> None:
    """真机某些 ROM 的 am 输出没有 cmp=：判定退化为"前台有没有变"。"""
    fake = FakeMobileStore()

    async def open_uri_no_package(uri: str) -> str | None:
        fake.calls.append(f"open_uri:{uri}")
        fake._apply("settings")
        return None  # 故意不报包名

    fake.open_uri = open_uri_no_package  # type: ignore[method-assign]
    tools, _ = _tools(fake)
    outcome = await tools["mobile_open"].handler(
        ToolContext(session_id="s_test", turn=0, step=0), MobileOpenArgs(uri="fake://settings")
    )

    assert outcome.is_error is False
    assert outcome.value is not None
    assert outcome.value["verification"] == "reached"
    assert "没从 am 输出里解析出目标包名" in outcome.content
