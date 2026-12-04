"""**只能靠真 Postgres 验**的写路径：同步引擎与模型目录开关。需要库，默认跳过。

`tests/test_sync.py` 覆盖的是「不碰数据库」的那部分（游标不透明、行数上限、唤醒端口、
认证闸门、锁的粒度、指标）。剩下的才是真正危险的一半：幂等 upsert、版本发号、墓碑、
配额、分页游标——这些语义全写在 SQL 表达式里（`ON CONFLICT ... WHERE`、`RETURNING`、
`pg_advisory_xact_lock`），没有可替换的仓储缝，用替身测等于测替身。

而那些分支**错了不报错**：不抛异常、不返 5xx，只表现为「两台设备对不上」或「删掉的会话
又回来了」。这是全仓唯一一处「故障静默」的写路径，所以这里宁可要一条带真库的用例。

同一份文件里还有模型目录的批量开关：`is_default` 与 `enabled` 的一致性只能靠行级语义验。

跑法：

```bash
docker run --rm -d --name sync-it -e POSTGRES_PASSWORD=it -p 55432:5432 postgres:17-alpine
SYNC_IT_DATABASE_URL=postgresql+asyncpg://postgres:it@127.0.0.1:55432/postgres \\
  uv run pytest tests/test_sync_integration.py -q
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

    from app.db.models.provider import AppSetting, ModelProvider, ProviderModel
    from app.db.models.sync import Conversation, Message, SyncCounter
    from app.db.models.user import AccessToken, User

    async with engine.begin() as conn:
        # 顺序按外键依赖：消息 → 会话 → 计数 → 模型 → 提供商 → 设置 → 会话 token → 用户
        for table in (
            Message,
            Conversation,
            SyncCounter,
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
