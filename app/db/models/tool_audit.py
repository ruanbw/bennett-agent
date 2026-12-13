"""工具执行审计：每次受管工具调用的执行与审批结局，与 `sandbox_command` 分工。

`sandbox_command` 只记沙箱命令明细（命令正文与截断输出），是沙箱内部的排障记录；
本表记的是**工具层**的一次调用：工具名、风险等级、审批来源（预授权直行 / 续跑批准 /
续跑拒绝 / 本轮暂缓）、执行结果与耗时。全部受管工具（内置 + MCP）都经 runtime 的
统一执行包装点落这一行。

隐私契约：绝不落 args 原文、命令正文或工具输出——`args_hash` 是规范化入参的 sha256，
`arg_keys` 只存顶层参数键名。哈希只防回放比对，不替代 `approval_token` 的 MAC 签名
（签名证明「服务端发过这组调用」，哈希只让审计行能回答「是不是同一份参数」）。
列、CHECK 与索引与 `sql/init.sql` 的 `tool_audit` 段逐字一致。
"""

import uuid
from datetime import datetime, timezone

from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

#: 审批来源的全部取值：闸门放行直接执行 / 续跑批准后执行 / 续跑拒绝未执行 / 本轮暂缓等审批。
APPROVAL_SOURCES: tuple[str, ...] = ("preauthorized", "approved", "denied", "deferred")

#: 结果状态的全部取值：真执行成功 / 真执行失败 / 被拒绝未执行 / 暂缓未执行。
RESULT_STATUSES: tuple[str, ...] = ("success", "error", "denied", "deferred")

#: 来源 × 结果的合法组合（与 init.sql 的 ck_tool_audit_source_result 逐字一致）：
#: 执行过的调用只能记 success/error；denied/deferred 与未执行绑定。
SOURCE_RESULT_CHECK = (
    "(approval_source IN ('preauthorized', 'approved') AND result_status IN ('success', 'error')) "
    "OR (approval_source = 'denied' AND result_status = 'denied') "
    "OR (approval_source = 'deferred' AND result_status = 'deferred')"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ToolAudit(Base):
    """一次工具调用的执行/审批审计行（隐私契约见模块 docstring）。

    一次调用只落一行结局：预授权直行与续跑批准都在真执行后记（`approval_source` 区分来源，
    成功/失败记在 `result_status`）；被拒绝在续跑决定消费处记 `denied`；需审批在本轮闸门处
    记 `deferred`。同一调用被暂缓后再批准执行会有两行（一行 deferred、一行 approved+结果），
    那是生命周期上的两个时刻，不是同一结局记两遍。
    """

    __tablename__ = "tool_audit"
    __table_args__ = (
        CheckConstraint(SOURCE_RESULT_CHECK, name="ck_tool_audit_source_result"),
        # 管理端按用户查的形状：WHERE user_id=? ORDER BY created_at DESC。
        Index("ix_tool_audit_user_created", "user_id", "created_at"),
        # 管理端按工具名查的形状：WHERE tool_name=? ORDER BY created_at DESC。
        Index("ix_tool_audit_tool_created", "tool_name", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 会话标识（`sess_<...>`，与 conversation.id 同型）。可空：没带会话的调用照样记。
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 工具名（含 MCP 的 `<server>__<tool>` 前缀名）。
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 调用当时的风险等级（`RiskLevel` 取值）；无分级时为空，未知分级按原样字符串记。
    risk_level: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approval_source: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 规范化入参的 sha256 hex（见 `app/services/tool_audit.py:hash_tool_args`）。
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 只存参数键名（排序后的顶层键列表），绝不存值。
    arg_keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    result_status: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 实际执行耗时；denied/deferred 未执行故为 NULL。
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=text("now()")
    )
