"""聊天附件：格式白名单、安全落盘、文本抽取与图片注入的针对性回归。

只覆盖本次新增的链路，不跑全量（按任务约定）。真实 API 端到端由验证脚本覆盖。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from universal_agent.agent.intelligence.contracts.types import ImageBlock
from universal_agent.agent.runtime.agent.inbox import InboxItem, SteeringInbox
from universal_agent.extensions.capabilities.attachments import (
    ChatAttachmentStore,
    classify,
)


@pytest.fixture
def store(tmp_path: Path) -> ChatAttachmentStore:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return ChatAttachmentStore(workspace / ".ua" / "attachments", workspace)


def test_classify_whitelist() -> None:
    assert classify("a.txt", None) is not None
    assert classify("a.PY", None) is not None  # 大小写不敏感
    assert classify("a.pdf", None) is not None
    assert classify("a.docx", None) is not None
    assert classify("a.xlsx", None) is not None
    assert classify("a.png", None) is not None
    # 不信任 mime：扩展名是唯一判据
    assert classify("evil.exe", "image/png") is None
    assert classify("noext", "text/plain") is None


def test_text_file_lands_readable(store: ChatAttachmentStore) -> None:
    raw = b"line1\nline2\n"
    rec = store.save(raw, "notes.txt", "text/plain")
    assert rec.category == "text"
    assert rec.workspace_path.startswith(".ua/attachments/att-")
    assert rec.text_path == rec.workspace_path
    assert rec.extracted is False
    assert "line1" in (rec.preview or "")
    # agent 的 read_file 用的就是相对工作区路径
    assert (Path(store.root).parents[1] / rec.workspace_path).read_bytes() == raw


def test_document_gets_text_sidecar(store: ChatAttachmentStore) -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("secret token: ALPHA-42")
    buf = io.BytesIO()
    doc.save(buf)
    rec = store.save(buf.getvalue(), "doc.docx", None)
    assert rec.category == "document"
    assert rec.extracted is True
    assert rec.text_path is not None and rec.text_path.endswith(".txt")
    assert rec.workspace_path.endswith(".docx")
    sidecar = Path(store.root).parents[1] / rec.text_path
    assert "ALPHA-42" in sidecar.read_text(encoding="utf-8")


def test_image_kept_as_is(store: ChatAttachmentStore) -> None:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (0, 0, 0)).save(buf, format="PNG")
    rec = store.save(buf.getvalue(), "shot.png", "image/png")
    assert rec.category == "image"
    assert rec.text_path is None
    assert rec.extracted is False
    assert rec.workspace_path.endswith(".png")


def test_unsupported_format_rejected(store: ChatAttachmentStore) -> None:
    from universal_agent.extensions.worlds.mobile.resources.model import MobileError

    with pytest.raises(MobileError) as exc:
        store.save(b"MZ", "bad.exe", None)
    assert "不支持" in str(exc.value)
    assert "PDF" in str(exc.value)  # 错误带支持列表，而非单一提示


def test_empty_and_oversize_rejected(store: ChatAttachmentStore) -> None:
    from universal_agent.extensions.worlds.mobile.resources.model import MobileError

    with pytest.raises(MobileError):
        store.save(b"", "a.txt", None)
    small = ChatAttachmentStore(store.root, store.root.parent, max_bytes=5)
    with pytest.raises(MobileError):
        small.save(b"123456", "a.txt", None)


def test_inbox_item_carries_images() -> None:
    img = ImageBlock(media_type="image/png", url="file:///tmp/x.png")
    box = SteeringInbox()
    item = box.push("看这张图", images=(img,))
    assert item.images == (img,)
    claimed = box.claim_turn()
    assert claimed[0].images == (img,)
    # 纯文本输入默认空元组，行为不变
    from universal_agent.agent.runtime.agent.inbox import InboxKind

    plain = InboxItem(id="x", text="hi", kind=InboxKind.NEXT_TURN)
    assert plain.images == ()
