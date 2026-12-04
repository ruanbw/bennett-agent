"""同步墓碑回收：`conversation.tombstoned_at` + `sync_counter.purged_before`

Revision ID: 0002_sync_tombstone_gc
Revises: 0001_baseline
Create Date: 2026-11-02

为什么是这两列：
- `tombstoned_at` 是墓碑的**服务端时刻**。此前 `deleted=true` 的行没有任何删除路径，表无界增长，
  每次全量重拉都要翻完所有历史墓碑。要回收就必须知道「什么时候删的」，而客户端的
  `created_at/updated_at` 是客户端可控的（填 1970 就能让新墓碑立刻过期），绝不能拿来当判据。
- `purged_before` 记录「被清掉的墓碑里最大的 version」。删掉墓碑等于删掉删除信号，游标停在它
  之前的客户端再也不会收到那条删除；这一列让 `pull` 报 410 逼它全量重拉。

升级顺序（为什么这样写）：
1. 先 `ADD COLUMN IF NOT EXISTS`（幂等，且线上补列不重写表）；
2. 再把**已有墓碑**的 `tombstoned_at` 回填成 `now()`：不回填的话它们的值全是 NULL，回收条件
   （`tombstoned_at < cutoff`）对 NULL 不成立，等于这些墓碑永远不回收；而如果反过来写成
   `created_at`，一次性升级就会把全部历史墓碑按客户端时间清空——删除信号当场丢光。
   回填成 `now()` 让「升级这一刻」成为它们的墓碑时刻，保留期从升级开始重新计。
3. `purged_before` 直接带 `NOT NULL DEFAULT 0`（存量行拿到 0 = 什么都没回收过）。
4. 部分索引只为回收查询服务：`WHERE deleted AND tombstoned_at < cutoff`。

每条语句单独 `execute`：asyncpg 走扩展查询协议时一个 statement 只允许一条命令，
两条 SQL 拼在一起在生产上是语法错，而在 psycopg2 驱动的本地环境照样跑通（见 0001 的同名注释）。
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0002_sync_tombstone_gc"
down_revision: str | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADD_TOMBSTONED_AT_SQL = "ALTER TABLE conversation ADD COLUMN IF NOT EXISTS tombstoned_at TIMESTAMPTZ"

#: 存量墓碑回填成服务端当前时刻：`deleted_at` 无从得知，而 NULL 会让它们永远不回收（见模块注释）。
BACKFILL_TOMBSTONED_AT_SQL = "UPDATE conversation SET tombstoned_at = now() WHERE deleted AND tombstoned_at IS NULL"

ADD_PURGED_BEFORE_SQL = "ALTER TABLE sync_counter ADD COLUMN IF NOT EXISTS purged_before BIGINT NOT NULL DEFAULT 0"

#: 谓词须与 `app/db/models/sync.py:Conversation.__table_args__` 逐字一致，否则启动守卫比对不上。
CREATE_TOMBSTONE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_conversation_tombstone ON conversation (tombstoned_at) WHERE deleted"
)

DROP_TOMBSTONE_INDEX_SQL = "DROP INDEX IF EXISTS ix_conversation_tombstone"
DROP_PURGED_BEFORE_SQL = "ALTER TABLE sync_counter DROP COLUMN IF EXISTS purged_before"
DROP_TOMBSTONED_AT_SQL = "ALTER TABLE conversation DROP COLUMN IF EXISTS tombstoned_at"


def upgrade() -> None:
    """补两列 + 回填存量墓碑 + 建回收用的部分索引。"""
    connection = op.get_bind()
    connection.execute(text(ADD_TOMBSTONED_AT_SQL))
    # 回填必须在 ADD COLUMN 之后、且只回填 deleted 的行：未删除会话的墓碑时刻没有意义。
    connection.execute(text(BACKFILL_TOMBSTONED_AT_SQL))
    connection.execute(text(ADD_PURGED_BEFORE_SQL))
    connection.execute(text(CREATE_TOMBSTONE_INDEX_SQL))


def downgrade() -> None:
    """只移除本次新增的表结构，不动任何业务行。

    代价要说清楚：`purged_before` 一旦被删，那些已经被回收的墓碑就再也无法解释给客户端
    （游标落后的设备会静默留下服务端已删的会话，直到它自己下次全量重拉）。反过来，
    `tombstoned_at` 被删则回收能力一起消失（回收函数退化成 no-op），但删除语义不变。
    因此降级只用于「这次改动本身有问题」的应急路径，不做任何数据补偿。
    """
    connection = op.get_bind()
    connection.execute(text(DROP_TOMBSTONE_INDEX_SQL))
    connection.execute(text(DROP_PURGED_BEFORE_SQL))
    connection.execute(text(DROP_TOMBSTONED_AT_SQL))
