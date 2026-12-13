"""管理动作的结构化审计：文本日志之外的可查询证据，只记 who/what/when 与字段名。

延续 `provider_sync._log_provider_write` 的契约：`changed_fields` 只存字段名数组，
密钥/配置原文等值绝不进这张表。`actor_user_id` 可空且删除时 SET NULL——被删用户的
历史管理动作不应消失，`actor_email` 快照在 actor 被删后仍可读。
"""

import uuid
from datetime import datetime, timezone

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AdminAudit(Base):
    """一次成功的管理写操作（provider/model、用户封禁/角色、系统配置）。

    `action` 形如 `provider.create` / `model.update` / `user.ban` /
    `system_config.set`；`target_id` 转字符串存，兼容 UUID 与配置 key。
    `ip` 只存端点层拿到的真实客户端地址，服务层路径取不到就为 NULL，不伪造。
    列口径与 `sql/init.sql` 的 `admin_audit` 表逐字一致。
    """

    __tablename__ = "admin_audit"
    __table_args__ = (
        # 审计列表的默认形状：按时间倒序翻页。
        Index("ix_admin_audit_created_at", "created_at"),
        # 按人查：某管理员在时间窗内的全部动作。
        Index("ix_admin_audit_actor_created", "actor_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: 可空：环境变量引导/脚本等无 actor 的写入也要留痕。删用户时 SET NULL，
    #: 历史动作不消失（靠 `actor_email` 快照仍可读）。
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: 操作人邮箱快照：落库时抄下，actor 被删后仍可读。
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 转字符串存：UUID（provider/model/user）与配置 key（system_config）同列。
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 只存字段名数组，绝不存值（延续既有文本日志契约，密钥类值绝不进此列）。
    changed_fields: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: 只存端点层拿到的真实客户端地址；取不到为 NULL。
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=text("now()")
    )
