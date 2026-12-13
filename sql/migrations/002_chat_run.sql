-- 002: 新增 chat_run 表（后台 run 状态面，设计 docs/design/background-runs.md §3）。
-- 目标形状与 sql/init.sql 中的同名建表逐字一致（新库不重放本文件，存量库靠它补齐）。
-- 全部语句幂等，已手工建过表/索引的库重复执行不报错。
-- 注意：不要改本文件已发布的形状了，日后修正结构靠再加一份新迁移。

CREATE TABLE IF NOT EXISTS chat_run (
    id                  VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id             UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    conversation_id     VARCHAR(64),
    state               VARCHAR(16) NOT NULL,
    segment_no          INTEGER     NOT NULL DEFAULT 1,
    last_seq            BIGINT      NOT NULL DEFAULT 0,
    model               VARCHAR(255),
    client_message_id   VARCHAR(64),
    deadline_at         TIMESTAMPTZ NOT NULL,
    cancel_requested_at TIMESTAMPTZ,
    worker_id           VARCHAR(64),
    error_code          VARCHAR(32),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    CONSTRAINT ck_chat_run_state CHECK (
        state IN ('queued', 'running', 'waiting_approval', 'paused', 'completed', 'failed', 'cancelled')
    )
);

-- 每用户至多一个在途 run，部分唯一索引谓词与模型 CHAT_RUN_ACTIVE_STATES 逐字一致。
CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_run_one_active_per_user
    ON chat_run (user_id)
    WHERE state IN ('queued', 'running', 'waiting_approval', 'paused');

CREATE INDEX IF NOT EXISTS ix_chat_run_user_created ON chat_run (user_id, created_at DESC);
