"""聊天附件表：对象存储原件的元数据

Revision ID: 0004_attachment
Revises: 0003_sanitize_context_window
Create Date: 2026-12-13

开发库由启动时的 `sql/init.sql` 建表（已含这张表）；这条迁移服务生产环境的增量升级。
`IF NOT EXISTS` 让两条路径都幂等：新库跑迁移时表已存在，不会报错。

`storage_key` 的唯一约束是安全边界的一部分：键由服务端用「用户 id + 随机 UUID」拼成，
唯一约束保证一次键碰撞不会让两条记录指向同一个对象。`used_at` 的部分索引只收从未被
聊天引用的孤儿行，回收循环按它清理「上传了但没发出去」的文件。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_attachment"
down_revision: str | None = "0003_sanitize_context_window"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CREATE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS attachment (
        id           UUID         NOT NULL PRIMARY KEY,
        user_id      UUID         NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
        filename     VARCHAR(200) NOT NULL,
        content_type VARCHAR(100) NOT NULL,
        kind         VARCHAR(16)  NOT NULL,
        size_bytes   BIGINT       NOT NULL,
        token_estimate INTEGER    NOT NULL,
        storage_key  VARCHAR(512) NOT NULL UNIQUE,
        created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        used_at      TIMESTAMPTZ,
        CONSTRAINT ck_attachment_kind CHECK (kind IN ('image', 'text'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_attachment_user_created ON attachment (user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_attachment_gc ON attachment (created_at) WHERE used_at IS NULL",
)


def upgrade() -> None:
    for statement in CREATE_SQL:
        op.execute(statement)


def downgrade() -> None:
    # 只删元数据：对象存储里的原件由部署侧的桶生命周期规则回收。DROP 级联不掉 S3 对象，
    # 这里也不假装能回滚它。
    op.execute("DROP TABLE IF EXISTS attachment")
