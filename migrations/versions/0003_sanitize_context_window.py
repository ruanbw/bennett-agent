"""清理不可用的模型窗口：`context_window < 4096` 一律当「未知」

Revision ID: 0003_sanitize_context_window
Revises: 0002_sync_tombstone_gc
Create Date: 2026-12-05

为什么需要一条数据迁移：管理后台与上游同步的校验已经改成「<4096 视为未知」，但**库里已有的行
不会自动修复**。这些行的窗口算出的 `limit_tokens` 是 0，该模型下每条对话都判超限，而管理员看到
的是一条合法配置——除了改库没有别的出口。

改成 NULL 而不是删模型：窗口缺失会退回 `token_budget` 的「上游没报就放行 / 用备用窗口」路径，
模型恢复可用；管理员之后可以在后台重新填一个正确的值。删模型则是不可逆的功能损失。
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0003_sanitize_context_window"
down_revision: str | None = "0002_sync_tombstone_gc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: 与 `app/services/model_service/limits.MIN_CONTEXT_WINDOW` 保持一致。迁移是历史快照，
#: 不 import 应用常量：将来阈值再变时，这条迁移仍应只修「当时已经不可用」的那批行。
MIN_USABLE_CONTEXT_WINDOW = 4096

SANITIZE_SQL = (
    "UPDATE provider_model SET context_window = NULL "
    f"WHERE context_window IS NOT NULL AND context_window < {MIN_USABLE_CONTEXT_WINDOW}"
)


def upgrade() -> None:
    """低于可用下界的窗口置 NULL（视为未知），让这些模型恢复可用。"""
    op.get_bind().execute(text(SANITIZE_SQL))


def downgrade() -> None:
    """不恢复：原值已经证明不可用，而且没有地方保存它。"""
