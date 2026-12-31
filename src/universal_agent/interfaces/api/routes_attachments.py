"""会话附件：上传登记、下载与消息投递共用归属校验，不把前端路径当作凭据。"""

from __future__ import annotations

import asyncio
import base64
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from universal_agent.attachment.store import (
    ChatAttachmentStore,
    StoredAttachment,
    VerifiedAttachment,
)
from universal_agent.interfaces.api.product_support import (
    ApiDeps,
    error_bad_request,
    require_loopback,
)
from universal_agent.interfaces.api.requests import SendMessage
from universal_agent.interfaces.api.support import bound_workspace_root
from universal_agent.kernel.errors import SessionError
from universal_agent.model.types import ImageBlock
from universal_agent.security.service import BindingUnavailable
from universal_agent.session import commands
from universal_agent.session.events import SessionEventType

_ATTACHMENT_ID_RE = re.compile(r"^(?:att|view)-[0-9a-f]{16}$")


class AttachmentUpload(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    mime: str = Field(default="application/octet-stream", max_length=100)
    data_base64: str = Field(min_length=1, max_length=30_000_000)


def _chat_attachment_store(rt: Any, log: Any, *, tool_image: bool = False) -> ChatAttachmentStore:
    root = bound_workspace_root(rt, log)
    if tool_image and rt.tool_attachment_root is not None:
        directory = rt.tool_attachment_root
        root = directory.parent
    else:
        directory = rt.settings.attachments_for(root).absolute()
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise HTTPException(403, detail="附件目录已失效，请检查工作区")
    return ChatAttachmentStore(directory, root)


def has_tool_image(log: Any, target: Path) -> bool:
    """只信任会话内真实工具结果的附图，不接受普通文本或用户提供的链接。"""
    uri = target.as_uri()
    for event in reversed(log.events):
        if event.type is not SessionEventType.TOOL_RESULT:
            continue
        try:
            message = event.message()
        except SessionError:
            continue
        if any(image.url == uri for image in getattr(message, "images", ())):
            return True
    return False


def bound_attachment(
    rt: Any,
    log: Any,
    aid: str,
    *,
    for_send: bool = False,
    local_control: bool = False,
) -> VerifiedAttachment:
    """下载和发送复用同一会话、目录与原件验证。view 是工具输出，并非上传凭证。"""
    if not _ATTACHMENT_ID_RE.fullmatch(aid):
        raise error_bad_request("INVALID_ATTACHMENT_ID", "附件标识格式不合法")
    store = _chat_attachment_store(rt, log, tool_image=aid.startswith("view-"))
    missing = HTTPException(404, detail="附件不存在、内容已变更或不属于该会话，请重新上传")
    binding = rt.authorization.attachment_binding(log.meta.session_id, store.root, aid)
    try:
        if binding is not None and aid.startswith("att-"):
            return store.verify(
                aid,
                suffixes=binding.suffixes,
                digest=binding.sha256,
                text_digest=binding.text_sha256 if for_send else None,
            )
        if not for_send and aid.startswith("view-"):
            # 本机控制头兼容独立截图生产者；设备必须有结构化工具结果作为来源。
            if local_control or has_tool_image(log, store.root / f"{aid}.jpg"):
                return store.verify(aid, suffixes=(".jpg",), digest=None)
    except (OSError, RuntimeError, ValueError):
        raise missing from None
    raise missing


def _attachment_view(
    session_id: str, stored: StoredAttachment, *, multimodal_send: bool
) -> dict[str, Any]:
    """把落盘结果转成前端/API 都能用的引用。"""
    return {
        "attachment_id": stored.attachment_id,
        "session_id": session_id,
        "name": stored.name,
        "mime": stored.mime,
        "category": stored.category,
        "size": stored.size,
        "sha256": stored.sha256,
        "workspace_path": stored.workspace_path,
        "text_path": stored.text_path,
        "extracted": stored.extracted,
        "preview": stored.preview,
        "url": f"/sessions/{session_id}/attachments/{stored.attachment_id}",
        "multimodal_send": multimodal_send,
    }


async def prepare_attachments(
    rt: Any,
    log: Any,
    payload: SendMessage,
) -> tuple[str, tuple[ImageBlock, ...]]:
    if not payload.attachments:
        return "", ()
    if log.meta.kind == "group" or log.meta.agent_id or commands.parse(payload.text) is not None:
        raise HTTPException(400, detail="群聊、外部智能体和斜杠命令不支持附件，请移除后重试")
    return await asyncio.to_thread(_prepare_verified, rt, log, payload)


def _prepare_verified(
    rt: Any, log: Any, payload: SendMessage
) -> tuple[str, tuple[ImageBlock, ...]]:
    lines = ["用户随消息附带了以下文件。请用 read_file 读取需要的路径；图片已作为附图附上。"]
    images: list[ImageBlock] = []
    seen: set[str] = set()
    for ref in payload.attachments:
        aid = ref.attachment_id
        if aid in seen:
            raise HTTPException(400, detail="请移除重复的附件")
        seen.add(aid)
        item = bound_attachment(rt, log, aid, for_send=True)
        label = ref.name or item.primary.name
        if item.kind.category == "image":
            lines.append(f"- 图片「{label}」：工作区路径 `{item.workspace_path}`（已附图）")
            images.append(ImageBlock(media_type=item.kind.mime, url=item.primary.as_uri()))
        else:
            lines.append(
                f"- 文件「{label}」：原文 `{item.workspace_path}`；"
                f"建议读取 `{item.text_path or item.workspace_path}`"
            )
    return "\n".join(lines), tuple(images)


def register_attachment_routes(router: APIRouter, deps: ApiDeps) -> None:
    # —— 附件上传（全格式：文本/文档/图片；落盘到工作区，agent 用 read_file 按需读取） ——

    @router.post("/sessions/{session_id}/attachments", status_code=201)
    async def upload_attachment(
        session_id: str, payload: AttachmentUpload, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="上传附件")
        rt = deps.get_runtime()
        log = await deps.open_session(rt, session_id)
        if not rt.authorization.owns_session(session_id):
            raise HTTPException(404, detail="请先创建已授权的会话")
        store = _chat_attachment_store(rt, log)
        try:
            raw = base64.b64decode(payload.data_base64, validate=True)
        except Exception as exc:
            raise error_bad_request(
                "ATTACHMENT_INVALID_BASE64", "附件内容不是合法的 base64"
            ) from exc
        try:
            stored = await asyncio.to_thread(
                store.save, raw, payload.name or "attachment", payload.mime
            )
        except OSError:
            raise HTTPException(503, detail="附件存储不可用，未确认上传，请检查磁盘状态") from None
        except Exception as exc:
            # AttachmentError.message 已带"支持格式/上限"等可操作提示，原样回给前端。
            raise error_bad_request(
                "ATTACHMENT_REJECTED", str(getattr(exc, "message", None) or exc)
            ) from exc
        if not request.state.ua_live():
            raise HTTPException(403, detail="设备授权已失效")
        try:
            await rt.authorization.bind_upload(
                session_id,
                store.root,
                digest=stored.sha256,
                suffix=Path(stored.workspace_path).suffix,
                text_digest=stored.text_sha256,
            )
        except OSError:
            raise BindingUnavailable from None
        except ValueError:
            raise HTTPException(409, detail="附件归属已失效，请核对会话后重试") from None
        # 图片在发送时走多模态链路（SendMessage.attachments → ImageBlock）。
        return _attachment_view(session_id, stored, multimodal_send=stored.category == "image")

    @router.get("/sessions/{session_id}/attachments/{attachment_id}")
    async def get_attachment(session_id: str, attachment_id: str, request: Request) -> Response:
        rt = deps.get_runtime()
        log = await deps.open_session(rt, session_id)
        item = await asyncio.to_thread(
            bound_attachment,
            rt,
            log,
            attachment_id,
            local_control=getattr(request.state, "ua_control", False),
        )
        disposition = "inline" if item.inline else "attachment"
        return Response(
            content=item.raw,
            media_type=item.media_type,
            headers={
                "Content-Disposition": f'{disposition}; filename="{item.primary.name}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )
