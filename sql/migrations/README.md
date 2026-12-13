# 增量迁移（sql/migrations/）

`sql/init.sql` 定义数据库的**目标形状**（新库首建靠它就够），本目录的迁移负责把
**既有库**从旧形状补到目标形状：应用启动时（`app/db/schema.py:verify_schema_at_head`，
且 `DATABASE_APPLY_SCHEMA=true`）按 `app_setting.schema_version` 版本号，逐份执行
序号更高的文件，每份一个事务，执行完在同事务把版本号推到该文件序号。

新库不重放历史：init.sql 建完目标形状后，末尾的版本标记行（`ON CONFLICT DO NOTHING`）
直接把版本置为目录最高序号，运行器看到没有更高序号就全跳过。存量库已升到的更高
版本也不会被 init.sql 写回——那行只补缺失的标记。例外是机制上线前建的无标记老库：
应用启动时探明标记缺失会跳过那一行，让运行器按版本 `0` 从基线起把迁移补齐并自行置位。

## 加一份迁移的步骤

1. **编号**：取目录里现有最大序号 +1，文件命名 `NNN_<slug>.sql`——三位递增整数、
   小写 snake slug，例如 `002_add_user_role.sql`。非 `.sql` 文件（如本 README）会被
   跳过；以 `.sql` 结尾却不合此命名、或序号重复，启动时报错并点名文件，不静默跳过。
2. **写语句**：一个文件只做一个变更。整份文件在单个事务里逐句执行，语句用 `;` 分隔。
   **必须幂等**：重复执行（紧急手工补过列的库再启动、并发实例先后应用）都不报错、不改坏数据。
   常用幂等写法：
   - 加列：`ALTER TABLE t ADD COLUMN IF NOT EXISTS c TYPE ...;`
   - 建表/建索引：`CREATE TABLE IF NOT EXISTS ...` / `CREATE INDEX IF NOT EXISTS ...`
   - 加约束：`ADD CONSTRAINT` 没有 `IF NOT EXISTS`，用 `DO $$ BEGIN ... EXCEPTION WHEN duplicate_object THEN NULL; END $$;` 包裹；
   - 数据回填：用 `INSERT ... ON CONFLICT DO NOTHING` 之类可重入语句，并限定范围。
3. **同步 init.sql**：把目标形状改进 `sql/init.sql`（新列写进 `CREATE TABLE`、新索引加一行），
   并把末尾版本标记行的值改成新文件的序号。两处对不齐时启动直接报错——这是刻意的，
   错版默默跑下去比起不来难查得多。
4. **不要改已发布的文件**：改名或改内容都不会重放（版本号已经越过它），只会让新库与
   存量库的结构分叉。写错了的已发布迁移，靠再加一份新迁移修正。
5. **本地验证**：
   - 零基础设施校验：`uv run pytest tests/test_schema_guard.py tests/test_schema_migrations.py -q -o addopts=''`
     （模型与 init.sql 一致性、清单解析、应用逻辑都在这里，不连库）；
   - 真库路径（人工验证）：在开发库上先确认 `SELECT value FROM app_setting WHERE key='schema_version'`
     是旧版本号，再启动应用看日志出现「已应用迁移 <文件名>」且版本标记递增；
     全新库则 `docker compose down -v && docker compose up -d postgres` 后启动应用，
     确认版本标记一步到位为最高版、历史迁移未重放。
6. **大表索引单独跑**：`CREATE INDEX CONCURRENTLY` 不能在事务块里执行，本目录的迁移
   是事务执行的，不要把这类语句写进来误导自己。大表索引在部署时手工单独执行
   （可先在迁移文件里留注释说明），不要让它卡住整个启动事务。

## 紧急手工 ALTER 的兜底关系

生产故障时仍可手工执行 `ALTER TABLE` 应急。手工补过的列与日后发布的迁移要兼容：
迁移语句保持幂等写法（第 2 步），手工补过的库再启动时会把对应迁移跑成 no-op，
版本标记随之正常推进。反过来，手工 ALTER 后不要改动 init.sql 的目标形状以外的内容，
下次 bump 时按上面第 3 步把形状同步回去。
