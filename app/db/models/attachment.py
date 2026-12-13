"""聊天附件：对象存储里原件的元数据。

表里只存「谁的、什么类型、多大、在哪个键」，字节在 S3。这样聊天请求只用附件 id，
既不用把 base64 塞进 JSON 卡在请求体上限上，也不会让同步历史膨胀成几 MB。

`used_at` 是「已被一次聊天请求引用过」的标记：上传成功但发送失败（或用户删掉附件
再也没发）的行永远没有它，回收循环按 `created_at` 清掉这些孤儿。
"""

import uuid
from datetime import datetime, timezone

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, enum_check

#: 附件类别。`image` 会作为多模态二进制交给模型；`text` 内联成带文件名的文本块。
#: 与 `app/services/attachments/validators.py` 的判定逐字一致。
ATTACHMENT_KINDS: tuple[str, ...] = ("image", "text")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Attachment(Base):
    __tablename__ = "attachment"
    __table_args__ = (
        # 列表 / 回收都按 user_id 过滤；created_at 同列给出「最近上传」的自然顺序。
        Index("ix_attachment_user_created", "user_id", "created_at"),
        # 回收形状：`WHERE used_at IS NULL AND created_at < cutoff`。部分索引只收孤儿行，
        # 否则每轮回收都要扫全部历史附件（而绝大多数行早已被引用过）。
        Index("ix_attachment_gc", "created_at", postgresql_where=text("used_at IS NULL")),
        # 拼错的 kind 不会报错：图片被当文本内联后模型只看到一串二进制，或反过来。
        enum_check("kind", ATTACHMENT_KINDS, name="ck_attachment_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 展示名（已清洗）。只用于 UI 与下载头，**绝不参与对象键**。
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: 上传时算好的上下文 token 估算（图片固定 1600；文本按文字类型粗估）。
    #: 预算预检发生在读对象存储之前，不能为了估 token 把几十 MB 图片先拉下来。
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=text("now()")
    )
    #: 第一次被聊天请求引用时写入；NULL = 尚未发送的孤儿。
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
