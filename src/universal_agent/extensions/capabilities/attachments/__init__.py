"""聊天附件：格式分类、安全落盘与文本抽取。"""

from universal_agent.extensions.capabilities.attachments.store import (
    SUPPORTED_FORMATS_HINT,
    AttachmentError,
    ChatAttachmentStore,
    StoredAttachment,
    classify,
)

__all__ = [
    "SUPPORTED_FORMATS_HINT",
    "AttachmentError",
    "ChatAttachmentStore",
    "StoredAttachment",
    "classify",
]
