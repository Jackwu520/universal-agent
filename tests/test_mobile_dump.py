"""`parse_ui_dump` 的纯函数测试：畸形输入才是重点。

真机只会给你一份"正常"的 dump，而线上出问题的时候永远是这几种：
被截断的 XML、空输出、几百个纯布局节点、密码框里的明文、超长的聊天文本。
这些都能在没有手机的情况下覆盖——这就是把解析单独拆成 `dump.py` 的全部理由。
"""

from __future__ import annotations

import pytest

from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.mobile.dump import parse_ui_dump
from universal_agent.worlds.mobile.model import MobileError

_HEAD = "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n"


def _xml(body: str, *, rotation: int = 0, bounds: str = "[0,0][1080,2400]") -> str:
    return (
        f"{_HEAD}<hierarchy rotation=\"{rotation}\">"
        f'<node index="0" text="" resource-id="" class="android.widget.FrameLayout" '
        f'package="com.android.settings" content-desc="" clickable="false" enabled="true" '
        f'scrollable="false" bounds="{bounds}">{body}</node></hierarchy>'
    )


def _node(**attrs: str) -> str:
    base = {
        "index": "0",
        "text": "",
        "resource-id": "",
        "class": "android.widget.TextView",
        "content-desc": "",
        "clickable": "false",
        "enabled": "true",
        "scrollable": "false",
        "bounds": "[0,0][100,100]",
    }
    base.update(attrs)
    joined = " ".join(f'{key}="{value}"' for key, value in base.items())
    return f"<node {joined} />"


def test_filters_layout_containers_but_keeps_text_and_clickable() -> None:
    xml = _xml(
        _node(text="设置", bounds="[60,120][400,190]")
        + _node(**{"class": "android.widget.Switch", "clickable": "true", "bounds": "[760,520][1020,610]"})
        + _node(**{"class": "android.widget.FrameLayout", "resource-id": "x:id/layout"})
    )
    dump = parse_ui_dump(xml)

    assert [node.label() for node in dump.nodes] == ["设置", "（无文字 Switch）"]
    # 纯布局容器被丢掉，但 total_nodes 仍如实反映原始规模。
    assert dump.total_nodes == 4
    assert dump.width == 1080
    assert dump.height == 2400
    assert dump.nodes[1].clickable is True


def test_bounds_parsed_into_pixel_tuple() -> None:
    dump = parse_ui_dump(_xml(_node(text="确定", bounds="[10,20][300,90]")))
    assert dump.nodes[0].bounds == (10, 20, 300, 90)

    malformed = parse_ui_dump(_xml(_node(text="确定", bounds="not-a-rect")))
    assert malformed.nodes[0].bounds is None


def test_password_field_is_masked() -> None:
    """密码框的字符绝不能进模型上下文——那是用户输入的秘密，不是界面内容。"""
    xml = _xml(_node(**{"class": "android.widget.EditText", "text": "hunter2", "password": "true"}))
    dump = parse_ui_dump(xml)
    assert dump.nodes[0].text == "••••••"
    assert "hunter2" not in dump.nodes[0].text


def test_long_text_is_clipped_with_ellipsis() -> None:
    dump = parse_ui_dump(_xml(_node(text="很长" * 200)), max_text=20)
    assert len(dump.nodes[0].text) <= 20
    assert dump.nodes[0].text.endswith("…")


def test_duplicate_parent_child_text_is_collapsed() -> None:
    """可点的父容器与纯文本子 View 常报同一段文字，不去重模型会以为有两个按钮。"""
    xml = _xml(
        _node(text="WLAN", clickable="true", bounds="[0,0][100,100]")
        + _node(text="WLAN", clickable="false", bounds="[0,0][100,100]")
    )
    assert len(parse_ui_dump(xml).nodes) == 1


def test_node_cap_sets_truncated_flag() -> None:
    body = "".join(_node(text=f"项{i}", bounds=f"[0,{i}][100,{i + 10}]") for i in range(50))
    dump = parse_ui_dump(_xml(body), max_nodes=10)
    assert len(dump.nodes) == 10
    assert dump.truncated is True
    assert dump.total_nodes == 51


def test_stray_prefix_from_uiautomator_is_tolerated() -> None:
    """`uiautomator dump` 会在 XML 前打印 "UI hierchary dumped to: ..."（官方拼写如此）。"""
    xml = "UI hierchary dumped to: /data/local/tmp/ua_dump.xml\n" + _xml(_node(text="首页"))
    assert parse_ui_dump(xml).nodes[0].text == "首页"


def test_empty_output_raises_instead_of_looking_like_a_blank_screen() -> None:
    """空列表的语义是"屏幕确实什么都没有"；解析失败必须区分开。"""
    with pytest.raises(MobileError) as exc:
        parse_ui_dump("   \n  ")
    assert exc.value.status is ActionStatus.FAILED
    assert "为空" in exc.value.message


def test_truncated_xml_raises_with_reason() -> None:
    with pytest.raises(MobileError) as exc:
        parse_ui_dump(_xml(_node(text="设置"))[:-40])
    assert exc.value.status is ActionStatus.FAILED
    assert "XML" in exc.value.message


def test_rotation_is_reported() -> None:
    assert parse_ui_dump(_xml(_node(text="横屏"), rotation=1)).rotation == 1
