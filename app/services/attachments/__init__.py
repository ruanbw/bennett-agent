"""聊天附件服务：上传落对象存储、按 id 解析、供聊天转换读取。"""

from app.services.attachments.service import (
    AttachmentInUseError,
    AttachmentQuotaExceeded,
    AttachmentTooLarge,
    ResolvedAttachment,
    create_attachment,
    delete_attachment,
    estimate_attachment_tokens,
    get_attachment,
    load_attachment_contents,
    resolve_attachment_rows,
    storage_key_for,
)
from app.services.attachments.validators import (
    KIND_IMAGE,
    KIND_TEXT,
    AttachmentValidationError,
    decode_text,
    detect_attachment,
)

__all__ = [
    "KIND_IMAGE",
    "KIND_TEXT",
    "AttachmentInUseError",
    "AttachmentQuotaExceeded",
    "AttachmentTooLarge",
    "AttachmentValidationError",
    "ResolvedAttachment",
    "create_attachment",
    "decode_text",
    "delete_attachment",
    "detect_attachment",
    "estimate_attachment_tokens",
    "get_attachment",
    "load_attachment_contents",
    "resolve_attachment_rows",
    "storage_key_for",
]
