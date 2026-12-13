"""用量账本服务：把一轮的真实用量落库，并按月汇总供读取接口使用。

与进程内计数器（`chat_service._record_token_usage`）并列调用、互不替代：
计数器是进程内观测（重启归零、没有用户维度），账本是权威记录。按月汇总
（`summarize_*`）供读取接口使用，`get_month_spend` 供对话入口的月度预算拦截读当月已用。
落库是 **best-effort**：已完成的对话轮次绝不能因为记账失败而失败——
本模块的写入函数吞掉一切数据库异常只记日志，调用方无需再包一层 try。
（`CancelledError` 除外：客户端断开时必须原样上抛，否则取消语义被吞掉。）
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import UsageLedger, async_session_maker
from app.schemas.usage import MONTH_PATTERN
from app.services.usage import TurnUsage

logger = logging.getLogger(__name__)

_MONTH_RE = re.compile(MONTH_PATTERN)


@dataclass(frozen=True)
class TokenTotals:
    """窗口内合计（服务层形状，与 `app/schemas/usage.py` 的同名模型对应）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    turns: int = 0


@dataclass(frozen=True)
class ModelUsage(TokenTotals):
    model: str = ""


@dataclass(frozen=True, kw_only=True)
class UserUsage(TokenTotals):
    # `usage_ledger.user_id` 列 NOT NULL（且无登录身份的轮次在 `record_turn_usage` 跳过），
    # 分组行恒有具体用户；kw_only 才能让本字段必填而不被基类默认值顺序挡住。
    user_id: uuid.UUID


@dataclass(frozen=True)
class UserMonthSummary:
    """`summarize_user_month` 的结果：合计 + 按模型拆分。"""

    totals: TokenTotals = field(default_factory=TokenTotals)
    by_model: list[ModelUsage] = field(default_factory=list)


@dataclass(frozen=True)
class AdminMonthSummary:
    """`summarize_admin_month` 的结果：合计 + 按模型、按用户拆分。"""

    totals: TokenTotals = field(default_factory=TokenTotals)
    by_model: list[ModelUsage] = field(default_factory=list)
    by_user: list[UserUsage] = field(default_factory=list)


def month_range(month: str | None, *, now: datetime | None = None) -> tuple[datetime, datetime, str]:
    """把 `YYYY-MM`（不传 = 当前月，UTC）折算成 `[start, end)` 半开窗口。

    半开区间是刻意的：`created_at >= start AND created_at < end` 能命中
    `(user_id, created_at)` 索引的前缀范围扫描，月末最后一刻不会溢出到下个月，
    也不需要先算「这个月有 30 天还是 31 天」。格式非法抛 `ValueError`，由调用方
    （API 层）翻成 422；API 的 Query pattern 先挡一道，这里是直接调用时的兜底。
    """
    if month is None:
        current = now or datetime.now(timezone.utc)
        start = datetime(current.year, current.month, 1, tzinfo=timezone.utc)
        label = f"{start.year:04d}-{start.month:02d}"
    else:
        if not _MONTH_RE.match(month):
            raise ValueError(f"月份格式不合法，应为 YYYY-MM，收到: {month!r}")
        year, month_no = int(month[0:4]), int(month[5:7])
        if year < 1:
            raise ValueError(f"月份格式不合法，应为 YYYY-MM，收到: {month!r}")
        start = datetime(year, month_no, 1, tzinfo=timezone.utc)
        label = month
    if start.month == 12:
        end = datetime(start.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(start.year, start.month + 1, 1, tzinfo=timezone.utc)
    return start, end, label


async def record_turn_usage(
    user_id: uuid.UUID | None,
    conversation_id: str | None,
    model: str,
    usage: TurnUsage,
    *,
    session_factory=None,  # noqa: ANN001 - async_session_maker 或其替身，须返回异步上下文管理器
) -> None:
    """把一轮用量落一行账本。**best-effort：失败只记日志，绝不外抛。**

    契约要点：
    - 开独立 session 插入并 commit，与对话本身的读写无关；账本写失败（库抖动、
      约束冲突）不能让已完成的轮次失败 interval，所以整段包在 try 里吞异常。
      唯一例外是 `CancelledError`：那是客户端/停机取消，必须原样上抛。
    - `user_id` 为 `None`（测试或非 HTTP 调用方，没有登录身份）直接跳过：
      账本行必须能归到具体用户，为它编一个假用户比不记更糟。
    - `prompt_tokens` 取计费口径 `billed_prompt_tokens`（本轮所有请求之和），
      不是 `context_tokens`（最后一次请求的上下文长度）；两者口径见 `usage.py`。
    - `conversation_id` 存会话标识（`ChatRequest.session_id`，`sess_<...>`），
      可空：客户端没带时轮次照样落账，只是归不到具体会话。
    """
    if user_id is None:
        logger.debug("无登录身份，本轮用量不落账本 (model=%s)", model)
        return
    factory = session_factory if session_factory is not None else async_session_maker
    try:
        async with factory() as session:
            session.add(
                UsageLedger(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    model=model,
                    prompt_tokens=usage.billed_prompt_tokens,
                    completion_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    context_tokens=usage.context_tokens,
                )
            )
            await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - best-effort 契约：见 docstring，落库失败不影响对话
        logger.exception(
            "用量落账本失败，本轮对话不受影响 (user_id=%s, model=%s, conversation_id=%s)",
            user_id,
            model,
            conversation_id,
        )


def _as_int(value: object) -> int:
    """汇总结果整形：SUM 在空集上是 NULL（已用 coalesce 兜，但行内仍可能为 None）。

    PG 的 SUM(numeric/bigint) 可能回 Decimal，COUNT 回 int，字符串数值也可能出现；
    其余外来值不是合法汇总结果，抛 TypeError 而不是硬转（与原 `int(value or 0)` 的失败路径一致）。
    """
    if not value:
        return 0
    if isinstance(value, (int, float, str, Decimal)):
        return int(value)
    raise TypeError(f"无法整形为 int 的汇总值: {value!r}")


def _totals_from_row(row) -> TokenTotals:  # noqa: ANN001
    return TokenTotals(
        prompt_tokens=_as_int(row[0]),
        completion_tokens=_as_int(row[1]),
        cache_read_tokens=_as_int(row[2]),
        turns=_as_int(row[3]),
    )


def _window_conditions(start: datetime, end: datetime):
    return (UsageLedger.created_at >= start, UsageLedger.created_at < end)


async def get_month_spend(
    session: AsyncSession,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> int:
    """某用户在 `[start, end)` 内的已用 token 总量：`prompt_tokens + completion_tokens`。

    这是月度预算拦截的判据（见 `app/api/chat.py` 的 `enforce_monthly_token_budget`），
    口径与汇总端点同源、与 `USAGE_MONTHLY_TOKEN_BUDGET_PER_USER` 的说明一致：
    `prompt_tokens` 是计费口径（本轮所有请求的 prompt 之和），`completion_tokens`
    是输出之和；`cache_read_tokens` 是 prompt 的子集、加进来就是双计，刻意不加；
    `context_tokens` 是单轮快照不可累加，同样不在内。没落过账的月份 `SUM` 为 NULL，
    coalesce 兜成 0。单条语句，条件形状与 `summarize_user_month` 相同，命中
    `(user_id, created_at)` 索引的前缀范围扫描。
    """
    conditions = (UsageLedger.user_id == user_id, *_window_conditions(start, end))
    row = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(UsageLedger.prompt_tokens + UsageLedger.completion_tokens),
                    0,
                )
            ).where(*conditions)
        )
    ).one()
    return _as_int(row[0])


async def summarize_user_month(
    session: AsyncSession,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> UserMonthSummary:
    """某用户在 `[start, end)` 内的合计与按模型拆分（只查该用户自己的行）。"""
    conditions = (UsageLedger.user_id == user_id, *_window_conditions(start, end))
    totals_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(UsageLedger.prompt_tokens), 0),
                func.coalesce(func.sum(UsageLedger.completion_tokens), 0),
                func.coalesce(func.sum(UsageLedger.cache_read_tokens), 0),
                func.count(),
            ).where(*conditions)
        )
    ).one()

    by_model_rows = (
        await session.execute(
            select(
                UsageLedger.model,
                func.coalesce(func.sum(UsageLedger.prompt_tokens), 0),
                func.coalesce(func.sum(UsageLedger.completion_tokens), 0),
                func.coalesce(func.sum(UsageLedger.cache_read_tokens), 0),
                func.count(),
            )
            .where(*conditions)
            .group_by(UsageLedger.model)
            .order_by(UsageLedger.model)
        )
    ).all()

    return UserMonthSummary(
        totals=_totals_from_row(totals_row),
        by_model=[
            ModelUsage(
                model=str(row[0]),
                prompt_tokens=_as_int(row[1]),
                completion_tokens=_as_int(row[2]),
                cache_read_tokens=_as_int(row[3]),
                turns=_as_int(row[4]),
            )
            for row in by_model_rows
        ],
    )


async def summarize_admin_month(
    session: AsyncSession,
    start: datetime,
    end: datetime,
) -> AdminMonthSummary:
    """全站 `[start, end)` 内的合计与按模型、按用户拆分（管理端汇总用）。"""
    conditions = _window_conditions(start, end)
    totals_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(UsageLedger.prompt_tokens), 0),
                func.coalesce(func.sum(UsageLedger.completion_tokens), 0),
                func.coalesce(func.sum(UsageLedger.cache_read_tokens), 0),
                func.count(),
            ).where(*conditions)
        )
    ).one()

    by_model_rows = (
        await session.execute(
            select(
                UsageLedger.model,
                func.coalesce(func.sum(UsageLedger.prompt_tokens), 0),
                func.coalesce(func.sum(UsageLedger.completion_tokens), 0),
                func.coalesce(func.sum(UsageLedger.cache_read_tokens), 0),
                func.count(),
            )
            .where(*conditions)
            .group_by(UsageLedger.model)
            .order_by(UsageLedger.model)
        )
    ).all()

    by_user_rows = (
        await session.execute(
            select(
                UsageLedger.user_id,
                func.coalesce(func.sum(UsageLedger.prompt_tokens), 0),
                func.coalesce(func.sum(UsageLedger.completion_tokens), 0),
                func.coalesce(func.sum(UsageLedger.cache_read_tokens), 0),
                func.count(),
            )
            .where(*conditions)
            .group_by(UsageLedger.user_id)
            .order_by(UsageLedger.user_id)
        )
    ).all()

    return AdminMonthSummary(
        totals=_totals_from_row(totals_row),
        by_model=[
            ModelUsage(
                model=str(row[0]),
                prompt_tokens=_as_int(row[1]),
                completion_tokens=_as_int(row[2]),
                cache_read_tokens=_as_int(row[3]),
                turns=_as_int(row[4]),
            )
            for row in by_model_rows
        ],
        by_user=[
            UserUsage(
                user_id=row[0],
                prompt_tokens=_as_int(row[1]),
                completion_tokens=_as_int(row[2]),
                cache_read_tokens=_as_int(row[3]),
                turns=_as_int(row[4]),
            )
            for row in by_user_rows
        ],
    )
