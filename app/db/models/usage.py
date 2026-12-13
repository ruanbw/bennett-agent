"""每轮对话的 token 账本：持久化的权威用量记录，与进程内指标计数器分工。

计数器（`chat_prompt_tokens_total` 等）只为观测、重启归零且没有用户维度；
这张表按轮落库后才能按人/按模型汇总，也才能作为月度预算拦截读当月已用的依据
（`app/services/usage_ledger.py:get_month_spend`）。账本本身只记账与读取，不拦截。
只记 token，不参与任何金额计算——
价格在提供商侧，账本里存钱数只会让两边口径对不上。
"""

import uuid
from datetime import datetime, timezone

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UsageLedger(Base):
    """一轮对话的真实 token 用量（上游回报，非估算）。

    列口径与 `app/services/usage.py:TurnUsage` 逐项对应，两处改名必须同步：
    `prompt_tokens` 是计费口径（本轮所有请求的 prompt 之和，工具轮会发多次请求、
    每次完整计费）；`context_tokens` 是最后一次请求的上下文长度，是单轮快照而
    非可累加量，汇总时绝不能对它求和，只作单轮记录留档。
    `cache_read_tokens` 是 `context_tokens` 的子集，不是额外开销。
    `TurnUsage` 没有 cache_write 之类的字段，故不设对应列；上游没回 usage 的
    轮次整轮不落（与用量事件一致），不补 0 行冒充真实用量。
    """

    __tablename__ = "usage_ledger"
    __table_args__ = (
        # 用户端 `/api/usage/me` 的形状：WHERE user_id=? AND created_at 在月窗口内。
        Index("ix_usage_ledger_user_created", "user_id", "created_at"),
        # 管理端按月汇总的形状：created_at 定窗口、model 做分组键。
        Index("ix_usage_ledger_created_model", "created_at", "model"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 会话标识（`sess_<...>`，即 ChatRequest.session_id，与 conversation.id 同型）。
    #: 可空：客户端没带 session_id 的轮次照样记账，只是无法归到具体会话。
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 真正回答本轮的模型路由键（answered_by）：备用模型接手时记它的名，
    #: 否则成本会被记到主模型头上、按模型的报表从此对不上。
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    #: 计费口径：本轮所有请求的 prompt token 之和（见类 docstring）。
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: 本轮所有请求的输出 token 之和（completion）。
    completion_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: 命中上游提示缓存的部分（context_tokens 的子集），单轮快照口径。
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: 最后一次请求的 prompt token 数 = 当前上下文长度。不可累加，见类 docstring。
    context_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=text("now()")
    )
