"""版本化增量迁移运行器：清单解析与应用逻辑，零基础设施（不连 Postgres）。

真库路径只有两件离线测不到的事——迁移语句在 PG 上执行、advisory lock 的等待行为——
它们不在这里的覆盖范围内（对应声明见提交说明）。这里锁三件能离线验证的事：
①文件名清单解析（排序/跳过非 .sql/.sql 不合规与重号点名报错）；
②应用逻辑的执行序列（只跑更高序号、同事务递增版本、失败回滚该文件且不继续）；
③开关口径与 init.sql 版本标记的对齐。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db import schema as db_schema


# ---------------------------------------------------------------------
# 清单解析（纯函数）
# ---------------------------------------------------------------------
def test_parse_migration_names_sorts_by_version():
    """序号顺序就是应用顺序：乱序输入必须排好，不许按目录枚举顺序碰运气。"""
    parsed = db_schema._parse_migration_names(["003_c.sql", "001_a.sql", "002_b.sql"])

    assert parsed == [(1, "001_a.sql"), (2, "002_b.sql"), (3, "003_c.sql")]


def test_parse_migration_names_skips_non_sql_files():
    """说明类文件（README.md 等）合法地住在迁移目录里，跳过它们是刻意的。"""
    parsed = db_schema._parse_migration_names(["README.md", "notes.txt", "002_b.sql"])

    assert parsed == [(2, "002_b.sql")]


@pytest.mark.parametrize(
    "bad_name",
    ["2_add_column.sql", "0002_add_column.sql", "002.sql", "002_Add_Column.sql", "002-add-column.sql"],
)
def test_parse_migration_names_rejects_malformed_sql_name_and_names_it(bad_name):
    """`.sql` 结尾却不合规是手滑写错，静默跳过等于变更永远不执行——报错并点名。"""
    with pytest.raises(RuntimeError, match="不合规") as exc_info:
        db_schema._parse_migration_names([bad_name])

    assert bad_name in str(exc_info.value)


def test_parse_migration_names_rejects_duplicate_version_and_names_both_files():
    """同序号两份文件必然有一份排错了队：报错点名两个文件，不任选其一执行。"""
    with pytest.raises(RuntimeError, match="序号重复") as exc_info:
        db_schema._parse_migration_names(["001_a.sql", "001_b.sql"])

    message = str(exc_info.value)
    assert "001_a.sql" in message
    assert "001_b.sql" in message


def test_migration_manifest_of_missing_directory_is_empty(tmp_path: Path):
    """目录不存在按空清单：行为与没有迁移机制时一致（只靠 init.sql 基线标记）。"""
    assert db_schema._migration_manifest(tmp_path / "不存在的目录") == []


def test_real_migration_manifest_is_the_baseline_only():
    """本仓库当前有基线版 1 + chat_run 版 2 + TOTP 版 3 + 模型 ACL 版 4，且与 init.sql 写入的版本对齐（bump 起点）。"""
    manifest = db_schema._migration_manifest()

    assert [(m.version, m.name) for m in manifest] == [
        (1, "001_baseline.sql"),
        (2, "002_chat_run.sql"),
        (3, "003_totp.sql"),
        (4, "004_model_acl.sql"),
    ]
    assert db_schema._declared_init_schema_version(db_schema.init_sql_text()) == manifest[-1].version
    assert db_schema._sql_statements(manifest[0].path.read_text(encoding="utf-8")) == []


# ---------------------------------------------------------------------
# init.sql 版本对齐
# ---------------------------------------------------------------------
def test_ensure_init_version_matches_manifest_accepts_aligned(tmp_path: Path):
    # 基线版本随 bump 推进（当前 init.sql 声明 4）：对齐用例必须跟到目录最高序号，
    # 否则它测的是「声明的版本恰好等于合成清单」而不是对齐逻辑本身。
    migrations = [
        db_schema.MigrationFile(version=1, name="001_baseline.sql", path=tmp_path / "001_baseline.sql"),
        db_schema.MigrationFile(version=2, name="002_chat_run.sql", path=tmp_path / "002_chat_run.sql"),
        db_schema.MigrationFile(version=3, name="003_totp.sql", path=tmp_path / "003_totp.sql"),
        db_schema.MigrationFile(version=4, name="004_model_acl.sql", path=tmp_path / "004_model_acl.sql"),
    ]

    db_schema._ensure_init_version_matches_manifest(migrations, db_schema.init_sql_text())  # 不抛即过


def test_ensure_init_version_matches_manifest_rejects_misaligned(tmp_path: Path):
    """忘了 bump 其中一处就必须在启动前炸：新库会被标到不存在的版本、增量被跳过。"""
    migrations = [db_schema.MigrationFile(version=5, name="005_x.sql", path=tmp_path / "005_x.sql")]

    with pytest.raises(RuntimeError, match="结构版本不一致"):
        db_schema._ensure_init_version_matches_manifest(migrations, db_schema.init_sql_text())


def test_ensure_init_version_matches_manifest_ignores_empty_manifest(tmp_path: Path):
    """目录为空时不校验（靠 init.sql 基线标记工作，与现状一致）。"""
    db_schema._ensure_init_version_matches_manifest([], "没有任何标记行")


def test_parse_schema_version_semantics():
    """缺失视为 0（还没应用过任何迁移）；非整数/负数是标记损坏，拒绝猜。"""
    assert db_schema._parse_schema_version(None) == 0
    assert db_schema._parse_schema_version("3") == 3

    with pytest.raises(RuntimeError, match="不是整数"):
        db_schema._parse_schema_version("abc")
    with pytest.raises(RuntimeError, match="负数"):
        db_schema._parse_schema_version("-1")


@pytest.mark.parametrize(
    ("table_existed", "existing_value", "expected"),
    [
        (False, None, True),  # 新库：建完目标形状后置最高版，不重放
        (True, "1", True),  # 已有标记：执行但 DO NOTHING，不回退更高版本
        (True, None, False),  # 无标记老库：留缺失给运行器从 0 补齐
    ],
)
def test_should_write_init_version_decision_matrix(table_existed, existing_value, expected):
    assert db_schema._should_write_init_version(table_existed, existing_value) is expected


def test_partition_schema_version_insert_separates_only_the_marker_insert():
    """只有末尾版本标记那一条被分出；真实 init.sql 里业务的 app_setting 写入不该被误分。"""
    regular, deferred = db_schema._partition_schema_version_insert(db_schema._sql_statements(db_schema.init_sql_text()))

    assert len(deferred) == 1
    assert "'schema_version'" in deferred[0]
    assert not any("'schema_version'" in statement for statement in regular)
    assert any("CREATE TABLE IF NOT EXISTS app_setting" in statement for statement in regular)


def test_sql_statements_drops_comment_only_chunks():
    """基线文件整份只有注释：切分后应为空语句列表，而不是一条注释当查询发给 PG。"""
    assert db_schema._sql_statements("-- 只有注释\n-- 没有语句") == []

    sql_text = "-- 前导注释\nALTER TABLE t ADD COLUMN IF NOT EXISTS c INTEGER;\n-- 尾部注释"

    assert db_schema._sql_statements(sql_text) == ["-- 前导注释\nALTER TABLE t ADD COLUMN IF NOT EXISTS c INTEGER"]


def test_sql_statements_keeps_dollar_quoted_do_block_whole():
    """README 的幂等加约束写法是 DO $$ ...; ...; END $$;：块内分号不能把语句切碎。"""
    sql_text = (
        "DO $$\n"
        "BEGIN\n"
        "    ALTER TABLE provider_model ADD CONSTRAINT ck_provider_model_min_role\n"
        "        CHECK (min_role IN ('user', 'admin', 'superadmin'));\n"
        "EXCEPTION WHEN duplicate_object THEN NULL;\n"
        "END\n"
        "$$;\n"
    )

    statements = db_schema._sql_statements(sql_text)

    assert len(statements) == 1
    assert statements[0].startswith("DO $$")
    assert statements[0].endswith("$$")
    assert "duplicate_object THEN NULL;" in statements[0]


def test_sql_statements_keeps_tagged_dollar_quoted_block_whole():
    sql_text = "SELECT $body$ a; b; c $body$; SELECT 2;"

    assert db_schema._sql_statements(sql_text) == ["SELECT $body$ a; b; c $body$", "SELECT 2"]


def test_sql_statements_ignores_semicolons_inside_quotes_and_comments():
    sql_text = (
        "INSERT INTO t (v) VALUES ('a;b''c');\n"
        'SELECT "col;name" FROM t; -- comment; still comment\n'
        "SELECT 1; /* block; comment */ SELECT 2;"
    )

    statements = db_schema._sql_statements(sql_text)

    assert len(statements) == 4
    assert statements[0] == "INSERT INTO t (v) VALUES ('a;b''c')"
    assert statements[1] == 'SELECT "col;name" FROM t'
    assert statements[2].endswith("SELECT 1")
    assert statements[3] == "/* block; comment */ SELECT 2"


def test_sql_statements_keeps_real_model_acl_migration_whole():
    """004 的 DO 块必须原样作为一整条发出，否则存量库启动走 _run_migrations 时被切碎报错。"""
    manifest = db_schema._migration_manifest()
    sql_text = manifest[-1].path.read_text(encoding="utf-8")

    statements = db_schema._sql_statements(sql_text)

    assert len(statements) == 3
    assert "ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS min_role" in statements[0]
    assert "ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS supports_vision" in statements[1]
    assert statements[2].startswith("DO $$")
    assert statements[2].endswith("$$")


def test_model_acl_migration_covers_provider_model_acl_columns_and_check():
    """004 是 559029b 两列的唯一存量库补票：缺了它，_missing_columns 的守卫会拒绝存量库启动。"""
    manifest = db_schema._migration_manifest()
    migration = next(m for m in manifest if m.name == "004_model_acl.sql")
    sql_text = migration.path.read_text(encoding="utf-8")

    assert (
        "ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS min_role VARCHAR(20) NOT NULL DEFAULT 'user';" in sql_text
    )
    assert "ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS supports_vision BOOLEAN;" in sql_text
    assert "ck_provider_model_min_role" in sql_text
    assert "CHECK (min_role IN ('user', 'admin', 'superadmin'))" in sql_text
    # 加约束没有 IF NOT EXISTS：必须走 README 规定的 DO ... EXCEPTION WHEN duplicate_object 幂等写法。
    assert "EXCEPTION WHEN duplicate_object THEN NULL" in sql_text


# ---------------------------------------------------------------------
# 应用逻辑（假事务捕获执行序列）
# ---------------------------------------------------------------------
class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeConnection:
    """共享同一份 store 与执行记录：每次 begin() 是新连接，但像真库一样看到同一行版本标记。

    识别语句靠形状而不是精确字符串：读版本返回 store 当前值，写版本（带 key/value 参数的
    INSERT）更新 store，含 BOOM 标记的语句抛错模拟 PG 报错。事务回滚由 _FakeTransaction
    在异常时把 store 恢复到进入前快照——与真库的事务回滚同语义。
    """

    def __init__(self, store, executed):
        self._store = store
        self._executed = executed

    async def execute(self, statement, params=None):
        sql = str(statement)
        self._executed.append((sql, params))
        if "BOOM" in sql:
            raise RuntimeError("simulated database error")
        if sql.startswith("INSERT INTO app_setting") and params is not None:
            self._store["value"] = params["value"]
            return _FakeResult(None)
        if sql.startswith("SELECT value FROM app_setting"):
            return _FakeResult(self._store["value"])
        return _FakeResult(None)


class _FakeTransaction:
    def __init__(self, store, executed):
        self._store = store
        self._executed = executed
        self._snapshot = None
        self.connection = _FakeConnection(store, executed)

    async def __aenter__(self):
        self._snapshot = dict(self._store)
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._store.clear()
            self._store.update(self._snapshot)
        return False


def _fake_begin(store, executed):
    def begin():
        return _FakeTransaction(store, executed)

    return begin


def _write_migrations(tmp_path: Path, files: dict[str, str]) -> list[db_schema.MigrationFile]:
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return db_schema._migration_manifest(tmp_path)


def _executed_sqls(executed) -> list[str]:
    return [sql for sql, _ in executed]


async def test_run_migrations_applies_only_newer_than_current_and_bumps_each_version(tmp_path: Path):
    """当前版 1、目录有 1/2/3 → 只跑 2、3，每份在自己的事务里先拿锁、后同事务更新版本号。"""
    migrations = _write_migrations(
        tmp_path,
        {
            "001_one.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c1 INTEGER;",
            "002_two.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c2 INTEGER;",
            "003_three.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c3 INTEGER;",
        },
    )
    store = {"value": "1"}
    executed = []

    final = await db_schema._run_migrations(migrations, 1, begin_transaction=_fake_begin(store, executed))

    sqls = _executed_sqls(executed)
    assert final == 3
    assert store["value"] == "3"
    assert not any("c1" in sql for sql in sqls)
    assert sum("c2 INTEGER" in sql for sql in sqls) == 1
    assert sum("c3 INTEGER" in sql for sql in sqls) == 1
    # 每份执行的事务先取启动锁、版本更新在语句之后（同事务的先后由执行序列证明）。
    lock_indexes = [i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql]
    assert len(lock_indexes) == 2
    upsert_values = [
        params["value"]
        for _, params in executed
        if params and params.get("key") == "schema_version" and "value" in params
    ]
    assert upsert_values == ["2", "3"]
    for lock_index, marker in zip(lock_indexes, ["c2 INTEGER", "c3 INTEGER"], strict=True):
        assert sqls.index(next(sql for sql in sqls if marker in sql)) > lock_index


async def test_run_migrations_skips_everything_when_already_at_head(tmp_path: Path):
    """已在最高版时连事务都不开——新库走 init.sql 标记路径正是这个形状。"""
    migrations = _write_migrations(tmp_path, {"001_one.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c1 INTEGER;"})
    store = {"value": "1"}
    executed = []

    final = await db_schema._run_migrations(migrations, 1, begin_transaction=_fake_begin(store, executed))

    assert final == 1
    assert executed == []


async def test_run_migrations_failure_rolls_back_file_and_stops(tmp_path: Path):
    """某份迁移失败 → 该文件回滚（版本不推进）、后续文件不跑、错误点名该文件上抛。"""
    migrations = _write_migrations(
        tmp_path,
        {
            "002_two.sql": "ALTER TABLE t BOOM;",
            "003_three.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c3 INTEGER;",
        },
    )
    store = {"value": "1"}
    executed = []

    with pytest.raises(RuntimeError, match="002_two.sql") as exc_info:
        await db_schema._run_migrations(migrations, 1, begin_transaction=_fake_begin(store, executed))

    assert exc_info.value.__cause__ is not None
    assert store["value"] == "1"
    assert not any("c3" in sql for sql in _executed_sqls(executed))


async def test_run_migrations_rereads_version_under_lock_and_skips_already_applied(tmp_path: Path):
    """传入的当前版是锁外旧读数：另一实例已应用 002 后，本实例在锁内重读到 2，不重复执行 002。"""
    migrations = _write_migrations(
        tmp_path,
        {
            "002_two.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c2 INTEGER;",
            "003_three.sql": "ALTER TABLE t ADD COLUMN IF NOT EXISTS c3 INTEGER;",
        },
    )
    store = {"value": "2"}  # 锁外旧读数是 1，库里实际已被对方推到 2
    executed = []

    final = await db_schema._run_migrations(migrations, 1, begin_transaction=_fake_begin(store, executed))

    sqls = _executed_sqls(executed)
    assert final == 3
    assert not any("c2" in sql for sql in sqls)
    assert any("c3" in sql for sql in sqls)


async def test_run_migrations_comment_only_file_still_bumps_version(tmp_path: Path):
    """空语句迁移（基线形状）：无语句可执行，但版本仍从 0 推到 1——从缺失标记起步的路径。"""
    migrations = _write_migrations(tmp_path, {"001_baseline.sql": "-- 基线：无语句\n"})
    store = {"value": None}
    executed = []

    final = await db_schema._run_migrations(migrations, 0, begin_transaction=_fake_begin(store, executed))

    assert final == 1
    assert store["value"] == "1"
    non_lock_non_bookkeeping = [
        sql for sql in _executed_sqls(executed) if "pg_advisory_xact_lock" not in sql and "app_setting" not in sql
    ]
    assert non_lock_non_bookkeeping == []


async def test_verify_schema_at_head_does_nothing_when_switch_off(monkeypatch):
    """开关口径与此前一致：DATABASE_APPLY_SCHEMA=false 时整段跳过——不碰库、不跑迁移、不校验。"""

    class _ExplodingEngine:
        def begin(self):  # noqa: ANN201
            raise AssertionError("开关关闭时不应打开任何事务")

    monkeypatch.setattr(db_schema.settings, "database_apply_schema", False)
    monkeypatch.setattr(db_schema, "engine", _ExplodingEngine())

    await db_schema.verify_schema_at_head()  # 不抛即过（解析清单也不应发生在这道门之后）
