-- Bennett Agent schema，目标形状的唯一事实来源。整段幂等，在一个事务里执行。
-- 开发库改表：改这里后重建即可：docker compose down -v && docker compose up -d postgres
--
-- 枚举列一律带 CHECK：取值必须与 Python 常量逐字一致（state 见 services/sandbox/lease.py，
-- role 见 app/roles.py，auth_style 见 services/model_service/presets.py）。
-- 线上补加约束必须分两步：先 ADD CONSTRAINT ... NOT VALID（只拿短暂的锁，不扫表），
-- 再 VALIDATE CONSTRAINT（SHARE UPDATE EXCLUSIVE，不阻塞读写）；直接 ADD 会 ACCESS EXCLUSIVE 扫全表。
--
-- 结构版本与增量迁移（bump 流程，细节见 sql/migrations/README.md）：
--   * app_setting 里的 schema_version 记录当前结构版本。既有表的加列/改约束在
--     sql/migrations/ 里新增一份 NNN_<slug>.sql（一个文件一个变更、事务内幂等语句），
--     启动时由 app/db/schema.py 按版本自动应用到存量库。
--   * 改既有表结构时两处同步：存量库靠新迁移文件补，本脚本同步改到目标形状
--     （新库首建即是最终结构），并把文件末尾写入的 schema_version 改成迁移目录的最高序号
--     （不一致时启动直接报错点名，不留一行默默错版）。
--   * 新库：本脚本建表即是目标形状，末尾标记直接置为当前最高版，运行器跳过全部历史迁移、
--     不重放。存量库：末尾的 ON CONFLICT DO NOTHING 不回退已升到的更高版本，运行器再按
--     schema_version 只补执行更高序号的文件。
--   * 大表索引不要塞进迁移：需要 CONCURRENTLY 的索引不能进事务块，单独手工执行。

CREATE TABLE IF NOT EXISTS app_setting (
    key        VARCHAR(80) NOT NULL PRIMARY KEY,
    value      TEXT        NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS model_provider (
    id            UUID         NOT NULL PRIMARY KEY,
    name          VARCHAR(80)  NOT NULL,
    slug          VARCHAR(60)  NOT NULL,
    base_url      VARCHAR(500) NOT NULL,
    api_key       TEXT,
    auth_style    VARCHAR(16)  NOT NULL DEFAULT 'bearer',
    extra_headers JSONB        NOT NULL DEFAULT '{}'::jsonb,
    preset_key    VARCHAR(40),
    enabled       BOOLEAN      NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL,
    updated_at    TIMESTAMPTZ  NOT NULL,
    CONSTRAINT ck_model_provider_auth_style CHECK (auth_style IN ('bearer', 'none', 'x-api-key', 'x-goog-api-key', 'api-key'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_model_provider_slug ON model_provider (slug);

CREATE TABLE IF NOT EXISTS provider_model (
    id                         UUID         NOT NULL PRIMARY KEY,
    provider_id                UUID         NOT NULL REFERENCES model_provider (id) ON DELETE CASCADE,
    model_id                   VARCHAR(200) NOT NULL,
    display_name               VARCHAR(200) NOT NULL,
    description                TEXT,
    reasoning                  BOOLEAN,
    supported_reasoning_levels JSONB        NOT NULL,
    context_window             INTEGER,
    max_output_tokens          INTEGER,
    raw                        JSONB,
    enabled                    BOOLEAN      NOT NULL,
    is_default                 BOOLEAN      NOT NULL,
    -- 谁能用这个模型：角色等级下限（取值见 app/roles.py）。默认 'user' = 全员可用，存量行不改变现有行为。
    min_role                   VARCHAR(20)  NOT NULL DEFAULT 'user',
    -- 是否支持图片输入：NULL = 未知（不拦截带图请求）；FALSE = 明确不支持，对话预检直接拒绝。
    supports_vision            BOOLEAN,
    sort_order                 INTEGER      NOT NULL,
    created_at                 TIMESTAMPTZ  NOT NULL,
    updated_at                 TIMESTAMPTZ  NOT NULL,
    CONSTRAINT uq_provider_model UNIQUE (provider_id, model_id),
    CONSTRAINT ck_provider_model_min_role CHECK (min_role IN ('user', 'admin', 'superadmin'))
);
-- 不再单独建 ix_provider_model_provider_id：上面前导列已覆盖，同列索引是纯写放大。
-- （存量库可能还留着这条索引，DROP INDEX 随时可做，不影响正确性。）
-- min_role / supports_vision 是这次新增的两列：CREATE TABLE IF NOT EXISTS 对存量表是 no-op，不会补列，
-- 存量库需手工 ALTER 后再用新代码：
--   ALTER TABLE provider_model ADD COLUMN min_role VARCHAR(20) NOT NULL DEFAULT 'user';
--   ALTER TABLE provider_model ADD COLUMN supports_vision BOOLEAN;
--   ALTER TABLE provider_model ADD CONSTRAINT ck_provider_model_min_role
--       CHECK (min_role IN ('user', 'admin', 'superadmin'));

-- is_active = false 即封禁
CREATE TABLE IF NOT EXISTS "user" (
    role            VARCHAR(20)   NOT NULL DEFAULT 'user',
    id              UUID          NOT NULL PRIMARY KEY,
    email           VARCHAR(320)  NOT NULL,
    hashed_password VARCHAR(1024) NOT NULL,
    is_active       BOOLEAN       NOT NULL,
    is_superuser    BOOLEAN       NOT NULL,
    is_verified     BOOLEAN       NOT NULL,
    -- TOTP 两步验证（默认关）：totp_secret 存 EncryptedText 密文（enc:v2: 前缀），
    -- 与 totp_enabled 合起来表达三态：(NULL,false)=未启用，(secret,false)=待确认，(secret,true)=已启用。
    totp_secret     TEXT,
    totp_enabled    BOOLEAN       NOT NULL DEFAULT false,
    CONSTRAINT ck_user_role CHECK (role IN ('user', 'admin', 'superadmin'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_user_email ON "user" (email);

-- 服务端会话：一条记录 = 一个登录态，登出/踢人即删行
CREATE TABLE IF NOT EXISTS accesstoken (
    user_id    UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    token      VARCHAR(43) NOT NULL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_accesstoken_created_at ON accesstoken (created_at);

CREATE TABLE IF NOT EXISTS sync_counter (
    user_id       UUID   NOT NULL PRIMARY KEY REFERENCES "user" (id) ON DELETE CASCADE,
    version       BIGINT NOT NULL,
    -- 已被回收的墓碑里最大的 version。墓碑物理删除后删除信号就不再出现在 pull 里，
    -- 游标落后于此的客户端必须全量重拉（见 app/services/sync_service.py:pull），
    -- 否则它会永远留着一条服务端已经删掉的会话。
    purged_before BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversation (
    id               VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id          UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    title            TEXT        NOT NULL,
    model            VARCHAR(255),
    reasoning_effort VARCHAR(32),
    is_pinned        BOOLEAN     NOT NULL,
    deleted          BOOLEAN     NOT NULL,
    -- 墓碑的服务端时刻（now()），不是客户端的 created_at/updated_at：后者可被客户端填成 1970，
    -- 那样墓碑会立刻满足回收条件被清掉，删除信号对其它设备就永久丢了。
    tombstoned_at    TIMESTAMPTZ,
    client_rev       INTEGER     NOT NULL,
    seq_counter      INTEGER     NOT NULL,
    version          BIGINT      NOT NULL,
    created_at       BIGINT      NOT NULL,
    updated_at       BIGINT      NOT NULL,
    CONSTRAINT uq_conversation_id_user UNIQUE (id, user_id)
);
CREATE INDEX IF NOT EXISTS ix_conversation_pull ON conversation (user_id, version);
-- 墓碑回收的形状：WHERE deleted AND tombstoned_at < cutoff（见 db/maintenance.py）
CREATE INDEX IF NOT EXISTS ix_conversation_tombstone ON conversation (tombstoned_at) WHERE deleted;

CREATE TABLE IF NOT EXISTS message (
    id              VARCHAR(64) NOT NULL PRIMARY KEY,
    conversation_id VARCHAR(64) NOT NULL,
    user_id         UUID        NOT NULL,
    role            VARCHAR(16) NOT NULL,
    payload         JSONB       NOT NULL,
    client_rev      INTEGER     NOT NULL,
    seq             INTEGER     NOT NULL,
    version         BIGINT      NOT NULL,
    created_at      BIGINT      NOT NULL,
    CONSTRAINT uq_message_conversation_seq UNIQUE (conversation_id, seq),
    -- 冗余的 user_id 由复合外键绑死到会话归属（而不是两条互相独立的 FK）：
    -- 漏传一次 user_id，pull 就会把别人的消息投给错误用户。删 user → 删 conversation → 删 message。
    CONSTRAINT fk_message_conversation_user FOREIGN KEY (conversation_id, user_id)
        REFERENCES conversation (id, user_id) ON DELETE CASCADE,
    CONSTRAINT ck_message_role CHECK (role IN ('user', 'assistant'))
);
-- 不再建 ix_message_conversation：uq_message_conversation_seq 已给出同列的 btree。
CREATE INDEX IF NOT EXISTS ix_message_pull ON message (user_id, version);

CREATE TABLE IF NOT EXISTS attachment (
    id           UUID         NOT NULL PRIMARY KEY,
    user_id      UUID         NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    filename     VARCHAR(200) NOT NULL,
    content_type VARCHAR(100) NOT NULL,
    -- 取值见 app/db/models/attachment.py:ATTACHMENT_KINDS。拼错会让图片被当文本内联。
    kind         VARCHAR(16)  NOT NULL,
    size_bytes   BIGINT       NOT NULL,
    -- 上传时算好的上下文 token 估算：预检不能为了估 token 先把图片从对象存储拉下来。
    token_estimate INTEGER    NOT NULL,
    -- 对象键由服务端生成（attachments/<user_id>/<uuid>），文件名永远不进键。
    storage_key  VARCHAR(512) NOT NULL UNIQUE,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    -- 第一次被聊天请求引用时写入；NULL = 上传后从未发送的孤儿，由回收循环清理。
    used_at      TIMESTAMPTZ,
    CONSTRAINT ck_attachment_kind CHECK (kind IN ('image', 'text'))
);
CREATE INDEX IF NOT EXISTS ix_attachment_user_created ON attachment (user_id, created_at);
-- 回收形状：WHERE used_at IS NULL AND created_at < cutoff（见 db/maintenance.py）
CREATE INDEX IF NOT EXISTS ix_attachment_gc ON attachment (created_at) WHERE used_at IS NULL;

CREATE TABLE IF NOT EXISTS sandbox_lease (
    id               VARCHAR(64)  NOT NULL PRIMARY KEY,
    user_id          UUID         NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    session_id       VARCHAR(64)  NOT NULL,
    provider         VARCHAR(32)  NOT NULL,
    provider_ref     VARCHAR(255),
    template         VARCHAR(128) NOT NULL,
    template_version VARCHAR(64)  NOT NULL,
    state            VARCHAR(16)  NOT NULL,
    created_at       TIMESTAMPTZ  NOT NULL,
    last_activity    TIMESTAMPTZ,
    hard_expires_at  TIMESTAMPTZ  NOT NULL,
    destroyed_at     TIMESTAMPTZ,
    -- 进入 destroying 的时刻。没有它就无法判断「这次销毁是还在进行、还是被中断了」，
    -- 而这两者的正确处置完全相反（等 vs 立刻接手重试）。
    destroying_since TIMESTAMPTZ,
    destroy_reason   VARCHAR(32),
    artifact_uri     VARCHAR(512),
    error            TEXT,
    -- 取值见 services/sandbox/lease.py 的 STATE_*：拼错会让下面的部分唯一索引谓词不匹配。
    CONSTRAINT ck_sandbox_lease_state CHECK (
        state IN ('provisioning', 'ready', 'paused', 'destroying', 'destroyed', 'failed', 'destroy_failed')
    )
);
-- 每用户一台；谓词须与 app/db/models/sandbox.py:SandboxLease 一致
CREATE UNIQUE INDEX IF NOT EXISTS ux_sandbox_lease_one_per_user
    ON sandbox_lease (user_id)
    WHERE state IN ('provisioning', 'ready', 'paused');
CREATE INDEX IF NOT EXISTS ix_sandbox_lease_reap ON sandbox_lease (state, hard_expires_at);
-- 用户端点 get_latest_lease 的唯一形状：WHERE user_id=? ORDER BY created_at DESC LIMIT 1。
-- 它查全部状态（界面要说清「环境已回收」），只覆盖活动状态的部分唯一索引替代不了。
CREATE INDEX IF NOT EXISTS ix_sandbox_lease_user_recent ON sandbox_lease (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_command (
    id           BIGSERIAL   NOT NULL PRIMARY KEY,
    lease_id     VARCHAR(64) NOT NULL REFERENCES sandbox_lease (id) ON DELETE CASCADE,
    seq          INTEGER     NOT NULL,
    command      TEXT        NOT NULL,
    exit_code    INTEGER,
    duration_ms  INTEGER,
    output_bytes BIGINT,
    output_head  TEXT,
    truncated    BOOLEAN     NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sandbox_command_lease ON sandbox_command (lease_id, seq);

-- 工具执行审计：每次受管工具调用的执行与审批结局（全部工具共走 runtime 的执行包装点）。
-- 与 sandbox_command 分工：本表记「哪次调用、来源、结果」，不记命令正文；sandbox_command
-- 继续记沙箱命令明细（命令文本与截断输出），两者并存、互不替代。
-- 隐私契约（见 docs/design/security.md 日志脱敏一节）：绝不落 args 原文、命令正文或工具输出——
-- args_hash 是规范化入参的 sha256（JSON 键排序后紧凑编码；解析失败用原始文本），
-- arg_keys 只存顶层参数键名。哈希只防回放比对、不替代 approval_token 的 MAC 签名。
-- approval_source × result_status 的组合由 CHECK 绑死：执行过的调用（preauthorized/approved）
-- 只能记 success/error，denied/deferred 只与未执行对应且 duration_ms 为 NULL。
-- 列与约束与 app/db/models/tool_audit.py 逐字一致。
CREATE TABLE IF NOT EXISTS tool_audit (
    id              BIGSERIAL   NOT NULL PRIMARY KEY,
    user_id         UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    -- 会话标识（sess_<...>，与 conversation.id 同型）；客户端没带时为空，审计照样记。
    conversation_id VARCHAR(64),
    tool_name       VARCHAR(128) NOT NULL,
    risk_level      VARCHAR(32),
    approval_source VARCHAR(32)  NOT NULL,
    args_hash       VARCHAR(64)  NOT NULL,
    -- 只存参数键名（排序后的顶层键列表），绝不存值。
    arg_keys        JSONB        NOT NULL DEFAULT '[]'::jsonb,
    result_status   VARCHAR(16)  NOT NULL,
    -- 实际执行时的耗时；denied/deferred 未执行故为 NULL。
    duration_ms     INTEGER,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_tool_audit_source_result CHECK (
        (approval_source IN ('preauthorized', 'approved') AND result_status IN ('success', 'error'))
        OR (approval_source = 'denied' AND result_status = 'denied')
        OR (approval_source = 'deferred' AND result_status = 'deferred')
    )
);
-- 管理端按用户查的形状：WHERE user_id=? ORDER BY created_at DESC（见 app/api/tool_audit.py）
CREATE INDEX IF NOT EXISTS ix_tool_audit_user_created ON tool_audit (user_id, created_at);
-- 管理端按工具名查的形状：WHERE tool_name=? ORDER BY created_at DESC
CREATE INDEX IF NOT EXISTS ix_tool_audit_tool_created ON tool_audit (tool_name, created_at);

-- 每轮对话的 token 账本：持久化的权威用量记录（进程内计数器只作观测、重启归零）。
-- 只记 token，不参与任何金额计算——价格在提供商侧，账本存钱数只会让两边口径对不上。
-- prompt_tokens 是计费口径（本轮所有请求的 prompt 之和，每次请求完整计费）；
-- context_tokens 是最后一次请求的上下文长度，单轮快照、不可累加，只作留档。
-- cache_read_tokens 是 context_tokens 的子集。列与 app/db/models/usage.py 逐字一致。
CREATE TABLE IF NOT EXISTS usage_ledger (
    id                BIGSERIAL   NOT NULL PRIMARY KEY,
    user_id           UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    -- 会话标识（sess_<...>，与 conversation.id 同型）；客户端没带时为空，账照样记。
    conversation_id   VARCHAR(64),
    -- 真正回答本轮的模型路由键（answered_by）：备用模型接手时记它的名。
    model             VARCHAR(255) NOT NULL,
    prompt_tokens     BIGINT      NOT NULL,
    completion_tokens BIGINT      NOT NULL,
    cache_read_tokens BIGINT      NOT NULL,
    context_tokens    BIGINT      NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 用户端按月查的形状：WHERE user_id=? AND created_at 在窗口内（见 app/api/usage.py）
CREATE INDEX IF NOT EXISTS ix_usage_ledger_user_created ON usage_ledger (user_id, created_at);
-- 管理端按月汇总的形状：created_at 定窗口、model 做分组键（见 app/api/admin.py）
CREATE INDEX IF NOT EXISTS ix_usage_ledger_created_model ON usage_ledger (created_at, model);

-- 后台 run：一轮对话被解绑为可断开续看的后台任务后的一行服务端记录（设计
-- docs/design/background-runs.md §3）。事件正文住 Redis List（热存、按保留期自然过期），
-- 本表只存状态面：状态迁移走条件 UPDATE，last_seq 是事件日志的已落游标（seq 从 1 起等于
-- List 下标 +1）。请求原文刻意不进本表。列与约束与 app/db/models/chat_run.py 逐字一致。
-- state 取值见 CHAT_RUN_STATES（queued/running/waiting_approval/paused/completed/failed/
-- cancelled；cancelled 与 running→paused 一期不产生迁移，先把取值放进 CHECK，见设计 §3.2 注）。
CREATE TABLE IF NOT EXISTS chat_run (
    id                  VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id             UUID        NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
    -- 客户端会话标识 sess_<...>；不带会话的请求可空，run 照样跑（设计 §3.1）。
    conversation_id     VARCHAR(64),
    state               VARCHAR(16) NOT NULL,
    segment_no          INTEGER     NOT NULL DEFAULT 1,
    last_seq            BIGINT      NOT NULL DEFAULT 0,
    -- 启动时解析出的模型路由键快照（只存键名，不存目标/密钥）；解析残缺时可空。
    model               VARCHAR(255),
    client_message_id   VARCHAR(64),
    deadline_at         TIMESTAMPTZ NOT NULL,
    cancel_requested_at TIMESTAMPTZ,
    worker_id           VARCHAR(64),
    -- 终态失败类别短语，只存类别不存原文（与 StreamError.code 同纪律，设计 §3.1）。
    error_code          VARCHAR(32),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    CONSTRAINT ck_chat_run_state CHECK (
        state IN ('queued', 'running', 'waiting_approval', 'paused', 'completed', 'failed', 'cancelled')
    )
);
-- 每用户至多一个在途 run：一用户一台沙箱一个 workspace，并发上限靠库层谓词兜底（设计 §5.1），
-- 谓词须与 app/db/models/chat_run.py:CHAT_RUN_ACTIVE_STATES 一致。
CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_run_one_active_per_user
    ON chat_run (user_id)
    WHERE state IN ('queued', 'running', 'waiting_approval', 'paused');
-- 「我的在途 run」列表形状：WHERE user_id=? AND state 在在途集 ORDER BY created_at DESC。
CREATE INDEX IF NOT EXISTS ix_chat_run_user_created ON chat_run (user_id, created_at DESC);

-- 管理动作的结构化审计：只记 who/what/when 与字段名，绝不记值——延续 provider_write
-- 文本日志「值不进日志」的契约，否则密钥/配置原文会进这张可查询的表。
-- actor_user_id 可空（环境变量引导/脚本等无 actor 的写入也要留痕）；ON DELETE SET NULL
-- 让被删用户的历史管理动作不消失，actor_email 快照在 actor 被删后仍可读。
-- target_id 转字符串存：兼容 UUID（provider/model/user）与配置 key（system_config）。
-- changed_fields 只存字段名数组；ip 只存端点拿到的真实客户端地址，取不到为 NULL。
-- 列与 app/db/models/audit.py 逐字一致。
CREATE TABLE IF NOT EXISTS admin_audit (
    id             BIGSERIAL   NOT NULL PRIMARY KEY,
    actor_user_id  UUID        REFERENCES "user" (id) ON DELETE SET NULL,
    actor_email    VARCHAR(320),
    action         VARCHAR(64) NOT NULL,
    target_type    VARCHAR(64) NOT NULL,
    target_id      VARCHAR(128),
    changed_fields JSONB       NOT NULL DEFAULT '[]'::jsonb,
    ip             VARCHAR(64),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_admin_audit_created_at ON admin_audit (created_at);
CREATE INDEX IF NOT EXISTS ix_admin_audit_actor_created ON admin_audit (actor_user_id, created_at);

-- ---------------------------------------------------------------------------
-- 开发默认账号：建表即存在，不用再跑 scripts/seed_admin.py
-- ---------------------------------------------------------------------------
-- 两个账号覆盖两套前端：admin@example.com 是 superadmin（管理后台 5174 端口），
-- user@example.com 是普通用户（用户端 5173 端口）。开发口令：bennett-dev-2026
--
-- 哈希是 fastapi-users 的 PasswordHelper（argon2id, m=64M t=3 p=4）生成的，与登录校验
-- 同一套算法。别手改成 bcrypt 或自己拼一个——校验会直接失败，而症状只是「密码错误」。
--
-- 幂等：ON CONFLICT (email) DO NOTHING。重复启动不会重置已经改过的密码。
--
-- 生产闸门：schema.py 执行本脚本前会 set_config('bennett.app_env', ...)，production /
-- staging 下这条 INSERT 命中不了 WHERE，一行都不会插——默认口令不会随 SQL 一起上线。
-- 生产要管理员仍然走 scripts/seed_admin.py（交互输入密码）。
INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified, role)
SELECT gen_random_uuid(), v.email, v.hashed_password, true, v.is_superuser, true, v.role
FROM (VALUES
        ('admin@example.com', '$argon2id$v=19$m=65536,t=3,p=4$0/i5KFMmfNyVfOPHGYf9bg$7k/g6BRj9uTRfeNB1O76Re9ot9TigjJEENIz2tK3Ag4', true,  'superadmin'),
        ('user@example.com',  '$argon2id$v=19$m=65536,t=3,p=4$0/i5KFMmfNyVfOPHGYf9bg$7k/g6BRj9uTRfeNB1O76Re9ot9TigjJEENIz2tK3Ag4', false, 'user')
     ) AS v (email, hashed_password, is_superuser, role)
WHERE coalesce(current_setting('bennett.app_env', true), 'development') NOT IN ('production', 'staging')
ON CONFLICT (email) DO NOTHING;

-- 结构版本标记：当前最高序号必须与 sql/migrations/ 目录的最高序号一致（启动时校验对齐）。
-- ON CONFLICT DO NOTHING 是刻意的：本脚本每次启动都跑，存量生产库可能已被运行器升到更高
-- 版本，直接覆盖会把版本写回、让已应用的迁移在下次启动被重放。新库靠这一行拿到基线版本，
-- 运行器据此跳过历史迁移（目标形状本脚本已建完）。例外：表已存在却从未有过标记行的老库，
-- 应用启动时会跳过这一行（留作缺失），让运行器按版本 0 起补齐全部迁移后自行置位。
-- bump 流程见文件头注释。
INSERT INTO app_setting (key, value, updated_at)
VALUES ('schema_version', '3', now())
ON CONFLICT (key) DO NOTHING;
