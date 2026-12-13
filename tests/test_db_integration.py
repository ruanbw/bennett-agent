"""**只能靠真 Postgres 验**的写路径：同步引擎与模型目录开关。需要库，默认跳过。

`tests/test_sync.py` 覆盖的是「不碰数据库」的那部分（游标不透明、行数上限、唤醒端口、
认证闸门、锁的粒度、指标）。剩下的才是真正危险的一半：幂等 upsert、版本发号、墓碑、
配额、分页游标——这些语义全写在 SQL 表达式里（`ON CONFLICT ... WHERE`、`RETURNING`、
`pg_advisory_xact_lock`），没有可替换的仓储缝，用替身测等于测替身。

而那些分支**错了不报错**：不抛异常、不返 5xx，只表现为「两台设备对不上」或「删掉的会话
又回来了」。这是全仓唯一一处「故障静默」的写路径，所以这里宁可要一条带真库的用例。

同一份文件里还有模型目录的批量开关：`is_default` 与 `enabled` 的一致性只能靠行级语义验。

用量账本（`usage_ledger`）、管理审计（`admin_audit`）、工具审计（`tool_audit`）三张表同样
只在真库上验：它们的汇总/分组/过滤查询与 CHECK、外键 `ON DELETE` 行为都是 SQL 语义，
假 session 只能验字段映射。另外还有一条 schema 路径冒烟：空库走 `verify_schema_at_head`
（`sql/init.sql` + 生产迁移目录 + schema guard 全段），再用临时 `002` 迁移验迁移运行器的
版本推进与幂等跳过。这几组构成 `.github/workflows/nightly.yml` 的真库门禁（常规 CI 不跑
本文件，见 `docs/ops/testing.md`「需要真库的用例」）。

跑法：

```bash
docker run --rm -d --name sync-it -e POSTGRES_PASSWORD=it -p 55432:5432 postgres:17-alpine
SYNC_IT_DATABASE_URL=postgresql+asyncpg://postgres:it@127.0.0.1:55432/postgres \\
  uv run pytest tests/test_db_integration.py -q
```

不给环境变量时整个文件跳过，CI 的常规用例不受影响。
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator

import pytest

from app.schemas.sync import ConversationIn, MessageIn, PushRequest

#: 显式的库地址。不复用 `DATABASE_URL`：这个用例会 TRUNCATE，必须指向一个一次性的库。
DSN = os.getenv("SYNC_IT_DATABASE_URL", "")

pytestmark = [
    pytest.mark.skipif(not DSN, reason="需要 SYNC_IT_DATABASE_URL 指向一次性 Postgres"),
    # 同一个库、每个用例前清空：并行跑时两个 worker 会互相把对方的行清掉，
    # 症状是随机的「外键不存在」。整组锁在一个 worker 上串行执行。
    pytest.mark.xdist_group("sync_integration"),
]


async def _truncate(engine) -> None:  # noqa: ANN001 - AsyncEngine
    """清空这几张表。用 Core 语句而不是裸 SQL：表名不经过字符串拼接。"""
    from sqlalchemy import delete

    from app.db.models.audit import AdminAudit
    from app.db.models.provider import AppSetting, ModelProvider, ProviderModel
    from app.db.models.sync import Conversation, Message, SyncCounter
    from app.db.models.tool_audit import ToolAudit
    from app.db.models.usage import UsageLedger
    from app.db.models.user import AccessToken, User

    async with engine.begin() as conn:
        # 顺序按外键依赖：消息 → 会话 → 计数 → 三张新审计/账本表 → 模型 → 提供商 → 设置 → 会话 token → 用户
        # 三张新表必须在 User 之前删：usage_ledger/tool_audit 是 CASCADE（删用户会连带删行，
        # 顺序倒了也能删掉，但 admin_audit 是 SET NULL——先删用户它只会置空不删行，会串到下一用例）。
        for table in (
            Message,
            Conversation,
            SyncCounter,
            UsageLedger,
            ToolAudit,
            AdminAudit,
            ProviderModel,
            ModelProvider,
            AppSetting,
            AccessToken,
            User,
        ):
            await conn.execute(delete(table))


async def _seed_user(engine, user_id: uuid.UUID) -> None:  # noqa: ANN001 - AsyncEngine
    from sqlalchemy import insert

    from app.db.models.user import User

    async with engine.begin() as conn:
        await conn.execute(
            insert(User).values(
                id=user_id,
                email=f"it-{user_id.hex[:8]}@example.com",
                hashed_password="x",
                is_active=True,
                is_superuser=False,
                is_verified=True,
                role="user",
            )
        )


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def engine():
    """独立引擎：不碰应用进程级的那个（`app.db.base` 的 engine 指向配置里的库）。"""
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.db.models  # noqa: F401 - 导入即注册全部表到 Base.metadata
    from app.db.base import Base

    eng = create_async_engine(DSN, pool_pre_ping=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def session_factory(engine, monkeypatch) -> AsyncIterator[None]:
    """把 `sync_service` 的会话工厂指到测试库，并在每个用例前清空。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import sync_service

    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sync_service, "async_session_maker", factory)

    await _truncate(engine)
    yield


@pytest.fixture
async def user_id(engine, session_factory) -> uuid.UUID:
    """一个**已落库**的用户 id：`conversation.user_id` 有外键，光造个 uuid 不够。

    显式依赖 `session_factory`（它负责清库），保证「先清空、再种用户」——顺序反了就是
    每个用例都撞外键，而报错信息只会说「用户不存在」。
    """
    uid = uuid.uuid4()
    await _seed_user(engine, uid)
    return uid


def _now() -> int:
    return int(time.time() * 1000)


def conversation(session_id: str, *, rev: int = 1, title: str = "标题", deleted: bool = False) -> ConversationIn:
    return ConversationIn(
        id=session_id,
        title=title,
        model="auto/x",
        reasoning_effort="medium",
        is_pinned=False,
        deleted=deleted,
        client_rev=rev,
        created_at=_now(),
        updated_at=_now(),
    )


def message(session_id: str, message_id: str, *, rev: int = 1, text: str = "hi") -> MessageIn:
    return MessageIn(
        id=message_id,
        conversation_id=session_id,
        role="user",
        payload={"content": text},
        client_rev=rev,
        created_at=_now(),
    )


# ---------------------------------------------------------------------
# 1. 幂等：纯重放不推进版本
# ---------------------------------------------------------------------
async def test_replaying_the_same_batch_does_not_advance_the_cursor(user_id):
    """重放同一批不能推进版本。

    推进了会怎样：每次重试都白白唤醒该用户所有设备，它们空拉一次再挂回去；版本号还会
    被心跳式重试推到一个没有对应内容的数字，游标就从「内容位置」退化成「重试次数」。
    """
    from app.services import sync_service

    batch = PushRequest(conversations=[conversation("sess_a")], messages=[message("sess_a", "m_1")])

    first = await sync_service.push(user_id, batch)
    head_after_first = await sync_service.head_version(user_id)
    second = await sync_service.push(user_id, batch)

    assert (first.accepted.conversations, first.accepted.messages) == (1, 1)
    assert (second.accepted.conversations, second.accepted.messages) == (1, 1)
    assert second.rejected == []
    assert await sync_service.head_version(user_id) == head_after_first, "纯重放不该再发一次号"


# ---------------------------------------------------------------------
# 2. 旧修订被拒
# ---------------------------------------------------------------------
async def test_an_older_client_revision_is_rejected_as_stale(user_id):
    """`client_rev` 更旧的行必须被拒：它是「旧内容覆盖新内容」的唯一防线。

    没有它，一台离线设备恢复后把两小时前的标题推上来，另一台就会看到标题倒退。
    """
    from app.services import sync_service

    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a", rev=2, title="新标题")]))
    result = await sync_service.push(
        user_id,
        PushRequest(conversations=[conversation("sess_a", rev=1, title="旧标题")]),
    )

    assert [row.reason for row in result.rejected] == ["stale"]
    pulled = await sync_service.pull(user_id, 0)
    assert [row.title for row in pulled.conversations] == ["新标题"]


# ---------------------------------------------------------------------
# 3. 墓碑不可复活
# ---------------------------------------------------------------------
async def test_a_tombstone_cannot_be_revived_by_a_later_write(user_id):
    """删除是单向的。允许复活的话，一台带着旧缓存的设备一联网就能把用户删掉的会话顶回来。"""
    from app.services import sync_service

    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a", rev=1)]))
    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a", rev=2, deleted=True)]))
    revived = await sync_service.push(
        user_id,
        PushRequest(conversations=[conversation("sess_a", rev=3, deleted=False)]),
    )

    assert [row.reason for row in revived.rejected] == ["conversation_deleted"]
    pulled = await sync_service.pull(user_id, 0)
    assert [row.deleted for row in pulled.conversations] == [True], "墓碑行本身仍是删除态"


async def test_messages_cannot_be_written_into_a_deleted_conversation(user_id):
    """墓碑会话里写消息要报「会话已删」而不是「会话不存在」：前者让客户端丢行，后者会让它重试。"""
    from app.services import sync_service

    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a", rev=1)]))
    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a", rev=2, deleted=True)]))
    result = await sync_service.push(user_id, PushRequest(messages=[message("sess_a", "m_1")]))

    assert [row.reason for row in result.rejected] == ["conversation_deleted"]


async def test_a_tombstone_for_an_unknown_conversation_blocks_the_later_create(user_id):
    """离线期间「新建又删除」的会话，删除行可能先于创建行到达。

    墓碑不落库时这条删除会被「接受但丢弃」，后到的创建照常插入，用户删掉的会话自己回来了。
    """
    from app.services import sync_service

    deleted = await sync_service.push(
        user_id,
        PushRequest(conversations=[conversation("sess_ghost", rev=2, deleted=True)]),
    )
    created = await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_ghost", rev=1)]))

    assert deleted.rejected == []
    assert [row.reason for row in created.rejected] == ["conversation_deleted"]
    pulled = await sync_service.pull(user_id, 0)
    assert [(row.id, row.deleted) for row in pulled.conversations] == [("sess_ghost", True)]


async def test_a_tombstone_does_not_consume_the_conversation_quota(monkeypatch, user_id):
    """墓碑不占 live 配额：删掉一个会话必须能再建一个，否则用户会被自己删过的会话锁死。"""
    from app.config import settings
    from app.services import sync_service

    monkeypatch.setattr(settings, "sync_max_conversations_per_user", 1)
    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_live")]))
    ghost = await sync_service.push(
        user_id,
        PushRequest(conversations=[conversation("sess_ghost", rev=2, deleted=True)]),
    )
    over = await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_new")]))

    assert ghost.rejected == []
    assert [row.reason for row in over.rejected] == ["quota_exceeded"]


# ---------------------------------------------------------------------
# 4. 配额按 seq_counter 计
# ---------------------------------------------------------------------
async def test_message_quota_is_counted_from_seq_counter(monkeypatch, user_id):
    """配额基数取会话的 `seq_counter`（发过多少条消息），不再每次 push 做 GROUP BY。

    这条断言守的是「换成 seq_counter 之后口径没变」：它必须等于实际插入的消息数，
    少算会放行超额写入，多算会误拒正常客户端。
    """
    from app.config import settings
    from app.services import sync_service

    monkeypatch.setattr(settings, "sync_max_messages_per_conversation", 2)
    await sync_service.push(user_id, PushRequest(conversations=[conversation("sess_a")]))
    first = await sync_service.push(
        user_id,
        PushRequest(messages=[message("sess_a", "m_1"), message("sess_a", "m_2")]),
    )
    over = await sync_service.push(user_id, PushRequest(messages=[message("sess_a", "m_3")]))

    assert (first.accepted.messages, first.rejected) == (2, [])
    assert [row.reason for row in over.rejected] == ["quota_exceeded"]


# ---------------------------------------------------------------------
# 5. 分页游标
# ---------------------------------------------------------------------
async def test_the_cursor_stops_at_the_last_returned_row_when_truncated(user_id):
    """截断时游标只能前进到「最后一条真正返回的行」，不能直接跳到 head。

    跳到 head 的后果是**静默丢数据**：客户端拿到的游标已经越过它没收到的那几行，
    此后再也拉不到它们，两台设备永远对不上。
    """
    from app.services import sync_service

    for index in range(3):
        await sync_service.push(user_id, PushRequest(conversations=[conversation(f"sess_{index}")]))
    head = await sync_service.head_version(user_id)

    page = await sync_service.pull(user_id, 0, limit=1)

    assert len(page.conversations) == 1
    assert page.has_more is True
    assert page.cursor != head, "游标不能跳到 head，否则没返回的行永久丢失"

    rest = await sync_service.pull(user_id, sync_service.parse_cursor(page.cursor))
    assert len(rest.conversations) == 2


# ---------------------------------------------------------------------
# 6. 跨用户
# ---------------------------------------------------------------------
async def test_rows_owned_by_another_user_are_rejected(user_id, engine):
    """别人的会话 id 推上来只报 `not_owned`，不能改到对方的行，也不能报成「不存在」
    （那会变成「这个 id 存不存在」的探针）。"""
    from app.services import sync_service

    other = uuid.uuid4()
    await _seed_user(engine, other)
    await sync_service.push(other, PushRequest(conversations=[conversation("sess_a", title="对方的")]))

    result = await sync_service.push(
        user_id,
        PushRequest(
            conversations=[conversation("sess_a", rev=9, title="抢过来")],
            messages=[message("sess_a", "m_1")],
        ),
    )

    assert [row.reason for row in result.rejected] == ["not_owned", "conversation_missing"]
    # 对方那一行没被动过
    assert [row.title for row in (await sync_service.pull(other, 0)).conversations] == ["对方的"]
    assert (await sync_service.pull(user_id, 0)).conversations == []


# ---------------------------------------------------------------------
# 模型目录：批量开关与默认标记
# ---------------------------------------------------------------------
async def _seed_provider(engine, *, models: int = 2) -> uuid.UUID:  # noqa: ANN001 - AsyncEngine
    """造一个提供商和几个模型，其中第一个是默认模型。"""
    from sqlalchemy import insert

    from app.db.models.provider import ModelProvider, ProviderModel

    provider_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(ModelProvider).values(
                id=provider_id,
                name="IT 提供商",
                slug=f"it-{provider_id.hex[:8]}",
                base_url="https://example.invalid/v1",
                api_key=None,
                auth_style="bearer",
                extra_headers={},
                preset_key=None,
                enabled=True,
            )
        )
        for index in range(models):
            await conn.execute(
                insert(ProviderModel).values(
                    id=uuid.uuid4(),
                    provider_id=provider_id,
                    model_id=f"it-model-{index}",
                    display_name=f"IT 模型 {index}",
                    description=None,
                    reasoning=None,
                    supported_reasoning_levels=[],
                    context_window=None,
                    max_output_tokens=None,
                    raw=None,
                    enabled=True,
                    is_default=index == 0,
                )
            )
    return provider_id


async def test_bulk_disable_also_clears_the_default_flag(engine, monkeypatch, user_id):
    """停用整个目录时必须一并清掉 `is_default`。

    留着会怎样：默认模型指向一条停用行，而 `resolve_request_model` 只认启用行——用户每次用
    「默认」都会失败，且界面上那行看起来还是默认。单条更新（`update_provider_model`）本来
    就是这个口径，批量动作不能例外。
    """
    from sqlalchemy import select

    from app.db.models.provider import ProviderModel
    from app.services.model_service import provider_sync

    provider_id = await _seed_provider(engine)
    monkeypatch.setattr(
        provider_sync,
        "async_session_maker",
        __import__("sqlalchemy.ext.asyncio", fromlist=["async_sessionmaker"]).async_sessionmaker(
            engine, expire_on_commit=False
        ),
    )

    updated = await provider_sync.set_provider_models_enabled(provider_id, enabled=False)

    assert updated == 2
    # 只取这两列：`Connection` 上的 `select(ORM 类)` 回来的是列元组，不是实体。
    async with engine.begin() as conn:
        result = await conn.execute(
            select(ProviderModel.enabled, ProviderModel.is_default).where(ProviderModel.provider_id == provider_id)
        )
        rows = result.all()
    assert [enabled for enabled, _ in rows] == [False, False]
    assert [is_default for _, is_default in rows] == [False, False], "停用后不该还有默认模型"


async def test_bulk_enable_turns_the_whole_catalog_on(engine, monkeypatch, user_id):
    """反向也要能一次打开：同步默认不启用之后，这是管理员唯一不逐个点的出口。"""
    from sqlalchemy import select

    from app.db.models.provider import ProviderModel
    from app.services.model_service import provider_sync

    provider_id = await _seed_provider(engine)
    monkeypatch.setattr(
        provider_sync,
        "async_session_maker",
        __import__("sqlalchemy.ext.asyncio", fromlist=["async_sessionmaker"]).async_sessionmaker(
            engine, expire_on_commit=False
        ),
    )
    await provider_sync.set_provider_models_enabled(provider_id, enabled=False)

    updated = await provider_sync.set_provider_models_enabled(provider_id, enabled=True)

    assert updated == 2
    async with engine.begin() as conn:
        result = await conn.execute(select(ProviderModel.enabled).where(ProviderModel.provider_id == provider_id))
        rows = result.all()
    assert [enabled for (enabled,) in rows] == [True, True]


# ---------------------------------------------------------------------
# 用量账本 / 管理审计 / 工具审计：写入 → 索引形状查询 → 汇总/过滤读回
# ---------------------------------------------------------------------
async def test_usage_ledger_writes_then_summarizes_on_real_postgres(engine, user_id):
    """账本三轮落库后按用户/按模型汇总必须在真库求和对账。

    真库才测得出的部分：`SUM`/`GROUP BY` 的窗口谓词（`user_id=? AND created_at IN [start,end)`）
    与分组键。假 session 只能回放预置结果行，测不出谓词写错时「别家用户/别窗口的行被算进来」。
    `prompt_tokens` 是计费口径（billed 之和）、`context_tokens` 不可累加，`get_month_spend`
    只加 prompt+completion——三者口径在真库行上对账才算数。
    """
    from datetime import datetime, timezone

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models.usage import UsageLedger
    from app.services.usage import TurnUsage
    from app.services.usage_ledger import (
        get_month_spend,
        record_turn_usage,
        summarize_admin_month,
        summarize_user_month,
    )

    factory = async_sessionmaker(engine, expire_on_commit=False)
    await record_turn_usage(
        user_id,
        "sess_it_usage",
        "it/model-a",
        TurnUsage(context_tokens=900, billed_prompt_tokens=1000, output_tokens=100, cache_read_tokens=80),
        session_factory=factory,
    )
    await record_turn_usage(
        user_id,
        "sess_it_usage",
        "it/model-a",
        TurnUsage(context_tokens=600, billed_prompt_tokens=500, output_tokens=50, cache_read_tokens=40),
        session_factory=factory,
    )
    await record_turn_usage(
        user_id,
        None,
        "it/model-b",
        TurnUsage(context_tokens=300, billed_prompt_tokens=200, output_tokens=20, cache_read_tokens=0),
        session_factory=factory,
    )

    # 宽窗口：只验谓词形状与求和，分月日历口径由 test_usage_ledger 的纯函数用例覆盖。
    start = datetime(2000, 1, 1, tzinfo=timezone.utc)
    end = datetime(2100, 1, 1, tzinfo=timezone.utc)
    async with factory() as session:
        summary = await summarize_user_month(session, user_id, start, end)
        spend = await get_month_spend(session, user_id, start, end)
        admin_summary = await summarize_admin_month(session, start, end)
        other_summary = await summarize_user_month(session, uuid.uuid4(), start, end)

    assert summary.totals.prompt_tokens == 1700  # billed 之和（1000+500+200），不是 context 之和
    assert summary.totals.completion_tokens == 170
    assert summary.totals.cache_read_tokens == 120
    assert summary.totals.turns == 3
    assert {row.model: row.turns for row in summary.by_model} == {"it/model-a": 2, "it/model-b": 1}
    assert spend == 1870, "月度已用 = prompt + completion，cache/context 不得重复计入"
    assert admin_summary.totals == summary.totals
    assert {row.user_id: row.turns for row in admin_summary.by_user} == {user_id: 3}
    assert other_summary.totals.turns == 0, "别人的窗口不得把本用户的行算进来"

    async with engine.begin() as conn:
        result = await conn.execute(
            select(UsageLedger.model, UsageLedger.prompt_tokens, UsageLedger.context_tokens)
            .where(UsageLedger.user_id == user_id)
            .order_by(UsageLedger.id)
        )
        rows = result.all()
    assert rows == [("it/model-a", 1000, 900), ("it/model-a", 500, 600), ("it/model-b", 200, 300)]


async def test_admin_audit_writes_then_filters_on_real_postgres(engine, user_id):
    """管理审计落库后按 action/actor 过滤 + 分页读回，字段名数组原样落库。

    真库才测得出的部分：`list_admin_audit` 的筛选在计数之前（`total` 是筛选后总数）、
    `(created_at DESC, id DESC)` 排序下分页不重不漏。`changed_fields` 只存字段名这条
    隐私契约在假 session 里只能看映射，在真库 JSONB 列上读回才算落库成立。
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.admin_audit import list_admin_audit, record_admin_audit

    factory = async_sessionmaker(engine, expire_on_commit=False)
    target_id = uuid.uuid4()
    await record_admin_audit(
        user_id,
        "it-admin@example.com",
        "provider.update",
        "provider",
        target_id,
        ["api_key", "base_url"],
        ip="203.0.113.9",
        session_factory=factory,
    )
    await record_admin_audit(
        user_id,
        "it-admin@example.com",
        "user.ban",
        "user",
        user_id,
        ["is_active"],
        session_factory=factory,
    )

    async with factory() as session:
        by_action, action_total = await list_admin_audit(session, action="provider.update")
        by_actor, actor_total = await list_admin_audit(session, actor_user_id=user_id)
        second_page, second_total = await list_admin_audit(session, actor_user_id=user_id, limit=1, offset=1)

    assert action_total == 1
    row = by_action[0]
    assert row.actor_user_id == user_id
    assert row.actor_email == "it-admin@example.com"
    assert row.target_type == "provider"
    assert row.target_id == str(target_id)
    assert list(row.changed_fields) == ["api_key", "base_url"]
    assert row.ip == "203.0.113.9"

    assert actor_total == 2
    assert [item.action for item in by_actor] == ["user.ban", "provider.update"], "最新在前（id 降序兜同时间戳）"
    assert second_total == 2
    assert [item.action for item in second_page] == ["provider.update"]


async def test_tool_audit_writes_then_filters_on_real_postgres(engine, user_id):
    """工具审计落库后按用户/工具/来源过滤读回，哈希列与 CHECK 约束在真库成立。

    用公开查询路径（管理端 `list_tool_audits` 处理函数）读回，与页面同形状；行里只有
    `args_hash`/`arg_keys`，参数原值不进任何列。服务层挡来源×结果组合之外，还要库层
    `ck_tool_audit_source_result` 真的存在——绕过服务层直插非法组合必须被 PG 拒绝。
    """
    from sqlalchemy import insert
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.api.tool_audit import list_tool_audits
    from app.db.models.tool_audit import ToolAudit
    from app.services.tool_audit import hash_tool_args, record_tool_audit

    factory = async_sessionmaker(engine, expire_on_commit=False)
    args = {"command": "SECRET-CMD", "path": "/tmp/it.txt"}
    await record_tool_audit(
        user_id,
        "sess_it_tool",
        "sandbox_exec",
        risk_level="safe_write",
        approval_source="preauthorized",
        args=args,
        result_status="success",
        duration_ms=42,
        session_factory=factory,
    )
    await record_tool_audit(
        user_id,
        "sess_it_tool",
        "tavily_search",
        approval_source="denied",
        args={"query": "hi"},
        result_status="denied",
        session_factory=factory,
    )

    async with factory() as session:
        all_page = await list_tool_audits(
            user_id=user_id,
            tool_name=None,
            approval_source=None,
            created_from=None,
            created_to=None,
            limit=50,
            offset=0,
            session=session,
        )
        by_tool = await list_tool_audits(
            user_id=user_id,
            tool_name="sandbox_exec",
            approval_source=None,
            created_from=None,
            created_to=None,
            limit=50,
            offset=0,
            session=session,
        )
        denied = await list_tool_audits(
            user_id=None,
            tool_name=None,
            approval_source="denied",
            created_from=None,
            created_to=None,
            limit=50,
            offset=0,
            session=session,
        )

    assert all_page.total == 2
    assert by_tool.total == 1
    row = by_tool.items[0]
    assert row.tool_name == "sandbox_exec"
    assert row.risk_level == "safe_write"
    assert row.approval_source == "preauthorized"
    assert row.result_status == "success"
    assert row.duration_ms == 42
    assert row.args_hash == hash_tool_args(args)
    assert row.arg_keys == ["command", "path"]
    assert "SECRET-CMD" not in row.args_hash and "/tmp/it.txt" not in str(row.arg_keys)
    assert denied.total == 1
    assert denied.items[0].tool_name == "tavily_search"
    assert denied.items[0].duration_ms is None, "denied 未执行，耗时应为 NULL"

    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                insert(ToolAudit).values(
                    user_id=user_id,
                    conversation_id=None,
                    tool_name="sandbox_exec",
                    risk_level=None,
                    approval_source="denied",
                    args_hash="x" * 64,
                    arg_keys=[],
                    result_status="success",
                    duration_ms=None,
                )
            )


async def test_deleting_a_user_cascades_ledgers_but_nulls_admin_audit_actor(engine, user_id):
    """删用户后 `usage_ledger`/`tool_audit` 级联消失、`admin_audit.actor` 置 NULL 但行留存。

    这是三张表唯一的行为差异：账本与工具审计是「这个用户的数据」，删人即删；管理审计是
    「对平台的留痕」，删人不能抹掉历史动作，靠 `actor_email` 快照仍可读。`ON DELETE` 写错
    任意一张，症状都是静默的（多删、漏删或删不掉），只能在真库删一次验。
    """
    from sqlalchemy import delete, func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models.audit import AdminAudit
    from app.db.models.tool_audit import ToolAudit
    from app.db.models.usage import UsageLedger
    from app.db.models.user import User
    from app.services.admin_audit import record_admin_audit
    from app.services.tool_audit import record_tool_audit
    from app.services.usage import TurnUsage
    from app.services.usage_ledger import record_turn_usage

    factory = async_sessionmaker(engine, expire_on_commit=False)
    await record_turn_usage(
        user_id,
        "sess_it_fk",
        "it/model-a",
        TurnUsage(context_tokens=10, billed_prompt_tokens=10, output_tokens=1, cache_read_tokens=0),
        session_factory=factory,
    )
    await record_tool_audit(
        user_id,
        "sess_it_fk",
        "tavily_search",
        approval_source="preauthorized",
        args={"query": "hi"},
        result_status="success",
        session_factory=factory,
    )
    await record_admin_audit(
        user_id, "it-admin@example.com", "user.ban", "user", user_id, ["is_active"], session_factory=factory
    )

    async with engine.begin() as conn:
        await conn.execute(delete(User).where(User.id == user_id))

    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(UsageLedger)) == 0, "账本应 CASCADE"
        assert await session.scalar(select(func.count()).select_from(ToolAudit)) == 0, "工具审计应 CASCADE"
        audits = (await session.scalars(select(AdminAudit))).all()

    assert len(audits) == 1, "管理审计行在 actor 被删后仍须留存"
    assert audits[0].actor_user_id is None, "admin_audit.actor 应 SET NULL"
    assert audits[0].actor_email == "it-admin@example.com", "邮箱快照仍可读"
    assert audits[0].action == "user.ban"


# ---------------------------------------------------------------------
# schema 路径：空库 init.sql + 迁移运行器 + schema guard（nightly 冒烟面）
# ---------------------------------------------------------------------
async def test_schema_migration_runner_on_empty_db_via_init_sql(engine, tmp_path, monkeypatch):
    """空库 → `verify_schema_at_head` 建基线（当前基线版本 + guard 通过）→ 临时探针迁移 → 版本推进 → 幂等重跑。

    基线版本不写死：从仓库生产迁移目录的最高序号导出（基线随真实迁移增长而变，写死会在
    下一份迁移落地后静默过期）。
    接法（不改运行器生产签名）：`verify_schema_at_head` 内部用模块级 `engine` 全局，这里把它
    monkeypatch 到测试引擎（仅本用例内）；迁移运行器本身已有测试缝——
    `_migration_manifest(dir)` 收目录参数、`_run_migrations(..., begin_transaction=...)` 收事务
    工厂，临时迁移目录直接传 `tmp_path` 建的目录即可，无需新增生产参数。探针迁移用不幂等的
    `ADD COLUMN`（无 IF NOT EXISTS）：重跑时运行器须靠锁内重读版本跳过实语句而报错。
    """
    from sqlalchemy import text

    import app.db  # noqa: F401 - 导入即把全部模型注册到 Base.metadata（guard 比对面）
    from app.db import schema as schema_mod
    from app.db.base import Base

    monkeypatch.setattr(schema_mod, "engine", engine)
    monkeypatch.setattr(schema_mod.settings, "database_apply_schema", True)

    # 当前生产基线 = 生产迁移目录最高序号（与 init.sql 写入的 schema_version 对齐，运行器的
    # 对齐校验保证了这一点）；探针迁移编号顺延在其后，与基线推进无关紧要。
    from pathlib import Path

    prod_dir = Path(schema_mod.__file__).resolve().parents[2] / "sql" / "migrations"
    baseline = max(item.version for item in schema_mod._migration_manifest(prod_dir))
    probe_version = baseline + 1

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    try:
        # 项目自身启动路径：init.sql 建表 + 生产迁移目录（至基线版）+ 逐列/键/索引 guard。
        await schema_mod.verify_schema_at_head()

        async with engine.begin() as conn:
            version = await conn.scalar(text("SELECT value FROM app_setting WHERE key = 'schema_version'"))
        assert version == str(baseline), "空库经 init.sql 应置当前基线版本"

        migrations_dir = tmp_path / "migrations"
        migrations_dir.mkdir()
        (migrations_dir / f"{baseline:03d}_baseline.sql").write_text(
            "-- 基线：测试目录内的空转起点。\n", encoding="utf-8"
        )
        (migrations_dir / f"{probe_version:03d}_it_probe.sql").write_text(
            "ALTER TABLE usage_ledger ADD COLUMN it_probe TEXT;\n", encoding="utf-8"
        )
        manifest = schema_mod._migration_manifest(migrations_dir)
        assert [(item.version, item.name) for item in manifest] == [
            (baseline, f"{baseline:03d}_baseline.sql"),
            (probe_version, f"{probe_version:03d}_it_probe.sql"),
        ]

        assert await schema_mod._run_migrations(manifest, baseline, begin_transaction=engine.begin) == probe_version

        async with engine.begin() as conn:
            column_count = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'usage_ledger' AND column_name = 'it_probe'"
                )
            )
            version = await conn.scalar(text("SELECT value FROM app_setting WHERE key = 'schema_version'"))
        assert column_count == 1, "探针迁移应加列恰一次"
        assert version == str(probe_version), "应用探针迁移后 schema_version 应推进"

        # 幂等重跑：带基线版本进来靠锁内重读跳过；带当前版本进来靠外层过滤跳过。都不报错、不重复加列。
        assert await schema_mod._run_migrations(manifest, baseline, begin_transaction=engine.begin) == probe_version
        assert (
            await schema_mod._run_migrations(manifest, probe_version, begin_transaction=engine.begin) == probe_version
        )

        async with engine.begin() as conn:
            column_count = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'usage_ledger' AND column_name = 'it_probe'"
                )
            )
        assert column_count == 1, "重跑不得重复执行探针迁移"
    finally:
        # 探针列删掉，后续用例（若有）仍看到与模型一致的表形状；行由 autouse 清理负责。
        try:
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE usage_ledger DROP COLUMN IF EXISTS it_probe"))
        except Exception:  # noqa: BLE001 - 清理失败由后续用例的清表/重建暴露，不在此吞掉原始断言失败
            pass
