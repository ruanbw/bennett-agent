"""管理端工具审计查询：按用户/工具/审批来源/时间窗分页列出行。

工具审计是管理面（它回答「谁的哪次调用跑了什么」，含键名与哈希这类排障信息），
因此守卫与整个 `/api/admin` 一致：router 级 `current_admin`（未登录 401、role < admin 403），
不放到用户侧。这里只读，不做导出——导出是另一个决定（范围与格式），本批不做。
"""

import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import ToolAudit, get_async_session
from app.db.models.tool_audit import APPROVAL_SOURCES
from app.schemas.tool_audit import ToolAuditPage, ToolAuditRead
from app.services.auth import current_admin

logger = logging.getLogger(__name__)

#: `approval_source` 过滤的取值集合（与表 CHECK 的来源集合同源）：Query pattern 在入口
#: 挡成 422，拼错的来源不会悄悄变成「查不到任何行」。
APPROVAL_SOURCE_PATTERN = "^(" + "|".join(APPROVAL_SOURCES) + ")$"

router = APIRouter(
    prefix="/api/admin/tool-audit",
    tags=["admin"],
    dependencies=[Depends(current_admin)],
)


def _tool_audit_read(row: ToolAudit) -> ToolAuditRead:
    return ToolAuditRead(
        id=row.id,
        user_id=row.user_id,
        conversation_id=row.conversation_id,
        tool_name=row.tool_name,
        risk_level=row.risk_level,
        approval_source=row.approval_source,
        args_hash=row.args_hash,
        arg_keys=list(row.arg_keys or []),
        result_status=row.result_status,
        duration_ms=row.duration_ms,
        created_at=row.created_at,
    )


@router.get("", response_model=ToolAuditPage, summary="分页列出工具执行与审批审计")
async def list_tool_audits(
    user_id: uuid.UUID | None = Query(None, description="按用户 id 精确过滤"),  # noqa: B008
    tool_name: str | None = Query(None, max_length=128, description="按工具名精确过滤（含 MCP 前缀名）"),
    approval_source: str | None = Query(
        None,
        pattern=APPROVAL_SOURCE_PATTERN,
        description="按审批来源过滤：preauthorized/approved/denied/deferred",
    ),
    created_from: datetime | None = Query(None, description="创建时间下界（含）"),  # noqa: B008
    created_to: datetime | None = Query(None, description="创建时间上界（不含）"),  # noqa: B008
    limit: int = Query(50, ge=1, le=200),  # noqa: B008
    offset: int = Query(0, ge=0),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """列出审计行（最新在前）。筛选必须发生在计数之前，`total` 才是筛选后的总数。"""
    stmt = select(ToolAudit)
    if user_id is not None:
        stmt = stmt.where(ToolAudit.user_id == user_id)
    cleaned_tool = (tool_name or "").strip()
    if cleaned_tool:
        stmt = stmt.where(ToolAudit.tool_name == cleaned_tool)
    if approval_source is not None:
        stmt = stmt.where(ToolAudit.approval_source == approval_source)
    if created_from is not None:
        stmt = stmt.where(ToolAudit.created_at >= created_from)
    if created_to is not None:
        stmt = stmt.where(ToolAudit.created_at < created_to)

    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = (
        await session.scalars(
            stmt.order_by(ToolAudit.created_at.desc(), ToolAudit.id.desc()).limit(limit).offset(offset)
        )
    ).all()
    return ToolAuditPage(
        items=[_tool_audit_read(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
