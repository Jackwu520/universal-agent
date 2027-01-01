"""聊天附件：格式白名单、安全落盘、文本抽取与图片注入的针对性回归。

只覆盖本次新增的链路，不跑全量（按任务约定）。真实 API 端到端由验证脚本覆盖。
"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.agent.inbox import (
    InboxItem,
    SteeringInbox,
)
from universal_agent.attachment.store import (
    AttachmentError,
    ChatAttachmentStore,
    classify,
)
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ImageBlock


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
    with pytest.raises(AttachmentError) as exc:
        store.save(b"MZ", "bad.exe", None)
    assert "不支持" in str(exc.value)
    assert "PDF" in str(exc.value)  # 错误带支持列表，而非单一提示


def test_empty_and_oversize_rejected(store: ChatAttachmentStore) -> None:
    with pytest.raises(AttachmentError):
        store.save(b"", "a.txt", None)
    small = ChatAttachmentStore(store.root, store.root.parent, max_bytes=5)
    with pytest.raises(AttachmentError):
        small.save(b"123456", "a.txt", None)


def test_inbox_item_carries_images() -> None:
    img = ImageBlock(media_type="image/png", url="file:///tmp/x.png")
    box = SteeringInbox()
    item = box.push("看这张图", images=(img,))
    assert item.images == (img,)
    claimed = box.claim_turn()
    assert claimed[0].images == (img,)
    # 纯文本输入默认空元组，行为不变
    from universal_agent.agent.inbox import InboxKind

    plain = InboxItem(id="x", text="hi", kind=InboxKind.NEXT_TURN)
    assert plain.images == ()


@pytest.fixture
def attachment_api(tmp_path: Path):
    data = tmp_path / ".ua"
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        task_driver=False,
        heartbeat_enabled=False,
        proactive_enabled=False,
    )

    async def build():
        registry = LlmRegistry()
        registry.register(
            FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
        )
        return await Runtime.create(settings, llm=registry)

    rt = asyncio.run(build())
    app = create_app(settings, runtime=rt, control_token="attachment-fixture-only")
    with TestClient(
        app,
        client=("127.0.0.1", 50000),
        headers={"x-ua-control-token": "attachment-fixture-only"},
    ) as client:
        created = client.post("/sessions", json={"title": "附件原件测试", "personal": True})
        assert created.status_code == 200
        yield client, created.json()["session_id"], settings.attachments_dir


def _upload(client, sid: str, raw: bytes, name: str):
    response = client.post(
        f"/sessions/{sid}/attachments",
        json={"name": name, "data_base64": base64.b64encode(raw).decode("ascii")},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_other_session_needs_its_own_upload_for_download_and_send(attachment_api):
    client, sid, _root = attachment_api
    other = client.post("/sessions", json={"title": "另一个会话"}).json()["session_id"]
    uploaded = _upload(client, sid, b"one", "one.txt")
    url = uploaded["url"].replace(sid, other)
    assert client.get(url).status_code == 404
    payload = {"text": "read", "attachments": [uploaded]}
    for route in ("messages", "stream"):
        assert client.post(f"/sessions/{other}/{route}", json=payload).status_code == 404
    own = _upload(client, other, b"one", "two.md")
    assert own["url"] == url
    assert client.get(url).content == b"one"
    assert client.get(uploaded["url"]).headers["content-type"].startswith("text/plain")


def test_changed_sidecar_rejected_before_stream_not_before_original_download(attachment_api):
    from docx import Document

    client, sid, root = attachment_api
    doc = Document()
    doc.add_paragraph("untouched")
    buf = io.BytesIO()
    doc.save(buf)
    uploaded = _upload(client, sid, buf.getvalue(), "notes.docx")
    (root / (uploaded["attachment_id"] + ".txt")).write_text("altered", encoding="utf-8")
    assert client.get(uploaded["url"]).content == buf.getvalue()
    payload = {"text": "read", "attachments": [uploaded]}
    assert client.post(f"/sessions/{sid}/stream", json=payload).status_code == 404


def test_uploaded_document_download_returns_original_not_sidecar(attachment_api):
    from docx import Document

    client, sid, root = attachment_api
    doc = Document()
    doc.add_paragraph("中文文档：下载必须仍是原始 DOCX")
    buf = io.BytesIO()
    doc.save(buf)
    raw = buf.getvalue()
    uploaded = _upload(client, sid, raw, "中文样例.docx")
    assert len(list(root.glob(uploaded["attachment_id"] + ".*"))) == 2
    downloaded = client.get(uploaded["url"])
    assert downloaded.status_code == 200
    assert downloaded.content == raw
    assert downloaded.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert downloaded.headers["content-disposition"].startswith("attachment")


def test_same_content_different_extensions_still_downloads_identical_bytes(attachment_api):
    client, sid, _root = attachment_api
    raw = "同一段中文内容\n".encode()
    first = _upload(client, sid, raw, "记录.txt")
    second = _upload(client, sid, raw, "记录.md")
    assert first["attachment_id"] == second["attachment_id"]
    result = client.get(first["url"])
    assert result.status_code == 200
    assert result.content == raw
    assert result.headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize("name", ["untrusted.html", "script.js", "data.xml"])
def test_active_uploads_download_as_attachments_not_same_origin_pages(attachment_api, name):
    client, sid, _root = attachment_api
    raw = b"<script>globalThis.fixture = true</script>"
    uploaded = _upload(client, sid, raw, name)
    result = client.get(uploaded["url"])
    assert result.status_code == 200
    assert result.content == raw
    assert result.headers["content-disposition"].startswith("attachment")
    assert result.headers["x-content-type-options"] == "nosniff"


def test_attachment_content_hash_mismatch_is_not_served(attachment_api):
    client, sid, root = attachment_api
    uploaded = _upload(client, sid, b"original file bytes", "original.txt")
    primary = root / (uploaded["attachment_id"] + ".txt")
    primary.write_bytes(b"different bytes after storage")
    result = client.get(uploaded["url"])
    assert result.status_code == 404
    assert b"different bytes" not in result.content


def test_outside_attachment_symlink_is_not_served(attachment_api, tmp_path):
    client, sid, root = attachment_api
    uploaded = _upload(client, sid, b"fixture content", "original.txt")
    primary = root / (uploaded["attachment_id"] + ".txt")
    outside = tmp_path / "not-an-attachment.txt"
    outside.write_bytes(b"fixture content")
    primary.unlink()
    primary.symlink_to(outside)
    assert client.get(uploaded["url"]).status_code == 404


@pytest.mark.parametrize("prefix", ["att", "view"])
def test_image_download_preserves_existing_prefixes(attachment_api, prefix):
    from PIL import Image

    from universal_agent.world.mobile.resources.attachments import AttachmentStore

    client, sid, root = attachment_api
    buffer = io.BytesIO()
    Image.new("RGB", (4, 3), (20, 100, 180)).save(buffer, format="PNG")
    raw = buffer.getvalue()
    if prefix == "att":
        uploaded = _upload(client, sid, raw, "图片.png")
        url = uploaded["url"]
        expected = raw
        mime = "image/png"
    else:
        # Use the existing producer, including its actual JPEG compression/hash.
        store = AttachmentStore(root, workspace_root=root.parent)
        stored = store.save_image(raw, media_type="image/png")
        primary = root / Path(stored.path).name
        assert primary.stem.startswith("view-")
        expected = primary.read_bytes()
        mime = "image/jpeg"
        url = f"/sessions/{sid}/attachments/{primary.stem}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.content == expected
    assert response.headers["content-type"].startswith(mime)
    assert response.headers["content-disposition"].startswith("inline")
    assert response.headers["x-content-type-options"] == "nosniff"
