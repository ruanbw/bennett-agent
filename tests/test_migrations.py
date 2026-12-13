"""迁移脚手架的离线测试：零基础设施（不连库、不连网）。

锁五件事：①迁移链是一条单链且头就是最后一个增量脚本；②upgrade() 在「业务表已存在」分支只 stamp、
「表不存在」分支报错引导跑 init.sql（用替身 connection 模拟，不碰 PostgreSQL）；③downgrade()
只删版本行、不碰业务表；④每个增量脚本的语句形状（先加列、再回填、再建索引，且一条语句一条命令）；
⑤env.py 的两个关键绑定用 AST 断言——target_metadata 必须赋值为
app.db 的 Base.metadata（指到空 metadata 会安静产出错误脚本），连接串必须取自
settings.database_url（alembic.ini 不落第二份）。env.py 本身不 import：alembic.context
只在 alembic 初始化好的运行环境里有意义，exec 它反而是在测框架而不是测我们写的东西。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _script_directory() -> ScriptDirectory:
    """与 alembic.ini 等价的编程式配置，只用于读取迁移链结构。"""
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    return ScriptDirectory.from_config(cfg)


def test_migration_chain_is_single_linear_chain_with_the_latest_head():
    """迁移链必须是一条单链（无分叉多头），头是最后一个增量脚本。"""
    script = _script_directory()

    assert script.get_heads() == ["0004_attachment"]

    # walk 从 base 到 head 恰好一条链：每个增量接在前一个后面。
    walked = list(script.walk_revisions())
    assert [rev.revision for rev in walked] == [
        "0004_attachment",
        "0003_sanitize_context_window",
        "0002_sync_tombstone_gc",
        "0001_baseline",
    ]
    assert walked[-1].down_revision is None
    assert walked[0].down_revision == "0003_sanitize_context_window"


def test_baseline_module_exports_alembic_identifiers():
    """迁移文件就是 Alembic 的加载单元：revision 标识符必须可被直接 import 并与链上一致。"""
    module = importlib.import_module("migrations.versions.0001_baseline")

    assert module.revision == "0001_baseline"
    assert module.down_revision is None


def test_tombstone_gc_module_exports_alembic_identifiers():
    """增量脚本同样要能被 Alembic 按链正确接上：down_revision 指错就是一个分叉的第二个头。"""
    module = importlib.import_module("migrations.versions.0002_sync_tombstone_gc")

    assert module.revision == "0002_sync_tombstone_gc"
    assert module.down_revision == "0001_baseline"


def test_context_window_cleanup_module_exports_alembic_identifiers():
    module = importlib.import_module("migrations.versions.0003_sanitize_context_window")

    assert module.revision == "0003_sanitize_context_window"
    assert module.down_revision == "0002_sync_tombstone_gc"


class _RecordingBind:
    """记录 execute 收到的语句的替身 connection（scalar 走构造时的预设值）。"""

    def __init__(self, scalar_value: bool) -> None:
        self.scalar_value = scalar_value
        self.statements: list[str] = []

    def execute(self, statement):  # noqa: ANN001, ANN201
        self.statements.append(str(statement))
        return SimpleNamespace(scalar=lambda: self.scalar_value)


def test_upgrade_stamps_when_business_tables_exist():
    """表已在（init.sql 已跑过）：创建版本表并 stamp，不抛错、不产出任何业务 DDL。

    探针 + CREATE + INSERT 必须是**三条**独立语句：asyncpg 走扩展查询协议时一个 statement
    只接受一条命令，两条 SQL 拼在一起在生产上是 `cannot insert multiple commands into a
    prepared statement`（而 psycopg2 驱动的本地环境照样跑通，所以离线用例要盯住条数）。
    """
    baseline = importlib.import_module("migrations.versions.0001_baseline")
    recorded = _RecordingBind(True)

    with patch.object(baseline.op, "get_bind", return_value=recorded):
        baseline.upgrade()

    assert len(recorded.statements) == 3
    assert "to_regclass" in recorded.statements[0]
    assert "CREATE TABLE IF NOT EXISTS alembic_version" in recorded.statements[1]
    assert "INSERT INTO alembic_version" in recorded.statements[2]
    assert "0001_baseline" in recorded.statements[2]
    # 单条语句里不许再出现分号分隔的第二条命令。
    for statement in recorded.statements[1:]:
        assert statement.count(";") == 0


def test_upgrade_raises_and_points_to_init_sql_when_tables_absent():
    """空库/新库：报错并引导先跑 sql/init.sql——Alembic 不接管首建，两套建表并存是漂移之源。"""
    baseline = importlib.import_module("migrations.versions.0001_baseline")
    recorded = _RecordingBind(False)

    with patch.object(baseline.op, "get_bind", return_value=recorded), pytest.raises(RuntimeError, match="init.sql"):
        baseline.upgrade()

    # 报错分支不许有任何 DDL 副作用：只有那一条探针查询。
    assert len(recorded.statements) == 1
    assert "to_regclass" in recorded.statements[0]


def test_downgrade_deletes_only_the_version_row():
    """downgrade 只删版本行：业务表的事实来源在 init.sql，Alembic 无权回滚它。"""
    baseline = importlib.import_module("migrations.versions.0001_baseline")
    recorded = _RecordingBind(True)

    with patch.object(baseline.op, "get_bind", return_value=recorded):
        baseline.downgrade()

    assert len(recorded.statements) == 1
    assert recorded.statements[0] == "DELETE FROM alembic_version WHERE version_num = '0001_baseline'"


def test_tombstone_gc_upgrade_adds_columns_and_backfills_before_purging():
    """升级必须「先加列 → 再回填 → 再建索引」，且回填用服务端 now()。

    回填这一步漏掉了，存量墓碑的 `tombstoned_at` 全是 NULL，回收条件（`tombstoned_at < cutoff`）
    对 NULL 永不成立——等于升级完还是什么都不回收；而如果反过来拿客户端的 `created_at` 回填，
    升级瞬间会把全部历史墓碑一次性判过期，删除信号当场丢光。
    另外每条语句都是独立的 `execute`：asyncpg 的扩展协议下一个 statement 只允许一条命令。
    """
    module = importlib.import_module("migrations.versions.0002_sync_tombstone_gc")
    recorded = _RecordingBind(True)

    with patch.object(module.op, "get_bind", return_value=recorded):
        module.upgrade()

    statements = recorded.statements
    assert len(statements) == 4
    assert statements[0].startswith("ALTER TABLE conversation ADD COLUMN IF NOT EXISTS tombstoned_at TIMESTAMPTZ")
    assert statements[1] == "UPDATE conversation SET tombstoned_at = now() WHERE deleted AND tombstoned_at IS NULL"
    assert statements[2].startswith("ALTER TABLE sync_counter ADD COLUMN IF NOT EXISTS purged_before BIGINT")
    assert "DEFAULT 0" in statements[2]
    assert statements[3].startswith("CREATE INDEX IF NOT EXISTS ix_conversation_tombstone")
    assert "WHERE deleted" in statements[3]
    # 回填语句里不许出现客户端时间戳：那是客户端可填的值。
    assert "created_at" not in statements[1]
    assert "updated_at" not in statements[1]
    for statement in statements:
        assert statement.count(";") == 0


def test_tombstone_gc_downgrade_drops_only_the_new_objects():
    """降级只移除本次新增的列与索引，不碰任何业务行。"""
    module = importlib.import_module("migrations.versions.0002_sync_tombstone_gc")
    recorded = _RecordingBind(True)

    with patch.object(module.op, "get_bind", return_value=recorded):
        module.downgrade()

    assert recorded.statements == [
        "DROP INDEX IF EXISTS ix_conversation_tombstone",
        "ALTER TABLE sync_counter DROP COLUMN IF EXISTS purged_before",
        "ALTER TABLE conversation DROP COLUMN IF EXISTS tombstoned_at",
    ]
    assert not [statement for statement in recorded.statements if "DELETE FROM conversation" in statement]


def test_context_window_cleanup_nulls_only_unusably_small_windows():
    """低于 4096 的窗口置 NULL（未知），让这些模型恢复可用；正常窗口一行不动。

    改 schema 校验只能挡住新写入；库里已有的 1024/2048 仍会让该模型每轮都判超限。
    置 NULL 会退回「窗口未知就放行」的路径，是可逆的；删模型则是不可逆的功能损失。
    """
    module = importlib.import_module("migrations.versions.0003_sanitize_context_window")
    recorded = _RecordingBind(True)

    with patch.object(module.op, "get_bind", return_value=recorded):
        module.upgrade()

    assert recorded.statements == [
        "UPDATE provider_model SET context_window = NULL WHERE context_window IS NOT NULL AND context_window < 4096"
    ]
    assert ";" not in recorded.statements[0]


def test_context_window_cleanup_downgrade_restores_nothing():
    """原值已被证明不可用，也没有地方保存它；降级必须是空操作而不是猜一个值。"""
    module = importlib.import_module("migrations.versions.0003_sanitize_context_window")
    recorded = _RecordingBind(True)

    with patch.object(module.op, "get_bind", return_value=recorded):
        module.downgrade()

    assert recorded.statements == []


def _env_py_source() -> str:
    return (PROJECT_ROOT / "migrations" / "env.py").read_text(encoding="utf-8")


def test_env_py_targets_app_db_metadata():
    """env.py 的 target_metadata 必须赋值为 app.db 的 Base.metadata。

    指到别的（空）metadata 上，autogenerate 会安静地产出「从零建全库」的错误脚本。
    用 AST 断言而不是 import env.py：`alembic.context` 只在 alembic 初始化好的运行环境里
    有 config 可言，在 pytest 里 exec 它测的是框架初始化而不是我们写的东西。
    """
    tree = ast.parse(_env_py_source())

    imports_base = any(
        isinstance(node, ast.ImportFrom) and node.module == "app.db" and any(a.name == "Base" for a in node.names)
        for node in ast.walk(tree)
    )
    targets_metadata = any(
        isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "target_metadata" for t in node.targets)
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "Base"
        and node.value.attr == "metadata"
        for node in ast.walk(tree)
    )

    assert imports_base
    assert targets_metadata


def test_env_py_uses_settings_database_url():
    """连接串取自 app.config.settings（唯一配置真相），alembic.ini 里不落第二份。"""
    tree = ast.parse(_env_py_source())

    imports_settings = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "app.config"
        and any(a.name == "settings" for a in node.names)
        for node in ast.walk(tree)
    )
    binds_url = 'set_main_option("sqlalchemy.url", settings.database_url)' in _env_py_source()

    assert imports_settings
    assert binds_url
