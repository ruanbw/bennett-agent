"""管理动作审计服务：结构化落库（best-effort）与分页查询。

与既有文本日志双写、互不替代：文本日志（`provider_write` 等）继续留在日志文件里，
本模块把同一次成功的管理写操作落成可查询的 `admin_audit` 行。落库是 **best-effort**：
已成功的管理操作绝不能因为审计写失败而失败——本模块的写入函数吞掉一切数据库异常
只记日志，调用方无需再包一层 try（`CancelledError` 除外，必须原样上抛，
与 `usage_ledger.record_turn_usage` 同一契约）。

契约：只记 who/what/when 与**字段名**。`changed_fields` 只能传字段名数组，
密钥、密码、配置原文值一律不进任何列；`ip` 只传端点层拿到的真实客户端地址，
取不到就传 None，不伪造。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AdminAudit, async_session_maker

logger = logging.getLogger(__name__)


async def record_admin_audit(
    actor_user_id: uuid.UUID | None,
    actor_email: str | None,
    action: str,
    target_type: str,
    target_id: str | uuid.UUID | None,
    changed_fields: Iterable[str] | None,
    ip: str | None = None,
    *,
    session_factory=None,  # noqa: ANN001 - async_session_maker 或其替身，须返回异步上下文管理器
) -> None:
    """把一次成功的管理写操作落一行审计。**best-effort：失败只记日志，绝不外抛。**

    - 开独立 session 插入并 commit，与本次管理操作自身的读写无关；审计写失败
      （库抖动、约束冲突）不能让已成功的写操作变成失败，所以整段包在 try 里吞异常。
      唯一例外是 `CancelledError`：那是客户端/停机取消，必须原样上抛。
    - `actor_user_id`/`actor_email` 为 None 表示没有操作者身份（环境变量引导、脚本、
      内部调用）——照样留痕，两列落 NULL，靠 `action`/`target_type` 仍可追溯。
    - `target_id` 转字符串存，兼容 UUID 与配置 key。
    - `changed_fields` 只存字段名：调用方传什么就存什么，本函数不做任何值校验之外的
      加工——传值进来是调用方的契约违反，见模块 docstring。
    """
    factory = session_factory if session_factory is not None else async_session_maker
    try:
        async with factory() as session:
            session.add(
                AdminAudit(
                    actor_user_id=actor_user_id,
                    actor_email=actor_email,
                    action=action,
                    target_type=target_type,
                    target_id=str(target_id) if target_id is not None else None,
                    changed_fields=list(changed_fields or []),
                    ip=ip,
                )
            )
            await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - best-effort 契约：见 docstring，落库失败不影响管理操作
        logger.exception(
            "记录管理审计失败，本次管理操作不受影响 (actor_user_id=%s, action=%s, target_type=%s, target_id=%s)",
            actor_user_id,
            action,
            target_type,
            target_id,
        )


async def list_admin_audit(
    session: AsyncSession,
    *,
    limit: int = 50,
    offset: int = 0,
    action: str | None = None,
    target_type: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> tuple[list[AdminAudit], int]:
    """分页列出审计行（最新在前），可选按 action/target_type/actor/时间窗过滤。

    时间窗是 `[start, end)` 半开区间（与 `usage_ledger` 的月份窗口同一口径）：
    `end` 恰为边界的整秒不会被漏掉，`start` 含边界。`total` 是筛选后总数，
    筛选必须发生在计数之前（见用户列表端点的同一约束）。
    """
    stmt = select(AdminAudit)
    if action:
        stmt = stmt.where(AdminAudit.action == action)
    if target_type:
        stmt = stmt.where(AdminAudit.target_type == target_type)
    if actor_user_id is not None:
        stmt = stmt.where(AdminAudit.actor_user_id == actor_user_id)
    if start is not None:
        stmt = stmt.where(AdminAudit.created_at >= start)
    if end is not None:
        stmt = stmt.where(AdminAudit.created_at < end)

    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    # id 降序作同秒并列键：同一事务里 now() 相同，按时间单键排序分页会重/漏行。
    stmt = stmt.order_by(AdminAudit.created_at.desc(), AdminAudit.id.desc()).limit(limit).offset(offset)
    rows = (await session.scalars(stmt)).all()
    return list(rows), int(total)
