"""用户端用量端点：登录用户查自己某月的 token 合计（账本口径）。

管理端的全站汇总在 `app/api/admin.py` 同名小节，两边共用
`app/services/usage_ledger.py` 的汇总函数与 `month` 参数口径。
这里只做参数与响应模型：登录依赖、月份窗口解析、把服务层结果铺成响应。
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import User, get_async_session
from app.schemas.usage import MONTH_PATTERN, ModelUsageBreakdown, MyUsageResponse
from app.services import usage_ledger
from app.services.auth import current_active_user

router = APIRouter(prefix="/api/usage", tags=["usage"])

#: `?month=YYYY-MM`：不传用当前月（UTC）。pattern 在入口挡格式（FastAPI 422），
#: 服务层 `month_range` 另有独立校验兜直接调用，两处共用 schemas 里的同一常量。
MONTH_QUERY = Query(
    None,
    pattern=MONTH_PATTERN,
    description="统计窗口 YYYY-MM（UTC）；不传用当前月",
)


def _month_window(month: str | None) -> tuple[datetime, datetime, str]:
    """月份参数 → 服务层窗口；格式非法回 422（与 Query pattern 同一口径）。

    走到这里的非法值只可能是绕过入口校验的直接调用——HTTP 路径已被 pattern
    挡下——但两条路径的错误形状保持一致，免得调用方看到两种「月份写错了」。
    """
    try:
        return usage_ledger.month_range(month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/me", response_model=MyUsageResponse, summary="获取本人本月 token 用量")
async def my_usage(
    month: str | None = MONTH_QUERY,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> MyUsageResponse:
    """本月（或 `?month=` 指定月）合计 + 按模型拆分，只含登录用户自己的行。

    汇总读持久账本而非进程内计数器：计数器没有用户维度、重启归零，
    用它回答「我这个月用了多少」必然是错的（见 `usage_ledger` 模块说明）。
    """
    start, end, label = _month_window(month)
    summary = await usage_ledger.summarize_user_month(session, user.id, start, end)
    totals = summary.totals
    return MyUsageResponse(
        month=label,
        prompt_tokens=totals.prompt_tokens,
        completion_tokens=totals.completion_tokens,
        cache_read_tokens=totals.cache_read_tokens,
        turns=totals.turns,
        by_model=[
            ModelUsageBreakdown(
                model=item.model,
                prompt_tokens=item.prompt_tokens,
                completion_tokens=item.completion_tokens,
                cache_read_tokens=item.cache_read_tokens,
                turns=item.turns,
            )
            for item in summary.by_model
        ],
    )
