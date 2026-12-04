"""跨设备同步里**不碰数据库**的那部分行为锁（`app/services/sync_service.py`）。

这一层的错误方式是**静默丢数据**：客户端以为推上去了、或者以为游标已经追平，
于是某条消息在两台设备上永远对不上。

同步的核心语义（幂等 upsert、版本发号、墓碑、配额、分页）全都写在 SQL 表达式里
（`INSERT ... ON CONFLICT DO UPDATE ... RETURNING` 的行锁语义是发号器的核心），
没有可替换的仓储缝：那些用例必须有真 Postgres，已随「零基础设施」改造移除。

这里留下的是不依赖数据库就能验的部分，每一条都仍然有意义：

1. 游标是**不透明**的：格式不认识就报错，不能悄悄当成 0（客户端会拿它当位置）；
2. 行数上限在**任何写库之前**就拒绝——超限是请求级错误，不是逐行拒绝；
3. 唤醒走**端口**：注入的 notifier 可被替换、可被丢弃（多 worker 实现的前提），且
   同一用户的多个等待方互不吞唤醒；
4. 路由层的**认证闸门**：没登录的 push/pull 一律 401；
5. push 的串行化是**按用户**的数据库锁，不是全进程单锁（否则一个人推大 batch 会
   让全站排队）；
6. 拒绝与游标失效都有**指标**：这两类故障此前在服务端完全不可见；
7. 发号是**按块**的（`_VersionBlocks` / `_SeqBlocks`）：200 行的批次只发生常数次往返，
   而这正是 advisory lock（`lock_timeout=3s`）能被及时释放的前提；
8. 墓碑的**回收判据**只认服务端时刻：客户端可控的 `created_at` 影响不到它，
   否则填一个 1970 就能让刚写下的墓碑立刻被清掉、删除信号永久丢失。

墓碑回收那几条用替身 session（把 `async_session_maker` 换掉）验语句形状：真库才会暴露的
是「CTE 能不能跑」，而这里要锁的是「删的是哪一批行、记的是哪个版本」。
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.db import maintenance
from app.schemas.sync import ConversationIn, MessageIn, PushRequest, RejectedRow
from app.services import sync_notifier, sync_service
from app.services.metrics import metrics


def conversation(session_id: str, **overrides) -> ConversationIn:
    now = int(time.time() * 1000)
    payload = {
        "id": session_id,
        "title": "标题",
        "model": "auto/x",
        "reasoning_effort": "medium",
        "is_pinned": False,
        "deleted": False,
        "client_rev": 0,
        "created_at": now,
        "updated_at": now,
        **overrides,
    }
    return ConversationIn(**payload)


def message(message_id: str, session_id: str, **overrides) -> MessageIn:
    payload = {
        "id": message_id,
        "conversation_id": session_id,
        "role": "user",
        "payload": {"content": "你好"},
        "client_rev": 0,
        "created_at": int(time.time() * 1000),
        **overrides,
    }
    return MessageIn(**payload)


# ---------------------------------------------------------------------
# 游标：不透明，解析失败必须报错
# ---------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["", None, "v9:1", "123", "v1:abc", "v1:-1"])
def test_malformed_cursor_is_rejected(raw):
    if raw in ("", None):
        assert sync_service.parse_cursor(raw) == 0
        return
    with pytest.raises(sync_service.InvalidCursor):
        sync_service.parse_cursor(raw)


def test_cursor_round_trips_through_the_opaque_encoding():
    """游标是给客户端原样回传的不透明串：编解码必须互逆。"""
    assert sync_service.parse_cursor(sync_service.encode_cursor(42)) == 42
    assert sync_service.encode_cursor(42) != "42"


# ---------------------------------------------------------------------
# 限额：超限在写库之前拒绝
# ---------------------------------------------------------------------


async def test_too_many_rows_is_a_request_error(monkeypatch):
    """单次推送行数超限 → 整次请求失败，客户端按 `SYNC_PUSH_MAX_ROWS` 分批。

    这条不需要数据库：行数判断发生在任何会话打开之前，所以它是「请求级错误」而不是
    「逐行拒绝」——两种语义在客户端的处理方式完全不同，不能混。
    """
    monkeypatch.setattr(settings, "sync_push_max_rows", 2)
    with pytest.raises(sync_service.TooManyRows):
        await sync_service.push(
            uuid.uuid4(),
            PushRequest(
                conversations=[conversation("sess_a")],
                messages=[message("msg_1", "sess_a"), message("msg_2", "sess_a")],
            ),
        )


# ---------------------------------------------------------------------
# 唤醒端口：可注入、可丢弃
# ---------------------------------------------------------------------


def test_reset_notifier_puts_a_fresh_single_process_notifier_back():
    """旧入口仍管用：注入的 notifier 被丢掉，下次取到的是全新的单进程实现。"""
    injected = sync_notifier.InMemoryNotifier()
    sync_notifier.set_notifier_for_tests(injected)

    sync_service.reset_notifier()

    assert sync_notifier.get_notifier() is not injected


#: 等待方拿到唤醒后应远早于 `wait()` 的上限返回；被吞掉时必然等到满额。
_WAIT_BUDGET = 1.0
_EARLY_RETURN = _WAIT_BUDGET / 2


async def _wait_elapsed(subscription: sync_notifier.ChangeSubscription) -> float:
    started = time.monotonic()
    await subscription.wait(_WAIT_BUDGET)
    return time.monotonic() - started


async def test_late_subscriber_does_not_swallow_an_earlier_wake():
    """P2 回归：同一用户的多个等待方共享一个 `Event` 时，后进入者会吞掉先进入者的唤醒。

    旧实现 `subscribe()` 一进来就 `event.clear()`。设备 A 已经注册好、还没 `wait()` 时，设备 B
    的新长轮询进来 clear 一次，把这期间到达的 `notify` 抹掉：A 白等一个 25s 周期（数据不丢，
    但「毫秒级唤醒」退化成「每轮都靠超时」）。
    """
    notifier = sync_notifier.InMemoryNotifier()
    user_id = uuid.uuid4()

    async with notifier.subscribe(user_id) as first:
        notifier.notify(user_id)
        # 第二个等待方此时才进来：它不能影响第一个已经收到的唤醒
        async with notifier.subscribe(user_id) as second:
            assert await _wait_elapsed(first) < _EARLY_RETURN
            # 之后的唤醒照常送到第二个等待方
            notifier.notify(user_id)
            assert await _wait_elapsed(second) < _EARLY_RETURN


async def test_one_notify_wakes_every_waiter_of_the_user():
    """一次写入要把该用户所有挂着的长轮询都唤醒，而不是只叫醒一个。"""
    notifier = sync_notifier.InMemoryNotifier()
    user_id = uuid.uuid4()

    async with notifier.subscribe(user_id) as first, notifier.subscribe(user_id) as second:
        notifier.notify(user_id)

        assert await _wait_elapsed(first) < _EARLY_RETURN
        assert await _wait_elapsed(second) < _EARLY_RETURN


# ---------------------------------------------------------------------
# push 的串行化：按用户，不是全进程
# ---------------------------------------------------------------------


class _RecordingSession:
    """只记下 `execute` 的语句与参数：不需要真数据库就能验「锁是按 user_id 取的」。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, statement, parameters=None):  # noqa: ANN001
        self.calls.append((str(statement), parameters))
        return None


async def test_push_lock_is_keyed_by_user_id():
    """锁必须按 user_id 取：之前那把无 key 的模块级 `asyncio.Lock` 会让任一用户的 200 行
    大 batch 期间全站 push 排队，而它保护的配额本来就是 per-user 的。

    `pg_advisory_xact_lock` 还是**跨进程**的（多 worker 也生效），且在事务结束时自动释放。
    """
    user_id = uuid.uuid4()
    session = _RecordingSession()

    await sync_service._lock_user(session, user_id)  # noqa: SLF001

    assert len(session.calls) == 1
    statement, parameters = session.calls[0]
    assert "pg_advisory_xact_lock" in statement
    assert "hashtext(:user_id)" in statement
    assert parameters == {"user_id": str(user_id)}


def test_push_has_no_process_wide_lock_any_more():
    """回归锁：再往这里加一把全局 `asyncio.Lock`，就得先解释清楚它的 key 是什么。"""
    assert not hasattr(sync_service, "_get_push_lock")


# ---------------------------------------------------------------------
# 拒绝与游标失效的指标
# ---------------------------------------------------------------------


def test_push_rejections_are_counted_by_reason():
    """拒绝原因是有限枚举，可以安全当标签：没有它，`stale` 风暴只有用户报障才看得见。"""
    rejections = [
        RejectedRow(kind="conversation", id="sess_a", reason="stale"),
        RejectedRow(kind="conversation", id="sess_b", reason="stale"),
        RejectedRow(kind="message", id="msg_1", reason="too_large"),
    ]
    stale_before = metrics.counter_value(sync_service.SYNC_PUSH_REJECTED_TOTAL, reason="stale")
    large_before = metrics.counter_value(sync_service.SYNC_PUSH_REJECTED_TOTAL, reason="too_large")

    sync_service._record_rejections(rejections)  # noqa: SLF001

    assert metrics.counter_value(sync_service.SYNC_PUSH_REJECTED_TOTAL, reason="stale") == stale_before + 2
    assert metrics.counter_value(sync_service.SYNC_PUSH_REJECTED_TOTAL, reason="too_large") == large_before + 1


async def test_stale_cursor_is_reported_as_410_and_counted(monkeypatch):
    """410 是客户端「丢游标重拉」的唯一入口，也是服务端唯一能观测到游标失效的地方。"""
    from fastapi import HTTPException

    from app.api import sync as sync_api

    async def _stale(*_args, **_kwargs):
        raise sync_service.StaleCursor("游标 5 超出服务端当前版本 3")

    monkeypatch.setattr(sync_service, "pull", _stale)
    before = metrics.counter_value(sync_service.SYNC_CURSOR_STALE_TOTAL)

    with pytest.raises(HTTPException) as raised:
        await sync_api.pull(cursor="v1:5", limit=None, timeout=0, user=SimpleNamespace(id=uuid.uuid4()))

    assert raised.value.status_code == 410
    assert metrics.counter_value(sync_service.SYNC_CURSOR_STALE_TOTAL) == before + 1


# ---------------------------------------------------------------------
# 发号：按块分配（一次往返拿一段号）
# ---------------------------------------------------------------------


def _compiled(statement) -> str:  # noqa: ANN001
    return str(statement.compile(dialect=postgresql.dialect()))


def _only_int(statement) -> int:  # noqa: ANN001
    """发号语句里那个「这一段有几个号」的整数字面量。"""
    params = statement.compile(dialect=postgresql.dialect()).params
    values = {value for value in params.values() if isinstance(value, int)}
    assert len(values) == 1, f"发号语句里应恰好有一个整数增量，实际 {values}"
    return values.pop()


class _IssuingSession:
    """替身 session：模拟 PG 的「一次 +N 并返回新值」，同时数出一共发了几次号。

    行为与真库的 `INSERT ... ON CONFLICT DO UPDATE SET version = version + N RETURNING version`
    一致——每条语句把计数器推进 N、返回推进后的值，块就是 `[high-N+1, high]`。有了它，
    「200 行只发常数次号」这条不用真库也能验。
    """

    def __init__(self, start: int = 0) -> None:
        self.value = start
        self.queries = 0

    async def execute(self, statement, parameters=None):  # noqa: ANN001, ANN201
        self.queries += 1
        self.value += _only_int(statement)
        high = self.value
        return SimpleNamespace(scalar_one=lambda: high, scalar_one_or_none=lambda: high)


async def test_version_blocks_issue_a_200_row_batch_with_a_constant_number_of_queries():
    """200 行批次只发 4 次号（⌈200/64⌉），而不是 200 次。

    这就是缺陷本身：逐行发号时 200 行 ≈ 600 次往返，而整段代码都持着该用户的 advisory lock
    （连接层 `lock_timeout=3s`）——同账号的第二台设备等锁一超时就是 500。
    """
    session = _IssuingSession()
    versions = sync_service._VersionBlocks(session, uuid.uuid4())  # noqa: SLF001

    issued = [await versions.take() for _ in range(200)]

    assert session.queries == -(-200 // sync_service._ISSUE_BLOCK) == 4  # noqa: SLF001
    assert len(issued) == 200


async def test_version_blocks_stay_strictly_increasing_and_unique():
    """块分配不能破坏发号语义：分配出去的值必须唯一且严格递增（游标就建在这上面）。"""
    session = _IssuingSession()
    versions = sync_service._VersionBlocks(session, uuid.uuid4())  # noqa: SLF001

    issued = [await versions.take() for _ in range(300)]

    assert issued == sorted(issued)
    assert len(set(issued)) == len(issued)
    # 起点是 1：版本 0 永远表示「什么都没有」，与 `parse_cursor(None) == 0` 对齐。
    assert issued[0] == 1


class _SeqSession:
    """替身 session：每个会话各自的 `seq_counter` 自增，并记下发号往返次数。"""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.queries = 0

    async def execute(self, statement, parameters=None):  # noqa: ANN001, ANN201
        params = statement.compile(dialect=postgresql.dialect()).params
        conversation_id = next(value for value in params.values() if isinstance(value, str))
        self.queries += 1
        self.counters[conversation_id] = self.counters.get(conversation_id, 0) + _only_int(statement)
        high = self.counters[conversation_id]
        return SimpleNamespace(scalar_one_or_none=lambda: high)


async def test_seq_blocks_are_unique_and_increasing_per_conversation():
    """`seq` 是跨设备排序的唯一依据：同会话内必须唯一且递增，跨会话互不影响。"""
    session = _SeqSession()
    seqs = sync_service._SeqBlocks(session)  # noqa: SLF001

    a = [await seqs.take("sess_a", want=5) for _ in range(5)]
    b = [await seqs.take("sess_b", want=3) for _ in range(3)]

    assert a == [1, 2, 3, 4, 5]
    assert b == [1, 2, 3]


async def test_seq_blocks_do_not_over_allocate_because_the_counter_is_also_the_quota_base():
    """块大小跟着「本批还剩几条」走，不多占号。

    `seq_counter` 不只是发号器，它同时是「这个会话已有多少条消息」的配额基数。恒取 64 的话，
    一条一条 push 的会话每轮白占 63 个号，会在 5000 条上限的 1/64 处就报 `quota_exceeded`。
    """
    session = _SeqSession()
    seqs = sync_service._SeqBlocks(session)  # noqa: SLF001

    assert await seqs.take("sess_a", want=1) == 1
    assert session.counters["sess_a"] == 1
    assert session.queries == 1


async def test_seq_blocks_issue_a_long_conversation_in_a_constant_number_of_queries():
    """200 条新消息落在同一个会话里：⌈200/64⌉ = 4 次发号，而不是 200 次。"""
    session = _SeqSession()
    seqs = sync_service._SeqBlocks(session)  # noqa: SLF001

    issued = [await seqs.take("sess_a", want=200 - taken) for taken in range(200)]

    assert session.queries == 4
    assert issued == list(range(1, 201))


# ---------------------------------------------------------------------
# 墓碑：服务端时刻 + 回收 + 游标失效
# ---------------------------------------------------------------------


def test_tombstone_clock_comes_from_the_server_not_from_the_client():
    """客户端可控的旧 `created_at` 不能让新墓碑立刻满足回收条件。

    墓碑时刻只能由服务端 `now()` 写：客户端的 `created_at/updated_at` 是可填的，填 1970 就能让
    一条刚写下的墓碑立刻过期被回收，删除信号对其它设备永久丢失（删掉的会话在别的设备上复活）。
    """
    row = conversation("sess_a", deleted=True, created_at=0, updated_at=0)
    statement = sync_service._conversation_upsert(uuid.uuid4(), row, 7)  # noqa: SLF001
    sql = _compiled(statement)

    # 插入即墓碑：取服务端 now()。
    assert "tombstoned_at" in sql
    assert "now()" in sql
    # 冲突分支只在 deleted false→true 时写 now()；已是墓碑则保留原值（重复推送不能续期）。
    assert "tombstoned_at = CASE WHEN (conversation.deleted IS false) THEN now()" in sql
    assert "ELSE coalesce(conversation.tombstoned_at, now()) END" in sql
    # 客户端时间戳照样只是两列展示值，不参与墓碑时刻。
    assert statement.compile(dialect=postgresql.dialect()).params["created_at"] == 0


def test_live_conversation_is_never_stamped_as_a_tombstone():
    """没删的会话不许带墓碑时刻：带上了就会被回收逻辑当成一条墓碑。"""
    row = conversation("sess_a", deleted=False, created_at=0, updated_at=0)

    sql = _compiled(sync_service._conversation_upsert(uuid.uuid4(), row, 7))  # noqa: SLF001

    assert "then now()" not in sql.lower()
    assert "tombstoned_at = CASE" not in sql


class _PurgeSession:
    """替身 session：记下回收语句与参数，返回预设的删除条数。"""

    def __init__(self, purged_rows: int = 0, users: int = 0) -> None:
        self.purged_rows = purged_rows
        self.users = users
        self.statements: list[str] = []
        self.parameters: list[dict | None] = []
        self.committed = False

    async def execute(self, statement, parameters=None):  # noqa: ANN001, ANN201
        self.statements.append(str(statement))
        self.parameters.append(parameters)
        return SimpleNamespace(one=lambda: (self.purged_rows, self.users))

    async def commit(self) -> None:
        self.committed = True

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *_exc) -> bool:  # noqa: ANN002
        return False


def _patch_session(monkeypatch, session: _PurgeSession) -> None:  # noqa: ANN001
    monkeypatch.setattr(maintenance, "async_session_maker", lambda: session)


async def test_cleanup_purges_only_tombstones_older_than_the_retention_window(monkeypatch):
    """超过保留期的墓碑被删，未超过的留着。

    判据只能是 `tombstoned_at`（服务端 now()）与保留期 cutoff 的比较——SQL 里出现客户端的
    `created_at / updated_at` 就说明有人把「客户端可控的时间」当成了回收依据。
    """
    session = _PurgeSession(purged_rows=3, users=2)
    _patch_session(monkeypatch, session)
    now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    purged = await maintenance.cleanup_sync_tombstones(30, now=now)

    assert purged == 3
    assert session.committed
    (sql,) = session.statements
    assert "DELETE FROM conversation" in sql
    assert "deleted AND tombstoned_at IS NOT NULL AND tombstoned_at <" in sql
    assert "created_at" not in sql
    assert "updated_at" not in sql
    # 保留期裁剪出来的 cutoff 就是「现在 - 30 天」。
    assert session.parameters[0] == {"cutoff": now - timedelta(days=30)}


async def test_cleanup_advances_purged_before_to_the_highest_purged_version(monkeypatch):
    """`purged_before` 要取「被清掉的墓碑里最大的 version」，且只增不减。

    `GREATEST(现有, 新值)` 而不是直接赋值：两轮/两进程回收并发时，小的那个不能把大的覆盖回去
    ——回退会让「游标已经落后于被回收的墓碑」这件事重新变得不可见，客户端就再也不全量重拉了。
    """
    session = _PurgeSession(purged_rows=5, users=1)
    _patch_session(monkeypatch, session)

    await maintenance.cleanup_sync_tombstones(7)

    (sql,) = session.statements
    assert "RETURNING user_id, version" in sql
    assert "max(version)" in sql
    assert "ON CONFLICT (user_id) DO UPDATE" in sql
    assert "purged_before = GREATEST(sync_counter.purged_before, EXCLUDED.purged_before)" in sql


async def test_cleanup_is_disabled_when_retention_is_zero(monkeypatch):
    """`retention_days=0` = 永不回收：一条语句都不发（0 是合法配置，不是错误）。"""
    session = _PurgeSession(purged_rows=99)
    _patch_session(monkeypatch, session)

    assert await maintenance.cleanup_sync_tombstones(0) == 0
    assert session.statements == []


async def test_cleanup_of_a_fresh_tombstone_with_an_old_client_timestamp_deletes_nothing(monkeypatch):
    """墓碑刚写下（服务端 now()）而客户端把时间戳填成 1970：这一轮不许删它。

    这条锁的是「回收判据取哪一列」。SQL 只引用 `tombstoned_at`，所以客户端填什么都影响不到它；
    一旦有人把条件改成 `created_at < cutoff`，1970 的墓碑会在下一次回收就被清掉，
    其它设备从此再也收不到那条删除。
    """
    session = _PurgeSession(purged_rows=0)
    _patch_session(monkeypatch, session)
    now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    row = conversation("sess_a", deleted=True, created_at=0, updated_at=0)
    upsert_sql = _compiled(sync_service._conversation_upsert(uuid.uuid4(), row, 1))  # noqa: SLF001

    purged = await maintenance.cleanup_sync_tombstones(30, now=now)

    assert purged == 0
    (sql,) = session.statements
    # 客户端时间戳（0）从不出现在回收条件里；墓碑时刻是服务端 now()，与 cutoff 无关。
    assert "created_at" not in sql
    assert "now()" in upsert_sql


class _CounterStateSession:
    """替身 session：回答 `pull` 开头那次 (head, purged_before) 查询，其余查询返回空结果。"""

    def __init__(self, head: int, purged_before: int) -> None:
        self.head = head
        self.purged_before = purged_before

    async def execute(self, statement):  # noqa: ANN001, ANN201
        if "sync_counter" in str(statement):
            return SimpleNamespace(one_or_none=lambda: (self.head, self.purged_before))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *_exc) -> bool:  # noqa: ANN002
        return False


def _patch_counter_state(monkeypatch, head: int, purged_before: int) -> None:  # noqa: ANN001
    monkeypatch.setattr(sync_service, "async_session_maker", lambda: _CounterStateSession(head, purged_before))


async def test_cursor_behind_a_purged_tombstone_is_reported_as_stale(monkeypatch):
    """游标早于「被回收的墓碑版本」→ 410 → 客户端全量重拉。

    被回收的删除信号再也不会出现在任何增量结果里：不报 410 的话，那台设备会**永远**留着一条
    服务端已经删掉的会话，没有任何后续 pull 能纠正它。
    """
    _patch_counter_state(monkeypatch, head=100, purged_before=10)

    with pytest.raises(sync_service.StaleCursor):
        await sync_service.pull(uuid.uuid4(), since=5)


async def test_cursor_at_or_past_the_purge_mark_still_pulls(monkeypatch):
    """游标正好等于（或晚于）回收标记时不算失效：它没有漏掉任何删除信号。"""
    _patch_counter_state(monkeypatch, head=100, purged_before=10)

    page = await sync_service.pull(uuid.uuid4(), since=10)

    assert sync_service.parse_cursor(page.cursor) == 100


async def test_full_resync_from_zero_is_never_reported_as_stale(monkeypatch):
    """`since=0`（第一次同步或被 410 之后的全量重拉）永远不能报失效。

    对它报 410 会让客户端在「410 → 丢游标全量拉 → 又是 410」之间原地打转（前端 cursor-reset
    只给 3 次机会就停下来报错），而它拉到的正是回收之后的当前全量，已经是它想要的答案。
    """
    _patch_counter_state(monkeypatch, head=100, purged_before=42)

    page = await sync_service.pull(uuid.uuid4(), since=0)

    assert sync_service.parse_cursor(page.cursor) == 100


async def test_tombstone_sweeper_keeps_running_after_a_failed_round(monkeypatch):
    """单轮回收失败只记日志，循环不退出：否则一次数据库抖动就会永久关掉回收。"""
    stop = asyncio.Event()
    rounds: list[int] = []

    async def _always_fails(retention_days: int) -> int:
        rounds.append(retention_days)
        if len(rounds) == 3:
            stop.set()
        raise RuntimeError("数据库被锁")

    monkeypatch.setattr(maintenance, "cleanup_sync_tombstones", _always_fails)

    await asyncio.wait_for(
        maintenance.run_tombstone_sweeper(stop, retention_days=30, interval_seconds=0.01),
        timeout=5,
    )

    assert rounds == [30, 30, 30]


async def test_tombstone_sweeper_is_not_started_when_disabled(monkeypatch):
    """保留期 0（永不回收）或间隔 0（只在启动时跑一次）时不该起后台循环。"""
    calls: list[int] = []

    async def _record(retention_days: int) -> int:
        calls.append(retention_days)
        return 0

    monkeypatch.setattr(maintenance, "cleanup_sync_tombstones", _record)

    await maintenance.run_tombstone_sweeper(asyncio.Event(), retention_days=0, interval_seconds=3600)
    await maintenance.run_tombstone_sweeper(asyncio.Event(), retention_days=30, interval_seconds=0)

    assert calls == []


# ---------------------------------------------------------------------
# 路由层：认证闸门（这条是「忘了挂依赖」的回归锁）
# ---------------------------------------------------------------------


async def test_sync_endpoints_require_login():
    import httpx

    from app.server import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/sync/pull")).status_code == 401
        assert (await client.post("/api/sync/push", json={"conversations": [], "messages": []})).status_code == 401
