"""工具审计查询的响应模型（管理端）。

字段与 `tool_audit` 表逐项对应；这里刻意不回任何入参值、命令正文或工具输出——
落库时就没有存，响应层更不该有地方产生它们（见 `app/services/tool_audit.py` 的隐私契约）。
"""

import uuid
from datetime import datetime

from pydantic import BaseModel


class ToolAuditRead(BaseModel):
    """一行工具审计：来源（审批如何放行）× 结果（执行成败）× 耗时，参数只有哈希与键名。"""

    id: int
    user_id: uuid.UUID
    conversation_id: str | None
    tool_name: str
    risk_level: str | None
    approval_source: str
    #: 规范化入参的 sha256 hex；只作回放比对，不替代 approval_token 签名。
    args_hash: str
    #: 顶层参数键名（排序后），绝不含值。
    arg_keys: list[str]
    result_status: str
    #: 实际执行耗时；denied/deferred 未执行故为 None。
    duration_ms: int | None
    created_at: datetime


class ToolAuditPage(BaseModel):
    """`GET /api/admin/tool-audit` 的响应：筛选后总数 + 当前页（与管理端用户列表同形状）。"""

    items: list[ToolAuditRead]
    total: int
    limit: int
    offset: int
