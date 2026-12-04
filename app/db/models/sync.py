"""跨设备同步表：会话与消息的服务端镜像，`version` 是拉取游标。"""

import uuid
from datetime import datetime

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, enum_check

#: 消息角色。与 `app/schemas/sync.py` 的 `Literal["user", "assistant"]` 一致：那里是入口校验，
#: 这里是库层兜底。拼错的值不会报错，前端渲染会静默走默认分支。
MESSAGE_ROLES: tuple[str, ...] = ("user", "assistant")


class SyncCounter(Base):
    """每用户单调递增的同步版本号（跨设备同步的游标来源），由服务端发号。

    发号走 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING version` 一条语句，行锁保证并发 push
    不会拿到同一个号；必须与业务写入同事务（否则出现「版本前进、行还没写」的空洞），时间戳不可替代。
    """

    __tablename__ = "sync_counter"

    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
    )
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: 「已被回收的墓碑里最大的 version」。墓碑被物理删除后，那个删除信号就再也不会出现在 pull
    #: 结果里：游标停在它之前的客户端会一直以为自己家的那份副本还在服务端，于是把删除过的会话
    #: 永远留在本地。`pull` 拿它跟游标比，落后的直接报 410 逼客户端全量重拉——墓碑表因此可以
    #: 无界增长变成有界，而「删除」这条语义不会因为回收而丢。
    purged_before: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))


class Conversation(Base):
    """同步用的会话行（浏览器 Dexie 里 `sessions` 的服务端镜像）。

    主键由客户端生成（`sess_<uuid>`）：服务端发主键会让重试变成多一行；归属只由 `user_id` 判定。
    消息 `seq` 取 `seq_counter` 而非 `version`（排序会跳位）；`deleted` 是墓碑，硬删除会让会话复活。
    """

    __tablename__ = "conversation"
    __table_args__ = (
        Index("ix_conversation_pull", "user_id", "version"),
        # 墓碑回收（`app/db/maintenance.py:cleanup_sync_tombstones`）的唯一形状：
        # `WHERE deleted AND tombstoned_at < cutoff`。部分索引只收墓碑行（通常是全表里极少数），
        # 否则每次回收都得把整张会话表扫一遍——而回收本来就是为「别让表无界增长」做的。
        Index(
            "ix_conversation_tombstone",
            "tombstoned_at",
            postgresql_where=text("deleted"),
        ),
        # 主键是 `id`，这条唯一约束本身是冗余的：它存在的唯一理由是给 `message` 的
        # `(conversation_id, user_id)` 复合外键当参照目标（PG 要求外键的参照列组上有唯一约束）。
        UniqueConstraint("id", "user_id", name="uq_conversation_id_user"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: 「这条墓碑是什么时候变成墓碑的」，**服务端时钟**（`now()`），不是客户端的
    #: `created_at/updated_at`。客户端时间戳是可填的：填 1970 就能让墓碑立刻满足回收条件被清掉，
    #: 于是别的设备永远收不到这条删除信号，删掉的会话自己回来。所以这一列只由服务端在
    #: `deleted` 从 false→true（或插入即 deleted）时写一次，之后不再刷新（重复推同一条墓碑
    #: 也不能续期，否则客户端能靠反复推送把墓碑永久钉住）。
    tombstoned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 客户端自己的修订号：服务端据此拒绝「旧内容覆盖新内容」的重放。
    client_rev: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 消息顺序发号器（每个会话独立，只增不减）。
    seq_counter: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 拉取游标用的服务端版本号，任何一行变化都会取新号。
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: 客户端毫秒时间戳，仅用于展示排序（不可作为同步判据）。
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Message(Base):
    """同步用的消息行（浏览器 Dexie 里 `messages` 的服务端镜像）。

    前端私有结构（toolCalls / clarification / usage …）整包存 JSONB：拆成列等于前端每改一次结构
    都要改建库脚本。`seq` 只在插入时由服务端赋值、之后不变，是同一会话内跨设备顺序的唯一依据。
    """

    __tablename__ = "message"
    __table_args__ = (
        Index("ix_message_pull", "user_id", "version"),
        # 只留唯一约束：它已经建了 `(conversation_id, seq)` 的 btree，再建同列的普通索引
        # 只增加写放大（消息是最热的写表），换不到任何查询计划。
        UniqueConstraint("conversation_id", "seq", name="uq_message_conversation_seq"),
        # 冗余的 `user_id` 用复合外键绑死到会话归属：只靠「每条 INSERT 都记得传 user_id」
        # 的话，漏一次就会让 `pull`（按 `Message.user_id` 过滤）把别人的消息投给错误租户。
        # 级联删仍能到消息：删 `user` → 级联删 `conversation` → 再级联删 `message`。
        ForeignKeyConstraint(
            ["conversation_id", "user_id"],
            ["conversation.id", "conversation.user_id"],
            name="fk_message_conversation_user",
            ondelete="CASCADE",
        ),
        enum_check("role", MESSAGE_ROLES, name="ck_message_role"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 与 conversation.user_id 冗余一份：拉取时不必 join，索引能直接命中。
    user_id: Mapped[uuid.UUID] = mapped_column(GUID, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    client_rev: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
