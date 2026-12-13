"""运行时 schema 守卫：执行 sql/init.sql，并逐列/逐索引/逐主键外键比对模型与库，漂移即拒绝启动。"""

import logging
from collections.abc import Sequence

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint, inspect, text
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.db.base import PROJECT_ROOT, Base, engine

logger = logging.getLogger(__name__)

#: schema 唯一事实来源：整段幂等，可直接重复执行。
INIT_SQL_PATH = PROJECT_ROOT / "sql" / "init.sql"


def init_sql_text() -> str:
    return INIT_SQL_PATH.read_text(encoding="utf-8")


async def verify_schema_at_head() -> None:
    """执行 sql/init.sql 建表，然后逐列 / 逐主键外键 / 逐索引比对模型与库，漂移就拒绝启动。

    `CREATE TABLE IF NOT EXISTS` 对既有表是 no-op，新列永远建不出来，而启动照样成功，直到某条
    冷门路径 SELECT 才 500（CI 是空库，测试抓不到）；故比对后给出可复制的 ALTER TABLE，宁可起不来。
    三类比对的顺序是「缺列 → 缺主键/外键 → 缺索引」：越靠前越可能是根因（整张表缺失时，后两类
    只会补出一屏噪音）。
    """
    if not settings.database_apply_schema:
        logger.warning("已跳过建库脚本（DATABASE_APPLY_SCHEMA=false）")
        return
    # SQLAlchemy 的 text() 走预处理语句，一次只能一条命令；这里逐句执行。
    statements = [s.strip() for s in init_sql_text().split(";") if s.strip()]
    async with engine.begin() as connection:
        # 把当前环境名交给 SQL（`current_setting('bennett.app_env')`）。init.sql 末尾的开发
        # 默认账号靠它判断要不要播种：生产级环境下那条 INSERT 命中不了 WHERE。
        # `set_config(..., true)` 的第三个参数是 is_local——随事务结束自动失效，不会顺着
        # 连接池把「development」带到下一个拿这条连接的请求里。
        await connection.execute(
            text("SELECT set_config('bennett.app_env', :app_env, true)"),
            {"app_env": settings.app_env},
        )
        for statement in statements:
            await connection.execute(text(statement))

    missing = await _missing_columns()
    if missing:
        detail = "\n".join(f"  ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column};" for table, column in missing)
        raise RuntimeError(
            "数据库结构已漂移：模型里有这些列，库里没有——`sql/init.sql` 的 "
            "CREATE TABLE IF NOT EXISTS 对既有表不会加列。请重建开发库"
            "（docker compose down -v && docker compose up -d postgres），"
            "或在生产上手工执行：\n" + detail
        )

    missing_keys = await _missing_keys()
    if missing_keys:
        detail = "\n".join(f"  {fix_sql}" for _, fix_sql in missing_keys)
        raise RuntimeError(
            "数据库结构已漂移：模型里声明的主键 / 外键，库里没有，或语义不一致（本地列、目标表、目标列、"
            "ON DELETE）。这两类约束丢了都不会有「表不存在」那种响亮症状：缺 "
            "`fk_message_conversation_user` 时 `message.user_id` 就退化成一条普通 UUID，而同步 pull "
            "正是按它过滤租户——一条写错归属的消息会被投给另一个用户；缺主键则 `ON CONFLICT (id)` "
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
    后果是写入期报错（响亮），不像缺外键那样静默放行错误租户，所以这里刻意不查。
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
    落在它们的盲区里。后果比缺列更隐蔽——缺外键不报错，只是「租户绑定」这条不变量从库里消失，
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
