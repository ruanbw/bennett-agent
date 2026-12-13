"""用量账本的读取契约：用户查自己、管理端查全站，字段口径与账本列同名。

金额不在这里：账本只记 token（见 `app/db/models/usage.py`），价格换算应由
拿到这些数字的一方按当时价目做，服务端不替它定价。
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

#: `?month=YYYY-MM` 的形状（月份 01-12）。写进 Query 的 pattern 由 FastAPI 在
#: 入口挡成 422；服务层另用同一常量做独立校验兜底直接调用的路径，两处共用这一个常量，
#: 免得分叉（分叉的样子是「API 文档说能传的月份、服务层拒绝」）。
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


class TokenTotals(BaseModel):
    """一个窗口内的 token 合计。`turns` 是账本行数（一行 = 一轮），不是请求数：
    一轮里有工具调用会发多次请求，但只落一行。
    """

    prompt_tokens: int = Field(description="计费口径的 prompt token 之和（每轮 billed 之和）")
    completion_tokens: int = Field(description="输出 token 之和")
    cache_read_tokens: int = Field(description="命中提示缓存的 token 之和（context 的子集口径累加）")
    turns: int = Field(description="窗口内的轮次数（账本行数）")


class ModelUsageBreakdown(TokenTotals):
    """按模型的拆分；`model` 是路由键（answered_by），不是上游真实模型 id。"""

    model: str = Field(description="真正回答那些轮次的模型路由键")


class UserUsageBreakdown(TokenTotals):
    """按用户的拆分（管理端汇总用）。"""

    user_id: uuid.UUID = Field(description="用户主键")


class MyUsageResponse(TokenTotals):
    """登录用户某月用量：合计平铺在顶层，另带按模型拆分。

    没有 `context_tokens` 合计：它是单轮上下文长度的快照，求和没有意义，
    若前端需要单轮值应看对话流的 `usage` 事件而不是这里的累计。
    """

    month: str = Field(description="统计窗口，格式 YYYY-MM（UTC）")
    by_model: list[ModelUsageBreakdown] = Field(default_factory=list, description="按模型拆分")


class AdminUsageSummaryResponse(TokenTotals):
    """管理端某月全站用量：合计 + 按模型 / 按用户两个拆分。"""

    month: str = Field(description="统计窗口，格式 YYYY-MM（UTC）")
    by_model: list[ModelUsageBreakdown] = Field(default_factory=list, description="按模型拆分")
    by_user: list[UserUsageBreakdown] = Field(default_factory=list, description="按用户拆分")
