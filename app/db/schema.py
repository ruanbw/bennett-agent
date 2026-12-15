"""运行时 schema 守卫：执行 sql/init.sql、应用 sql/migrations/ 增量迁移，
并逐列/逐索引/逐主键外键比对模型与库，漂移即拒绝启动。"""

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint, inspect, text
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.db.base import PROJECT_ROOT, Base, engine

logger = logging.getLogger(__name__)

#: schema 目标形状的唯一事实来源：整段幂等，可直接重复执行。新库首建靠它；
#: 既有表的新增列/约束靠 sql/migrations/ 的版本化增量补（CREATE TABLE IF NOT EXISTS
#: 对既有表是 no-op，不会补列）。
INIT_SQL_PATH = PROJECT_ROOT / "sql" / "init.sql"

#: 增量迁移目录。一个文件一个变更，命名见 `_MIGRATION_NAME_RE`；约定见目录内 README.md。
MIGRATIONS_DIR_PATH = PROJECT_ROOT / "sql" / "migrations"

#: 当前结构版本在 app_setting 里的键。与 model_registry_initialized 同一张表、同一套
#: 「标记存在即权威」先例（见 services/model_service/provider_repo.py）。
SCHEMA_VERSION_KEY = "schema_version"

#: init.sql 末尾写入的基线版本，须与迁移目录的最高序号一致（启动时校验，见
#: `_ensure_init_version_matches_manifest`）。当前只有基线版 1：001_baseline.sql 无语句，
#: 存量库在 init.sql 目标形状下已是该形状，001 只为给版本序列定起点。
BASELINE_SCHEMA_VERSION = 1

#: 建库（init.sql）与每份迁移共用的启动锁钥匙。仓库既有的跨进程串行化模式是
#: `pg_advisory_xact_lock(hashtext(...))`（admin 降级超管、sync 按用户发号同款），
#: 事务结束（含回滚）自动释放；init 与迁移必须用同一把，否则两个并发启动的实例
#: 可能一个在跑 init.sql 的版本标记、另一个在按旧版本补迁移。注意连接层统一带
#: lock_timeout（见 db/base.py），等锁超时即启动失败——重启即可，胜过无限等待。
_SCHEMA_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('bennett:schema-migrations'))"

#: 迁移文件名：三位递增序号 + 小写 snake slug，如 `002_add_user_role.sql`。
_MIGRATION_NAME_RE = re.compile(r"^(\d{3})_([a-z0-9][a-z0-9_]*)\.sql$")

#: version 标记的写入：一行 upsert，与迁移语句同事务——语句回滚时版本也回滚，
#: 下次启动重试同一文件，不会出现「结构没补、版本已升」的中间态。
_SET_SCHEMA_VERSION_SQL = (
    "INSERT INTO app_setting (key, value, updated_at) VALUES (:key, :value, now()) "
    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"
)
_READ_SCHEMA_VERSION_SQL = "SELECT value FROM app_setting WHERE key = :key"


@dataclass(frozen=True)
class MigrationFile:
    """一份迁移文件：序号、文件名与路径。文件正文到应用时才读（失败点名靠 name）。"""

    version: int
    name: str
    path: Path


def init_sql_text() -> str:
    return INIT_SQL_PATH.read_text(encoding="utf-8")


_DOLLAR_QUOTE_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def _skip_sql_quoted(sql_text: str, start: int) -> int:
    """从 `start` 的开引号扫到闭合引号之后；`''` / `""` 连写是 SQL 的引号转义。"""
    quote = sql_text[start]
    i = start + 1
    while i < len(sql_text):
        if sql_text[i] == quote:
            if i + 1 < len(sql_text) and sql_text[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    return i


def _skip_sql_block_comment(sql_text: str, start: int) -> int:
    """从 `start` 的 `/*` 扫到配对的 `*/` 之后（PostgreSQL 块注释可嵌套）。"""
    depth = 0
    i = start
    while i < len(sql_text):
        if sql_text.startswith("/*", i):
            depth += 1
            i += 2
        elif sql_text.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return i


def _sql_chunk_has_code(chunk: str) -> bool:
    """片段里有没有注释以外的代码：整片只有注释时没有可执行语句，不能发给 PG。"""
    i = 0
    while i < len(chunk):
        if chunk[i].isspace():
            i += 1
        elif chunk.startswith("--", i):
            newline = chunk.find("\n", i)
            i = len(chunk) if newline == -1 else newline + 1
        elif chunk.startswith("/*", i):
            i = _skip_sql_block_comment(chunk, i)
        else:
            return True
    return False


def _sql_statements(sql_text: str) -> list[str]:
    """把整段 SQL 按顶层 `;` 切成逐句执行的语句，并丢掉纯注释的片段。

    不能直接 `split(";")`：sql/migrations/README.md 规定的幂等加约束写法是
    `DO $$ BEGIN ... EXCEPTION WHEN duplicate_object THEN NULL; END $$;`——美元引号块里的
    `;` 属于同一条语句，切碎后每一段都不是合法 SQL，`_run_migrations` 会抛 RuntimeError
    拒绝启动。这里逐字符扫描，跳过单引号字符串（`''` 转义）、双引号标识符（`""` 转义）、
    `--` 行注释、`/* */` 块注释与 `$tag$...$tag$` 美元引号块，只在顶层 `;` 处切断。

    含代码的片段保留原文（行首注释随语句一起发，PG 侧合法，与既有 init.sql 执行方式一致）。
    整片只有注释时没有可执行代码：基线迁移文件（001_baseline.sql）整份只有注释，若当成
    一条语句发给 Postgres，等于发一条无语句的查询——不同驱动对此的处理不一致，故丢掉。
    """
    statements: list[str] = []
    start = 0
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch in ("'", '"'):
            i = _skip_sql_quoted(sql_text, i)
            continue
        if sql_text.startswith("--", i):
            newline = sql_text.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if sql_text.startswith("/*", i):
            i = _skip_sql_block_comment(sql_text, i)
            continue
        if ch == "$":
            match = _DOLLAR_QUOTE_TAG_RE.match(sql_text, i)
            previous = sql_text[i - 1] if i else ""
            if match is not None and not (previous.isalnum() or previous == "_"):
                closing = sql_text.find(match.group(0), match.end())
                i = n if closing == -1 else closing + len(match.group(0))
                continue
        if ch == ";":
            chunk = sql_text[start:i].strip()
            if chunk and _sql_chunk_has_code(chunk):
                statements.append(chunk)
            start = i + 1
        i += 1
    tail = sql_text[start:].strip()
    if tail and _sql_chunk_has_code(tail):
        statements.append(tail)
    return statements


def _parse_migration_names(names: Iterable[str]) -> list[tuple[int, str]]:
    """迁移文件名清单 → 按序号排序的 `(版本, 文件名)`。纯函数，不碰文件系统。

    取舍定在两处：
    - 非 `.sql` 文件（README.md 等说明文件）直接跳过——迁移目录里合法地放着给人看的文档，
      不该因为一份 README 起不来。
    - 名字以 `.sql` 结尾却不合 `NNN_<slug>.sql` 的，一律报错并点名文件：这类文件几乎必然是
      手滑写错（漏下划线、序号位数不对、slug 带大写），静默跳过等于这份变更永远不执行，
      而症状要等缺列守卫才现形。序号重复同理报错并点名两个文件。
    """
    by_version: dict[int, str] = {}
    parsed: list[tuple[int, str]] = []
    for name in names:
        if not name.lower().endswith(".sql"):
            continue
        match = _MIGRATION_NAME_RE.match(name)
        if match is None:
            raise RuntimeError(
                f"迁移文件名不合规：{name}，应为 `NNN_<slug>.sql`"
                "（NNN 三位递增整数，slug 小写字母/数字/下划线，如 `002_add_user_role.sql`）"
            )
        version = int(match.group(1))
        if version in by_version:
            raise RuntimeError(
                f"迁移文件序号重复：{version:03d} 同时对应 {by_version[version]} 与 {name}，"
                "请把后加入的改为下一个未用序号（已发布的迁移文件禁止改名，见 sql/migrations/README.md）"
            )
        by_version[version] = name
        parsed.append((version, name))
    return sorted(parsed)


def _migration_manifest(migrations_dir: Path = MIGRATIONS_DIR_PATH) -> list[MigrationFile]:
    """读迁移目录清单（按序号排序）。目录不存在按空清单——行为与没有迁移机制时一致，
    只靠 init.sql 末尾的基线版本标记（`ON CONFLICT DO NOTHING`）工作。"""
    if not migrations_dir.is_dir():
        return []
    names = [entry.name for entry in sorted(migrations_dir.iterdir()) if entry.is_file()]
    return [
        MigrationFile(version=version, name=name, path=migrations_dir / name)
        for version, name in _parse_migration_names(names)
    ]


def _declared_init_schema_version(sql_text: str) -> int | None:
    """init.sql 末尾写入的 schema_version 值（取 `('schema_version', '<n>'` 的字面量）。

    init.sql 尾部的标记行是「新库拿到哪个版本」的唯一来源，它必须等于迁移目录最高序号：
    写小了，新库建完目标形状后运行器还会把缺口的迁移重放一遍（幂等写法下是多余执行，
    非幂等一点就炸）；写大了，新库会被标到一个文件里不存在的版本、增量永远跳过。
    正文里出现的任何注释都按同一字面格式回避，以免被这里误读成标记行。
    """
    match = re.search(r"'schema_version'\s*,\s*'(\d+)'", sql_text)
    return int(match.group(1)) if match else None


def _ensure_init_version_matches_manifest(migrations: Sequence[MigrationFile], sql_text: str) -> None:
    """迁移目录非空时，init.sql 写入的版本必须等于目录最高序号，否则启动报错点名。

    目录为空（基线情形刚落地时也可能被整体删掉）不校验——那种库靠 init.sql 的基线标记
    工作，与现状一致（见 `_migration_manifest`）。
    """
    if not migrations:
        return
    declared = _declared_init_schema_version(sql_text)
    highest = migrations[-1].version
    if declared != highest:
        raise RuntimeError(
            f"结构版本不一致：sql/init.sql 末尾写入的 schema_version 是 {declared!r}，"
            f"sql/migrations/ 的最高序号是 {highest:03d}。请同步 bump："
            "改既有表在 sql/migrations/ 新增文件给存量库补，sql/init.sql 同步改到目标形状，"
            "并把标记行改成目录最高序号（流程见 sql/migrations/README.md）"
        )


def _parse_schema_version(value: str | None) -> int:
    """app_setting 里 `schema_version` 的文本值 → 整数版本。

    缺失（None）视为 0：基线还未写入的历史库、或标记行被手工删掉的库，都当作
    「还没应用过任何一份迁移」，运行器从 001 起依次补。正常启动路径有两种读数：
    新库与已有标记的存量库在 init.sql 段已把标记置位（`ON CONFLICT DO NOTHING`
    不回退更高版本），读到的不会是缺失；机制上线前的无标记老库则由启动路径刻意
    留下缺失（见 `_should_write_init_version`），正按此语义从 0 补齐。
    非整数/负数是标记损坏，拒绝启动，不猜。
    """
    if value is None:
        return 0
    try:
        version = int(value)
    except ValueError as exc:
        raise RuntimeError(f"app_setting.schema_version 不是整数：{value!r}，请手工修复该标记行后重启") from exc
    if version < 0:
        raise RuntimeError(f"app_setting.schema_version 是负数：{value!r}，请手工修复该标记行后重启")
    return version


async def _read_schema_version(connection: Any) -> int:  # noqa: ANN001
    """在调用方的连接/事务里读当前版本。调用方决定是否已持启动锁（见 `_run_migrations`）。"""
    result = await connection.execute(text(_READ_SCHEMA_VERSION_SQL), {"key": SCHEMA_VERSION_KEY})
    return _parse_schema_version(result.scalar_one_or_none())


def _partition_schema_version_insert(statements: Sequence[str]) -> tuple[list[str], list[str]]:
    """把 init.sql 的语句分成普通语句与末尾版本标记 INSERT，后者由调用方决定是否执行。

    为什么要单独分出来：init.sql 的标记行是 `ON CONFLICT DO NOTHING`——对新库它置基线版本，
    对已有更高版本的存量库它不回退。但对「表已存在却从未有过版本标记」的老库（本机制上线前
    建的库），无条件执行会直接把版本标到当前最高位，运行器于是把全部增量当作已应用跳过，
    而既有表的形状并没有因此被补齐。所以启动时先在同一事务里探明标记行是否存在（见
    `_should_write_init_version`），老库场景下跳过这条 INSERT，让运行器按缺失=0 从基线起补。
    """
    regular: list[str] = []
    deferred: list[str] = []
    for statement in statements:
        if "INSERT INTO app_setting" in statement and "'schema_version'" in statement:
            deferred.append(statement)
        else:
            regular.append(statement)
    return regular, deferred


def _should_write_init_version(table_existed_before_init: bool, existing_value: str | None) -> bool:
    """init.sql 事务内探明基线标记行后，是否执行末尾那条版本标记 INSERT。

    - 表不存在（新库）：执行——建完目标形状后一步置为最高版，运行器不重放历史迁移。
    - 表存在且标记行在：执行（`DO NOTHING` 使其不回退已有更高版本）。
    - 表存在但标记行缺失（机制上线前的老库）：不执行——留缺失给运行器按 0 补齐全部迁移。
    """
    return not (table_existed_before_init and existing_value is None)


async def _run_migrations(
    migrations: Sequence[MigrationFile],
    current_version: int,
    *,
    begin_transaction: Callable[[], AbstractAsyncContextManager[Any]],
) -> int:
    """对序号大于 `current_version` 的迁移逐个执行（每个文件一个事务），返回最终版本。

    每个文件的事务形状固定：先取与 init.sql 相同的 advisory lock，再在锁内重读版本——
    另一个并发实例可能已把这份应用完，重读到 `>= 本文件序号` 就跳过实语句，避免同一份
    迁移被两个实例各执行一遍。语句执行完同事务 upsert 版本号，任一步失败整份回滚、
    报错点名文件并上抛，不再继续后面的文件（后面的文件可能依赖这份的结构）。

    `begin_transaction` 是唯一与真库的接缝：生产传 `engine.begin`，测试传捕获执行
    序列的假事务。假事务必须实现「异常时恢复到进入前状态」才测得出回滚语义。
    序号 `<= current_version` 的文件连事务都不开——那是 init.sql 目标形状已经覆盖、
    或前几次启动已应用完的历史。
    """
    version = current_version
    for migration in migrations:
        if migration.version <= version:
            continue
        try:
            sql_text = migration.path.read_text(encoding="utf-8")
            async with begin_transaction() as connection:
                await connection.execute(text(_SCHEMA_LOCK_SQL))
                latest = await _read_schema_version(connection)
                if latest >= migration.version:
                    version = latest
                    continue
                for statement in _sql_statements(sql_text):
                    await connection.execute(text(statement))
                await connection.execute(
                    text(_SET_SCHEMA_VERSION_SQL),
                    {"key": SCHEMA_VERSION_KEY, "value": str(migration.version)},
                )
                version = migration.version
        except Exception as exc:
            raise RuntimeError(
                f"迁移文件 {migration.name}（schema_version {migration.version}）执行失败，"
                f"该文件已回滚（此前已应用的文件不受影响），启动中止：{exc}"
            ) from exc
        logger.info("已应用迁移 %s（schema_version -> %d）", migration.name, version)
    return version


async def _apply_pending_migrations(migrations: Sequence[MigrationFile]) -> None:
    """生产入口：先读一次当前版本做跳过过滤（最终裁决在每份文件的锁内重读），再逐份应用。"""
    if not migrations:
        return
    async with engine.begin() as connection:
        current_version = await _read_schema_version(connection)
    version = await _run_migrations(migrations, current_version, begin_transaction=engine.begin)
    logger.info("结构版本：%d（迁移目录最高 %d）", version, migrations[-1].version)


async def verify_schema_at_head() -> None:
    """执行 sql/init.sql 建表、应用 sql/migrations/ 里大于当前版本的增量迁移，
    然后逐列 / 逐主键外键 / 逐索引比对模型与库，漂移就拒绝启动。

    `CREATE TABLE IF NOT EXISTS` 对既有表是 no-op，新列永远建不出来，而启动照样成功，直到某条
    冷门路径 SELECT 才 500（CI 是空库，测试抓不到）；增量迁移在启动时按 schema_version
    逐份补齐既有表的变更，补齐后仍走同一套三类比对兜底——迁移漏写或写错时比对给出可复制的
    ALTER TABLE，宁可起不来。三类比对的顺序是「缺列 → 缺主键/外键 → 缺索引」：越靠前越可能
    是根因（整张表缺失时，后两类只会补出一屏噪音）。

    开关口径与此前一致：`DATABASE_APPLY_SCHEMA=false` 时整段跳过——不跑 init.sql、
    不跑迁移、不写版本标记，也不做漂移比对（见 docs/reference/config.md 对该设置的说明）。
    """
    if not settings.database_apply_schema:
        logger.warning("已跳过建库脚本（DATABASE_APPLY_SCHEMA=false）")
        return
    # 先解析迁移清单并校验它与 init.sql 写入的版本对齐：文件名手滑/序号重复这类错误
    # 在碰库之前就点名失败，不进到「跑了一半 init.sql」的中间态。
    migrations = _migration_manifest()
    _ensure_init_version_matches_manifest(migrations, init_sql_text())
    # SQLAlchemy 的 text() 走预处理语句，一次只能一条命令；这里逐句执行。
    # 末尾的版本标记 INSERT 单独分出：是否执行要先探明标记行现状（见下方事务内探查）。
    regular_statements, version_insert_statements = _partition_schema_version_insert(_sql_statements(init_sql_text()))
    async with engine.begin() as connection:
        # 与迁移共用同一把启动锁：两个实例并发启动时，后启动者等先启动者的 init.sql
        # 整段跑完（含基线版本标记写入）才继续，不与对方的迁移交错执行。
        await connection.execute(text(_SCHEMA_LOCK_SQL))
        # 把当前环境名交给 SQL（`current_setting('bennett.app_env')`）。init.sql 末尾的开发
        # 默认账号靠它判断要不要播种：生产级环境下那条 INSERT 命中不了 WHERE。
        # `set_config(..., true)` 的第三个参数是 is_local——随事务结束自动失效，不会顺着
        # 连接池把「development」带到下一个拿这条连接的请求里。
        await connection.execute(
            text("SELECT set_config('bennett.app_env', :app_env, true)"),
            {"app_env": settings.app_env},
        )
        # 在执行任何建表语句之前探明 app_setting 与版本标记行是否已存在（to_regclass 对
        # 不存在的表返回 NULL 而不报错，故新库也不会在这里炸）。探查与建表同事务、同锁域：
        # 并发实例被锁串行化，探查结果不会被另一个实例的写入中途改变。
        regclass_result = await connection.execute(text("SELECT to_regclass('app_setting')"))
        table_existed_before_init = regclass_result.scalar_one_or_none() is not None
        existing_version_value: str | None = None
        if table_existed_before_init:
            existing_result = await connection.execute(text(_READ_SCHEMA_VERSION_SQL), {"key": SCHEMA_VERSION_KEY})
            existing_version_value = existing_result.scalar_one_or_none()
        for statement in regular_statements:
            await connection.execute(text(statement))
        if _should_write_init_version(table_existed_before_init, existing_version_value):
            for statement in version_insert_statements:
                await connection.execute(text(statement))
        else:
            logger.info("存量库尚无 schema_version 标记：跳过基线标记写入，运行器将按版本 0 补齐迁移")

    # 新库与已有标记的存量库已在 init.sql 尾部把版本置于应有位置（ON CONFLICT DO NOTHING
    # 不回退更高版本）；机制上线前的无标记老库保持缺失。再按版本把更高序号的迁移逐份补到
    # 既有表上，迁移跑完才比对——比对是最后的守卫，迁移漏写时它仍然拒绝启动。
    await _apply_pending_migrations(migrations)

    missing = await _missing_columns()
    if missing:
        detail = "\n".join(f"  ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column};" for table, column in missing)
        raise RuntimeError(
            "数据库结构已漂移：模型里有这些列，库里没有——`sql/init.sql` 的 "
            "CREATE TABLE IF NOT EXISTS 对既有表不会加列。请重建开发库"
            "（docker compose down -v && docker compose up -d postgres），"
            "或给存量库补一份 `sql/migrations/NNN_<slug>.sql` 增量迁移后重启，"
            "或在生产上手工执行：\n" + detail
        )

    missing_keys = await _missing_keys()
    if missing_keys:
        detail = "\n".join(f"  {fix_sql}" for _, fix_sql in missing_keys)
        raise RuntimeError(
            "数据库结构已漂移：模型里声明的主键 / 外键，库里没有，或语义不一致（本地列、目标表、目标列、"
            "ON DELETE）。这两类约束丢了都不会有「表不存在」那种响亮症状：缺 "
            "`fk_message_conversation_user` 时 `message.user_id` 就退化成一条普通 UUID，而同步 pull "
            "正是按它过滤用户——一条写错归属的消息会被投给另一个用户；缺主键则 `ON CONFLICT (id)` "
            "在运行期直接 500。请重建开发库（docker compose down -v && docker compose up -d postgres），"
            "或在生产上手工执行（约束已存在但语义不同——多半是 ON DELETE 被改过——先 "
            "DROP CONSTRAINT 再执行对应语句）：\n" + detail
        )

    missing_indexes = await _missing_indexes()
    if missing_indexes:
        detail = "\n".join(f"  {create_sql}" for _, create_sql in missing_indexes)
        raise RuntimeError(
            "数据库结构已漂移：模型里有这些索引/唯一约束/CHECK 约束，库里没有。索引与唯一约束在"
            "`sql/init.sql` 里带 IF NOT EXISTS，会真的补建，走到这里通常意味着脚本漏写了对应的 CREATE；"
            "CHECK 约束只随 `CREATE TABLE IF NOT EXISTS` 首次建表生效，既有表不会被补上——枚举列的库层"
            "兜底等于不存在（拼错的 role / state 静默通过）。请重建开发库"
            "（docker compose down -v && docker compose up -d postgres），"
            "或在生产上手工执行（存量表上建索引建议改成 CREATE INDEX CONCURRENTLY，"
            "它不能进事务块；加 CHECK 约束要先 ADD CONSTRAINT ... NOT VALID 再 VALIDATE）：\n" + detail
        )
    logger.info("数据库结构已就绪")


async def _missing_columns() -> list[tuple[str, str]]:
    """模型有、库里没有的列，返回 `[(表名, 列名)]`。

    只查缺列不查多列：历史遗留的多列不影响正确性，而拒绝启动的代价远高于一次运行期 500。
    也不比**列类型**：类型要能比就必须把反射回来的类型对象（`UUID` / `TIMESTAMPTZ` /
    `BIGSERIAL` 的序列语义、`GUID` 这类自定义 TypeDecorator）编译成字符串再和 metadata 对字面，
    本仓库里两边写法不同但语义相同的组合（`String(64)` vs `VARCHAR(64)`、`DateTime(timezone=True)`
    vs `TIMESTAMP WITH TIME ZONE`）一旦被判断成漂移，正确无误的库就起不来了。类型改窄/改宽的
    后果是写入期报错（响亮），不像缺外键那样静默放行错误用户，所以这里刻意不查。
    """
    from sqlalchemy import inspect as _inspect

    missing: list[tuple[str, str]] = []

    def compare(sync_connection):  # noqa: ANN001, ANN202
        inspector = _inspect(sync_connection)
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                missing.append((table.name, "<整张表缺失>"))
                continue
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    missing.append((table.name, column.name))

    async with engine.connect() as connection:
        await connection.run_sync(compare)
    return missing


async def _missing_keys() -> list[tuple[str, str]]:
    """模型声明的主键 / 外键、库里没有或语义不一致的，返回 `[(语义签名, 补建用的 SQL)]`。

    为什么单独比：`_missing_columns` 只看列名，`_missing_indexes` 只看具名对象，两类主键级约束都
    落在它们的盲区里。后果比缺列更隐蔽——缺外键不报错，只是「用户绑定」这条不变量从库里消失，
    任何一条漏传 `user_id` 的写入路径都会静默把消息挂到别人名下（pull 按 `Message.user_id` 过滤）。
    """
    expected = _expected_key_constraints()

    async with engine.connect() as connection:
        existing = await connection.run_sync(_existing_key_constraints)
    return _missing_key_constraints(expected, existing)


def _missing_key_constraints(expected: dict[str, str], existing: set[str]) -> list[tuple[str, str]]:
    """`expected`（语义签名 → 补建 SQL）里未出现在 `existing` 的项，按签名排序。

    纯函数：没有数据库也能测（单测直接喂一个字典和一个集合），与 `_missing_named_objects` 同理——
    比对逻辑留在 `run_sync` 的闭包外面，才可能给「缺主键 / 缺外键 / ondelete 不一致 / 全齐」都写用例。
    签名里不含约束名：外键大多是 `ForeignKey(...)` 内联声明的，PG 侧名字由 SQLAlchemy 自动生成，
    按名字比在正常库上也会误报；而**误报的代价是「起不来」**，比漏报更难被容忍。
    """
    return [(signature, fix_sql) for signature, fix_sql in sorted(expected.items()) if signature not in existing]


def _expected_key_constraints() -> dict[str, str]:
    """模型声明的主键与外键 → 语义签名 → 补建它用的 SQL（只用于报错文案，不执行）。"""
    preparer = postgresql.dialect().identifier_preparer
    expected: dict[str, str] = {}
    for table in Base.metadata.sorted_tables:
        quoted_table = preparer.format_table(table)
        primary_key = [column.name for column in table.primary_key.columns]
        if primary_key:
            quoted_columns = ", ".join(preparer.quote(name) for name in primary_key)
            expected[_primary_key_signature(table.name, primary_key)] = (
                f"ALTER TABLE {quoted_table} ADD PRIMARY KEY ({quoted_columns});"
            )
        for constraint in table.constraints:
            if not isinstance(constraint, ForeignKeyConstraint):
                continue
            local: list[str] = []
            targets: list[str] = []
            target_table = ""
            for element in constraint.elements:
                # 逐 element 取目标：复合外键的 (本地列 → 目标列) 配对只在 element 级别是确定的，
                # 分别拼两侧列名会把配对搞错（`(a, b) → (x, y)` 与 `(a, b) → (y, x)` 语义完全不同）。
                target_table, _, target_column = element.target_fullname.rpartition(".")
                # `element.parent` 的类型是 Column 的超集，`name` 在类型上是 str | _NoneName；
                # 签名与 SQL 都只把它们当标识符用，统一 str() 收窄（运行期本来就是字符串）。
                local.append(str(element.parent.name))
                targets.append(target_column)
            ondelete = _normalize_ondelete(constraint.ondelete)
            # `constraint.name` 的类型是 str | _NoneName，`or` 不会把联合类型收窄；显式 str()
            # 只影响类型检查，运行期仍是同一个标识符。
            name = str(constraint.name) if constraint.name else f"fk_{table.name}_{'_'.join(local)}"
            expected[_foreign_key_signature(table.name, local, target_table, targets, ondelete)] = (
                f"ALTER TABLE {quoted_table} ADD CONSTRAINT {preparer.quote(name)} FOREIGN KEY "
                f"({', '.join(preparer.quote(column) for column in local)}) REFERENCES "
                f"{preparer.quote(target_table)} ({', '.join(preparer.quote(column) for column in targets)}) "
                f"ON DELETE {ondelete};"
            )
    return expected


def _existing_key_constraints(sync_connection) -> set[str]:  # noqa: ANN001
    """库里现有的主键与外键，折算成与 `_expected_key_constraints` 同一套语义签名。"""
    inspector = inspect(sync_connection)
    signatures: set[str] = set()
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            # 整表缺失已由 `_missing_columns` 报出，这里再报一遍只会淹没根因。
            continue
        primary_key = inspector.get_pk_constraint(table.name) or {}
        columns = tuple(primary_key.get("constrained_columns") or ())
        if columns:
            signatures.add(_primary_key_signature(table.name, columns))
        for foreign_key in inspector.get_foreign_keys(table.name):
            options = foreign_key.get("options") or {}
            signatures.add(
                _foreign_key_signature(
                    table.name,
                    tuple(foreign_key["constrained_columns"]),
                    foreign_key["referred_table"],
                    tuple(foreign_key["referred_columns"]),
                    _normalize_ondelete(options.get("ondelete")),
                )
            )
    return signatures


def _primary_key_signature(table: str, columns: Sequence[str]) -> str:
    """主键的语义签名：只有表名与列（不含约束名，PG 对匿名主键自动起名 `<表>_pkey`）。"""
    return f"PRIMARY KEY {table}({', '.join(columns)})"


def _foreign_key_signature(
    table: str,
    columns: Sequence[str],
    target_table: str,
    target_columns: Sequence[str],
    ondelete: str,
) -> str:
    """外键的语义签名：本地列 → 目标表(目标列) + ON DELETE。

    `ondelete` 必须进签名：它决定「删 user 时消息会不会跟着走」。从 `CASCADE` 变成 `NO ACTION`
    之后外键照样存在、写入照样成功，只是删除会失败或留下永远查不到也删不掉的孤儿行——
    这是最容易在改表时被「顺手」改掉、又完全没有运行期症状的一处。
    """
    return (
        f"FOREIGN KEY {table}({', '.join(columns)}) "
        f"REFERENCES {target_table}({', '.join(target_columns)}) ON DELETE {ondelete}"
    )


def _normalize_ondelete(value: str | None) -> str:
    """把 ondelete 归一成可比较的形式。

    PostgreSQL 反射回来的是 `NO ACTION`（没写 ondelete 时），而模型侧是 `None`；大小写也不保证
    （`ondelete="cascade"` 是合法声明）。不归一化的话，一个完全正确的库会被判成漂移、起不来。
    """
    return (value or "NO ACTION").upper()


async def _missing_indexes() -> list[tuple[str, str]]:
    """模型里显式命名的索引 / 唯一约束 / CHECK 约束、库里没有的，返回 `[(名称, 建它用的 SQL)]`。

    只按**名称**比对：本仓库的索引与约束全部显式命名（匿名约束在 PG 侧是自动起名，无从比对），
    名字对不上就是漂移。丢失的后果都是静默的：`ux_sandbox_lease_one_per_user` 没了会让同一用户
    开出两台机器（重复计费），`uq_message_conversation_seq` 没了会让 `seq` 重号、跨设备顺序错乱，
    `ck_message_role` 没了会让拼错的 role 一路走到前端渲染的默认分支。
    """
    expected = _expected_named_objects()

    def collect(sync_connection) -> set[str]:  # noqa: ANN001
        from sqlalchemy import inspect as _inspect

        inspector = _inspect(sync_connection)
        names: set[str] = set()
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                # 整表缺失已由 `_missing_columns` 报出，这里再报一遍只会淹没根因。
                continue
            names.update(index["name"] for index in inspector.get_indexes(table.name) if index.get("name"))
            names.update(item["name"] for item in inspector.get_unique_constraints(table.name) if item.get("name"))
            names.update(item["name"] for item in inspector.get_check_constraints(table.name) if item.get("name"))
        return names

    async with engine.connect() as connection:
        existing = await connection.run_sync(collect)
    return _missing_named_objects(expected, existing)


def _missing_named_objects(expected: dict[str, str], existing: set[str]) -> list[tuple[str, str]]:
    """`expected`（名称 → 建它用的 SQL）里未出现在 `existing` 的项，按名称排序。

    纯函数：没有数据库也能测（单测直接喂两个集合）。这是整个守卫唯一能被自动化验证的部分，
    比对逻辑留在这里而不是塞进 `run_sync` 的闭包里，就是为了让「缺索引 / 缺唯一约束 / 缺 CHECK
    约束 / 全齐」四种情形都有用例。排序只为让报错顺序稳定（集合的迭代顺序随版本变化，日志不好比对）。
    """
    return [(name, create_sql) for name, create_sql in sorted(expected.items()) if name not in existing]


def _expected_named_objects() -> dict[str, str]:
    """模型里显式命名的索引、唯一约束与 CHECK 约束 → 建它用的 SQL（只用于报错文案，不执行）。"""
    preparer = postgresql.dialect().identifier_preparer
    expected: dict[str, str] = {}
    for table in Base.metadata.sorted_tables:
        quoted_table = preparer.format_table(table)
        for index in table.indexes:
            columns = ", ".join(_render_index_expression(expression) for expression in index.expressions)
            where = index.dialect_options["postgresql"].get("where")
            unique = "UNIQUE " if index.unique else ""
            suffix = f" WHERE {where}" if where is not None else ""
            index_name = index.name or ""
            expected[index_name] = (
                f"CREATE {unique}INDEX {preparer.quote(index_name)} ON {quoted_table} ({columns}){suffix};"
            )
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint) and constraint.name:
                columns = ", ".join(preparer.quote(column.name) for column in constraint.columns)
                constraint_name = str(constraint.name)
                expected[constraint_name] = (
                    f"ALTER TABLE {quoted_table} ADD CONSTRAINT {preparer.quote(constraint_name)} UNIQUE ({columns});"
                )
            elif isinstance(constraint, CheckConstraint) and constraint.name:
                # 枚举列的库层兜底（`app/db/base.py:enum_check`）。它同样只在首次建表时生效，
                # 存量库缺了它没有任何运行期症状，只能靠这里比出来。
                constraint_name = str(constraint.name)
                expected[constraint_name] = (
                    f"ALTER TABLE {quoted_table} ADD CONSTRAINT {preparer.quote(constraint_name)} "
                    f"CHECK ({constraint.sqltext});"
                )
    return expected


def _render_index_expression(expression) -> str:  # noqa: ANN001
    """索引列在 SQL 里的写法。`text()` 表达式（如 `created_at DESC`）原样保留：它是按字面 SQL 声明的。"""
    return getattr(expression, "name", None) or str(expression)
