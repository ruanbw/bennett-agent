"""后台 run 的持久化记录：一次被拉长的一轮对话的服务端行（设计 `docs/design/background-runs.md` §3）。

run 是「生成与 HTTP 解耦」后的生命周期单位：事件正文住 Redis List（热存、可过期），
本表只存状态与游标——Postgres 是状态面权威，迁移一律走条件 UPDATE 抢占（见 lease.py 的
`mark_destroying` 先例）。请求原文（历史、`ChatRequest` 整包）刻意不进本表：它只在 segment
启动瞬间的内存里活着、进程死了就丢，这是设计 §3.1「不恢复在途流」的直接后果。
"""

import uuid
from datetime import datetime, timezone

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, enum_check

#: run 状态机取值（设计 §3.2）。拼错一个字母，后面的部分唯一索引谓词就不匹配、
#: 「每用户至多一个在途 run」会静默失效——所以 CHECK 与本常量逐字一致（`ck_chat_run_state`），
#: 且常量只能住在本模型模块：service 反过来依赖本模块，环就靠这份复写避开
#: （与 `LEASE_STATES` 同一取舍）。`cancelled`/`paused` 一期只建取值、不产生对应迁移
#: （取消是二期 §4.3；`paused` 的 `running → paused` 边一期不存在，见设计 §3.2 注）。
CHAT_RUN_STATES: tuple[str, ...] = (
    "queued",
    "running",
    "waiting_approval",
    "paused",
    "completed",
    "failed",
    "cancelled",
)

#: 在途（占每用户 1 个唯一名额）的状态集，与下面部分唯一索引的谓词逐字一致。
CHAT_RUN_ACTIVE_STATES: tuple[str, ...] = ("queued", "running", "waiting_approval", "paused")

#: 终态：无出边，重复请求命中终态直接回当前快照（幂等，设计 §3.2 末行）。
CHAT_RUN_TERMINAL_STATES: tuple[str, ...] = ("completed", "failed", "cancelled")


def new_run_id() -> str:
    """生成 run 标识：`run_` 前缀 + uuid4 的 32 位 hex（与沙箱租约 `sbx_<32 hex>` 同型）。

    前缀只为可读与日志辨认，不携带语义：后 122 位随机熵就是设计 §9 说的「不可枚举」，
    但寻址照样走 `(id, user_id)` 双条件查——不可猜不等于可信。
    """
    return f"run_{uuid.uuid4().hex}"


class ChatRun(Base):
    """一轮对话被解绑为后台任务后的服务端行：一行 = 一个 run（一轮可能被拉长的对话）。

    并发上限靠部分唯一索引 `ux_chat_run_one_active_per_user` 在库层兜底（每用户至多一个在途
    run；一用户一台沙箱一间 workspace，两个 run 并发 exec 必然互相覆盖，见设计 §5.1），
    不靠「先查后写」——先查后写在并发下必被双写穿过。
    """

    __tablename__ = "chat_run"
    __table_args__ = (
        Index(
            "ux_chat_run_one_active_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running', 'waiting_approval', 'paused')"),
        ),
        # 「我的在途 run」列表的形状：WHERE user_id=? AND state 在在途集 ORDER BY created_at DESC。
        Index("ix_chat_run_user_created", "user_id", text("created_at DESC")),
        enum_check("state", CHAT_RUN_STATES, name="ck_chat_run_state"),
    )

    #: `run_<uuid4 hex>`，服务端生成，对外寻址键。它是客户端持有并回传的东西（续看、审批
    #: 续跑都靠它），形态与命名见 `new_run_id`；与 pydantic-ai 的框架内 `run_id` 是两回事。
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: 归属判据，所有读写都带它（与 `message.user_id` 冗余列同理）：不属于当前用户与不存在
    #: 在端点层统一回 404，避免存在性探测（设计 §9）。
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 客户端会话标识 `sess_<...>`，与 `conversation.id` 同型。可空：现行请求不强制带会话，
    #: 不带时 run 照样跑，只是终态对不上任何会话行（设计 §3.1）。
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 状态机当前态，取值见 `CHAT_RUN_STATES`；迁移只能用条件 UPDATE 一条语句完成，
    #: 不许先读后写（并发下必错，见设计 §3.2）。
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 已启动的 segment 序号，从 1 起；审批续跑起新 segment 时 +1（设计 §3.1/§4.4）。
    segment_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: 最后一个已落事件日志的 seq（0 = 无事件）；seq 从 1 起等于 Redis List 下标 +1
    #: （设计 §3.3）。executor 每攒一小批事件回写一次，快照端点不必读 Redis 即能答「到第几条」。
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: 启动时解析出的模型路由键的快照（存键名，不存目标/密钥）；续 segment 时重新解析 snapshot，
    #: 本列只作请求没带 model 时的回退口径（设计 §4.1）。角色无权等解析残缺结果时可能为空串，
    #: 故不设 NOT NULL——插入不该因为「马上要失败的一轮」先炸一次。
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: 客户端那条助手消息的 id（一期前端从请求带入才有；设计 §3.1 只存不用做寻址，
    #: 恢复入口靠它把事件拼回既有落库行）。服务端不解释它、不校验真伪。
    client_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: run 级硬 deadline（启动时 `created_at + CHAT_BACKGROUND_RUN_MAX_SECONDS` 算出）；
    #: 之后只会因为沙箱硬 TTL 双 cap 被收窄、永不向后放宽（设计 §5.2）。
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: 取消请求时刻，非空即「已请求、未必已生效」。一期没有取消端点，列先建好给二期（设计 §4.3）。
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 当前 segment 所在进程实例 id，仅供记录与排障，不是路由键（设计 §3.1）。
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 终态失败的类别短语（如 `timeout`、`event_store_unavailable`、`approval_expired`）：
    #: 只存类别不存原文，与 `StreamError.code` 同纪律（设计 §3.1）；原文可能带上游 URL 与内部信息。
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    #: 每次状态迁移与 `last_seq` 写回时刷新。注意它不做存活判据：长工具执行（300s）期间
    #: 不产事件、它不动，判死靠二期的 worker 存活键（设计 §5.5）。
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    #: 进入任一终态的服务端时刻；`waiting_approval`/`paused` 不是终态故为空。
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
