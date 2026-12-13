"""跨设备同步的服务层：服务端权威日志 + 服务端版本号。

顺序由服务端定：`seq` 插入时赋值、之后不变，客户端 `created_at` 只用于展示。写入与发号必须
同事务，否则会出现「版本前进、行还没写」的空洞并永久丢数据；游标只在两路都拉完时前进。
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import case, delete, func, select, text, update

# PostgreSQL 方言的 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`。必须用它的 insert：
# 通用 insert 在 PG 上编译期就抛 AttributeError（OnConflictDoUpdate 没有 constraint_target）。
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import Conversation, Message, SyncCounter, async_session_maker
from app.schemas.sync import (
    CURSOR_PREFIX,
    ConversationIn,
    ConversationOut,
    MessageIn,
    MessageOut,
    PullResult,
    PushAccepted,
    PushRequest,
    PushResult,
    RejectedRow,
    RejectReason,
)
from app.services import sync_notifier
from app.services.metrics import metrics

logger = logging.getLogger(__name__)

#: `WHERE id IN (...)` 的单批大小。PG 绑定参数上限 65535，留足余量。
_IN_CHUNK = 400

#: 块分配器的块大小（版本号与顺序号共用）。
#:
#: 64 是「发号往返次数」与「留下的空洞大小」的折中：push 改成块分配之前，每行要发两到三个号
#: （版本 + seq），200 行的批次 ≈ 600 次往返，而**整个过程都持着该用户的 advisory lock**
#: （连接层 `lock_timeout=3s`）——同账号的第二台设备等锁超过 3s 就直接 500。按 64 取块后往返
#: 次数降到 O(行数/64)（200 行 ≤ 4 次），持锁时间随之掉一个数量级。
#:
#: 块里没用完的号留成空洞，**无害**：`pull` 在一路没有更多行时把游标直接推到头
#: （`sync_counter.version`），根本不会停在空洞上；而「版本严格递增」只要求分配出去的值唯一，
#: 不要求连续。空洞的代价只是版本号看起来跳了几格。
_ISSUE_BLOCK = 64

# 同步路径的指标名。指标注册表在 `app/services/metrics.py`，但同步的名字只有这一层用，
# 放在这里才好连同「什么时候加一、为什么值得记」一起读。
#: 游标失效（410）：客户端接下来要全量重拉。
SYNC_CURSOR_STALE_TOTAL = "sync_cursor_stale_total"
#: 逐行拒绝次数。标签 `reason` 是 `RejectReason` 的有限枚举，基数安全。
SYNC_PUSH_REJECTED_TOTAL = "sync_push_rejected_total"
#: 拉取返回的行数。标签 `kind`（conversation / message）。
SYNC_PULL_ROWS_TOTAL = "sync_pull_rows_total"


class SyncError(Exception):
    """同步失败的基类；HTTP 层只负责把它映射成状态码与文案。"""


class InvalidCursor(SyncError):
    """游标格式不认识（客户端 bug 或协议升级）。"""


class StaleCursor(SyncError):
    """游标指向当前数据之外（服务端回滚 / 旧库恢复）。客户端应重新全量同步。"""


class TooManyRows(SyncError):
    """单次 push 行数超限。客户端按 `SYNC_PUSH_MAX_ROWS` 分批。"""


# ---------------------------------------------------------------------
# 游标
# ---------------------------------------------------------------------


def encode_cursor(version: int) -> str:
    """编码成不透明字符串。客户端不许解析，服务端可随时换格式。"""
    return f"{CURSOR_PREFIX}:{version}"


def parse_cursor(raw: str | None) -> int:
    """解析游标；缺省（首次同步）表示从头开始。"""
    if raw is None or not raw.strip():
        return 0
    prefix, separator, value = raw.strip().partition(":")
    if not separator or prefix != CURSOR_PREFIX:
        raise InvalidCursor(f"无法识别的同步游标：{raw!r}")
    try:
        version = int(value)
    except ValueError as exc:
        raise InvalidCursor(f"无法识别的同步游标：{raw!r}") from exc
    if version < 0:
        raise InvalidCursor(f"同步游标不能为负：{raw!r}")
    return version


# ---------------------------------------------------------------------
# 长轮询唤醒
# ---------------------------------------------------------------------

# 唤醒能力走端口：单进程假设只留在 `sync_notifier.InMemoryNotifier` 里，这里只认协议。


def notify_change(user_id: uuid.UUID) -> None:
    """必须在提交之后调用：提交前唤醒会让等待方读到旧版本号，白等一轮。"""
    sync_notifier.get_notifier().notify(user_id)


def reset_notifier() -> None:
    """丢掉当前唤醒表，换回全新的单进程实现（测试与进程关闭用的旧入口）。"""
    sync_notifier.set_notifier_for_tests(None)


async def wait_for_change(user_id: uuid.UUID, since: int, timeout: float) -> None:
    """挂住 `timeout` 秒，直到该用户有新的同步版本或超时。

    必须先订阅（实现里 clear）再查版本号：反过来的话，落在「查完」与「开始等」之间的写入会丢掉唤醒。
    """
    if timeout <= 0:
        return
    async with sync_notifier.get_notifier().subscribe(user_id) as subscription:
        async with async_session_maker() as session:
            if await _head_version(session, user_id) > since:
                return
        await subscription.wait(timeout)


# ---------------------------------------------------------------------
# 版本号
# ---------------------------------------------------------------------


async def _counter_state(session: AsyncSession, user_id: uuid.UUID) -> tuple[int, int]:
    """一次取出该用户的 (当前版本 head, 已回收墓碑的最大版本 purged_before)。

    两列必须一起读：`pull` 要用它们同时判断「游标跑到头之前了」与「游标落在被回收的墓碑之后」，
    分两次查会读到一个不存在的中间状态（头已前进、回收值还没跟上）。
    """
    row = (
        await session.execute(
            select(SyncCounter.version, SyncCounter.purged_before).where(SyncCounter.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        # 从没 push 过的用户：两个值都是 0（语义就是「没有版本、没回收过任何墓碑」）。
        return 0, 0
    return int(row[0] or 0), int(row[1] or 0)


class _VersionBlocks:
    """按块向 `sync_counter` 要版本号，push 的循环里从本地块取（每次取号不再往返）。

    与单发语义等价：分配出去的值唯一且严格递增，且仍与业务写入同事务
    （回滚时整块一起回滚）。区别只是「提前一次要 64 个」——被浪费的号留成空洞，无害。
    """

    __slots__ = ("_session", "_user_id", "_next", "_end")

    def __init__(self, session: AsyncSession, user_id: uuid.UUID) -> None:
        self._session = session
        self._user_id = user_id
        self._next = 1
        self._end = 0

    async def take(self) -> int:
        if self._next > self._end:
            await self._refill()
        value = self._next
        self._next += 1
        return value

    async def _refill(self) -> None:
        """一次拿到一整块 `[high - n + 1, high]`，`n = _ISSUE_BLOCK`。

        语句形状与「+1 发号」相同（`INSERT ... ON CONFLICT DO UPDATE ... RETURNING`），
        只是 +n 而不是 +1：行锁的语义不变，并发 push 依然拿不到同一批号。首次插入取
        `version=n` 而不是 0，这样第一块正好是 `[1, n]`——版本 0 永远表示「什么都没有」，
        与 `parse_cursor("")` 的起点保持一致。
        """
        block = _ISSUE_BLOCK
        statement = (
            pg_insert(SyncCounter)
            .values(user_id=self._user_id, version=block)
            .on_conflict_do_update(
                index_elements=[SyncCounter.user_id],
                set_={SyncCounter.version: SyncCounter.version + block},
            )
            .returning(SyncCounter.version)
        )
        high = int((await self._session.execute(statement)).scalar_one())
        self._next = high - block + 1
        self._end = high


class _SeqBlocks:
    """按块向 `conversation.seq_counter` 要顺序号；块按会话分开，循环里从本地取。

    `want` 是「本批这个会话还要插入几条消息」。块大小取 `min(want, _ISSUE_BLOCK)` 而不是恒为
    64，是为了**不留空洞**：`seq_counter` 不只是发号器，它同时被当成「这个会话已有多少条消息」
    的配额基数（见 `_push_once` 里的 `message_counts`）。恒为 64 时，一条一条 push 的会话每轮
    白占 63 个号，会在 5000 条上限的 1/64 处就报 `quota_exceeded`。
    """

    __slots__ = ("_session", "_blocks")

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._blocks: dict[str, list[int]] = {}

    async def take(self, conversation_id: str, *, want: int) -> int:
        block = self._blocks.get(conversation_id)
        if block is None or block[0] > block[1]:
            block = await self._refill(conversation_id, want)
        value = block[0]
        block[0] += 1
        return value

    async def _refill(self, conversation_id: str, want: int) -> list[int]:
        size = max(1, min(want, _ISSUE_BLOCK))
        statement = (
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(seq_counter=Conversation.seq_counter + size)
            .returning(Conversation.seq_counter)
        )
        high = (await self._session.execute(statement)).scalar_one_or_none()
        if high is None:
            # 调用方已经校验过会话存在；走到这里说明数据在事务里被并发删掉了。
            raise SyncError(f"会话不存在，无法分配顺序号：{conversation_id}")
        block = [int(high) - size + 1, int(high)]
        self._blocks[conversation_id] = block
        return block


async def _head_version(session: AsyncSession, user_id: uuid.UUID) -> int:
    value = await session.scalar(select(SyncCounter.version).where(SyncCounter.user_id == user_id))
    return int(value or 0)


async def head_version(user_id: uuid.UUID) -> int:
    async with async_session_maker() as session:
        return await _head_version(session, user_id)


# ---------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------


def _chunks(values: Sequence[str], size: int = _IN_CHUNK) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _dedupe_conversations(rows: Sequence[ConversationIn]) -> list[ConversationIn]:
    """同一批里重复的 id 取 `client_rev` 最大的那条。

    重复来自重试拼接的批次（本批 + 上次失败的同一批），最大修订号才是客户端真正想表达的。
    """
    latest: dict[str, ConversationIn] = {}
    for row in rows:
        current = latest.get(row.id)
        if current is None or row.client_rev >= current.client_rev:
            latest[row.id] = row
    return list(latest.values())


def _dedupe_messages(rows: Sequence[MessageIn]) -> list[MessageIn]:
    latest: dict[str, MessageIn] = {}
    for row in rows:
        current = latest.get(row.id)
        if current is None or row.client_rev >= current.client_rev:
            latest[row.id] = row
    return list(latest.values())


def _payload_size(payload: dict[str, object]) -> int:
    """payload 序列化后的字节数。

    `allow_nan=False` 是第二道防线（第一道在 `schemas/sync.py`）：默认的 `allow_nan=True` 会把
    NaN 输出成 `NaN` 字面量、大小算得出来，于是这一行顺利通过所有检查，直到 asyncpg 写 JSONB
    才被 PG 拒绝。抛 `ValueError` 而不是算一个假的大小：调用方据此把这一行按「非法」拒绝，
    而不是继续把它送到数据库面前。
    """
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _payload_too_large(payload: dict[str, object]) -> bool:
    """payload 是否该按 `too_large` 拒绝（超过上限，或含无法写进 JSONB 的内容）。

    把「算不出来」也算作「太大」：两者对客户端的处置完全一样（丢弃这一行，不要整批重试），
    而单独一个拒绝原因只会让枚举多一项、客户端多一个分支。
    """
    try:
        return _payload_size(payload) > settings.sync_payload_max_bytes
    except (ValueError, TypeError):
        # 正常路径进不来：入口 schema 已挡住 NaN/±Inf，其余类型也都来自 JSON 解析。
        # 留着这条是为了「宁可逐行拒绝，也不要把一个必然失败的 payload 交给 asyncpg 变 500」。
        logger.warning("payload 无法序列化为 JSONB，按超限拒绝")
        return True


def _reject(kind: Literal["conversation", "message"], row_id: str, reason: RejectReason) -> RejectedRow:
    return RejectedRow(kind=kind, id=row_id, reason=reason)


@dataclass(frozen=True)
class _ConversationMeta:
    """现有会话行的元数据（不读大字段）。可变字段用于判断「同修订号但内容不同」。"""

    user_id: uuid.UUID
    deleted: bool
    client_rev: int
    title: str
    model: str | None
    reasoning_effort: str | None
    is_pinned: bool
    #: 会话内已发过号的消息条数（每插入一条消息 +1）。不读它就只能对每次 push
    #: 做一次 `COUNT(*) GROUP BY conversation_id`——而客户端**每条消息**都 push。
    seq_counter: int


@dataclass(frozen=True)
class _MessageMeta:
    user_id: uuid.UUID
    conversation_id: str
    role: str
    client_rev: int
    seq: int


async def _existing_conversations(session: AsyncSession, ids: Sequence[str]) -> dict[str, _ConversationMeta]:
    """按 id 取现有会话的元数据（不读大字段）。

    刻意不加 `user_id` 过滤：要能发现「这个 id 属于别人」才能按 `not_owned` 拒绝，
    而不是让 upsert 静默失败或误写别人的行。
    """
    found: dict[str, _ConversationMeta] = {}
    for chunk in _chunks(sorted(set(ids))):
        rows = await session.execute(
            select(
                Conversation.id,
                Conversation.user_id,
                Conversation.deleted,
                Conversation.client_rev,
                Conversation.title,
                Conversation.model,
                Conversation.reasoning_effort,
                Conversation.is_pinned,
                Conversation.seq_counter,
            ).where(Conversation.id.in_(chunk))
        )
        for row_id, owner, deleted, client_rev, title, model, effort, pinned, seq_counter in rows.all():
            found[row_id] = _ConversationMeta(
                user_id=owner,
                deleted=deleted,
                client_rev=client_rev,
                title=title,
                model=model,
                reasoning_effort=effort,
                is_pinned=pinned,
                seq_counter=seq_counter,
            )
    return found


async def _existing_messages(session: AsyncSession, ids: Sequence[str]) -> dict[str, _MessageMeta]:
    found: dict[str, _MessageMeta] = {}
    for chunk in _chunks(sorted(set(ids))):
        rows = await session.execute(
            select(
                Message.id,
                Message.user_id,
                Message.conversation_id,
                Message.role,
                Message.client_rev,
                Message.seq,
            ).where(Message.id.in_(chunk))
        )
        for row_id, owner, conversation_id, role, client_rev, seq in rows.all():
            found[row_id] = _MessageMeta(
                user_id=owner,
                conversation_id=conversation_id,
                role=role,
                client_rev=client_rev,
                seq=seq,
            )
    return found


async def _existing_message_payloads(session: AsyncSession, ids: Sequence[str]) -> dict[str, dict]:
    """只给「修订号相同」的行读 payload（重放批次里通常为零或全批）。

    这是判断「同修订号是纯重放还是客户端漏了 +1」的唯一办法，而读整包 JSON 不便宜。
    """
    found: dict[str, dict] = {}
    for chunk in _chunks(sorted(set(ids))):
        rows = await session.execute(select(Message.id, Message.payload).where(Message.id.in_(chunk)))
        for row_id, payload in rows.all():
            found[row_id] = payload
    return found


def _conversation_signature(value: ConversationIn | _ConversationMeta) -> tuple:
    """会话里可变内容的指纹，用来区分纯重放与内容变更。

    `deleted` 必须在里面：漏掉它，「要删但修订号没变」的推送会被判成纯重放而静默丢弃。
    """
    return (
        value.title,
        value.model,
        value.reasoning_effort,
        bool(value.is_pinned),
        bool(value.deleted),
    )


# ---------------------------------------------------------------------
# push
# ---------------------------------------------------------------------


async def _lock_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """取该用户的事务级排他锁，串行化同一个人的并发 push。

    必须在 `session.begin()` 里当第一句：配额是「先 COUNT 再 INSERT」，两个并发请求各自读到
    旧计数就会同时突破上限，而 `ON CONFLICT` 的行锁只管单行、管不了 COUNT。

    之前这里是一把模块级的 `asyncio.Lock`，但它没有 key——任一用户的 200 行大 batch（逐行
    发号 + JSONB 序列化）期间，**全站所有用户**的 push 都排队。锁的粒度本该跟着被保护的键
    走，而配额的键就是 user_id。

    `pg_advisory_xact_lock` 是**跨进程**的（多 worker 也生效），事务结束（含 rollback）自动
    释放，不必担心漏放锁。`hashtext` 是 32 位哈希，理论上两个用户会碰巧同锁——那只会让两人
    互相多等一会儿，不会算错配额。
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:user_id))"),
        {"user_id": str(user_id)},
    )


def _conversation_upsert(user_id: uuid.UUID, rows: Sequence[tuple[ConversationIn, int]]):
    """会话行的批量幂等 upsert（多行 `INSERT ... ON CONFLICT (id) DO UPDATE`）。

    `rows` 是已通过全部内存判定的 `(行, 服务端版本号)`，id 在批内唯一（调用方已去重）。
    冲突更新取 `excluded.*`（每行自己那份 VALUES），`WHERE` 的修订号比较也用
    `excluded.client_rev` 而不是某个固定行——这正是逐行版在每行上各用一次的同一条语义，
    批量只是把 N 次往返压成一条语句。`RETURNING id` 的集合就是实际写入的集合：
    被 `WHERE` 过滤掉的行不在里面，调用方据此把它们还原成 `not_owned` 拒绝。

    墓碑时刻 `tombstoned_at` 只由服务端时钟写，且只在 `deleted` **false→true** 那一次写：
    - 插入即墓碑（离线期间「新建又删除」）也算一次删除，取 `now()`；
    - 冲突分支用 `CASE WHEN excluded.deleted THEN (CASE WHEN conversation.deleted = false
      THEN now() ELSE 老值 END) ELSE conversation.tombstoned_at END`：SQL 里的
      `conversation.deleted` 是**更新前**那一行，所以重复推同一条墓碑（重试拼接的批次、或客户端
      故意反复推送）不会续期。若能续期，客户端只要一直推就能把墓碑永久钉住，回收永远不生效。
      非墓碑行走 ELSE 支、保持原值（等价于逐行版「不写这一列」）：活行本来就没有墓碑时刻，
      绝不会被这条语句盖上 `now()`；
    - 绝不采用 `row.created_at / row.updated_at`：那是客户端可控的，填 1970 就能让一条刚写下的
      墓碑立刻满足回收条件，删除信号对其它设备就永久丢了。

    抽成函数是为了能被单测直接编译成 SQL 检查（`tests/test_sync.py` 里锁这条语义）。
    """
    statement = pg_insert(Conversation).values(
        [
            {
                "id": row.id,
                "user_id": user_id,
                "title": row.title,
                "model": row.model,
                "reasoning_effort": row.reasoning_effort,
                "is_pinned": row.is_pinned,
                "deleted": row.deleted,
                "client_rev": row.client_rev,
                "version": version,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                # 非墓碑行的这一列保持 NULL：`NULL` 让回收条件的 `<` 永不成立，不会被误回收。
                "tombstoned_at": func.now() if row.deleted else None,
            }
            for row, version in rows
        ]
    )
    excluded = statement.excluded
    return statement.on_conflict_do_update(
        index_elements=[Conversation.id],
        set_={
            "title": excluded.title,
            "model": excluded.model,
            "reasoning_effort": excluded.reasoning_effort,
            "is_pinned": excluded.is_pinned,
            "deleted": excluded.deleted,
            "client_rev": excluded.client_rev,
            "version": excluded.version,
            "updated_at": excluded.updated_at,
            "tombstoned_at": case(
                (
                    excluded.deleted.is_(True),
                    case(
                        (Conversation.deleted.is_(False), func.now()),
                        # 兼容历史行（旧版本服务端写下的墓碑、升级回填之外）：NULL 会让它永远不被
                        # 回收，顺手补一次服务端时刻，仍然是 now()。
                        else_=func.coalesce(Conversation.tombstoned_at, func.now()),
                    ),
                ),
                else_=Conversation.tombstoned_at,
            ),
        },
        where=(Conversation.user_id == user_id) & (Conversation.client_rev <= excluded.client_rev),
    ).returning(Conversation.id)


def _message_upsert(user_id: uuid.UUID, rows: Sequence[tuple[MessageIn, int, int]]):
    """消息行的批量幂等 upsert（多行 `INSERT ... ON CONFLICT (id) DO UPDATE`）。

    `rows` 是已通过全部内存判定的 `(行, seq, 服务端版本号)`，批内 id 唯一（调用方已去重）。
    与会话行同一形状：更新取 `excluded.*`、`WHERE` 用 `excluded.client_rev` 逐行比较，
    `RETURNING id` 即实际写入集。`seq` 只出现在 VALUES 里（冲突更新不碰它，与逐行版一致：
    顺序号插入时定死，后面内容再变也不跳位）。
    """
    statement = pg_insert(Message).values(
        [
            {
                "id": row.id,
                "conversation_id": row.conversation_id,
                "user_id": user_id,
                "role": row.role,
                "payload": row.payload,
                "client_rev": row.client_rev,
                "seq": seq,
                "version": version,
                "created_at": row.created_at,
            }
            for row, seq, version in rows
        ]
    )
    excluded = statement.excluded
    return statement.on_conflict_do_update(
        index_elements=[Message.id],
        set_={
            "payload": excluded.payload,
            "role": excluded.role,
            "client_rev": excluded.client_rev,
            "version": excluded.version,
        },
        where=(Message.user_id == user_id) & (Message.client_rev <= excluded.client_rev),
    ).returning(Message.id)


async def push(user_id: uuid.UUID, request: PushRequest) -> PushResult:
    """批量写入（幂等 upsert），逐行拒绝坏数据。"""
    total = len(request.conversations) + len(request.messages)
    if total > settings.sync_push_max_rows:
        raise TooManyRows(f"单次最多推送 {settings.sync_push_max_rows} 行，本次 {total} 行")

    try:
        return await _push_once(user_id, request)
    except IntegrityError:
        # 同一批 id 被并发推送（首次推送与重试同时在飞）：upsert 幂等，整批重放一次
        # 就落到已有行上；第二次还撞就是真故障，往上抛。
        logger.warning("并发推送撞主键，整批重放一次 (user=%s rows=%d)", user_id, total)
        return await _push_once(user_id, request)


async def _push_once(user_id: uuid.UUID, request: PushRequest) -> PushResult:
    rejected: list[RejectedRow] = []
    accepted_conversations = 0
    accepted_messages = 0
    #: 是否真的写进了行。纯重放不写库也不推进版本，因此不该唤醒该用户的其它设备，
    #: 那只会让它们空拉一次再挂回去。
    wrote_rows = False

    async with async_session_maker() as session, session.begin():
        # 第一句就上锁：配额与版本号都在这个事务里读写，晚一条语句取锁就已经读过旧计数了。
        await _lock_user(session, user_id)

        # 块分配器：整批的版本号与顺序号都从这里取，循环里一次往返都不再发。
        # 为什么必须这样：逐行发号时 200 行的批次要 ~600 次往返，而这段代码全程持着上面那把
        # 用户 advisory lock（连接层 `lock_timeout=3s`）——同账号的第二台设备等锁一超时就是 500。
        versions = _VersionBlocks(session, user_id)
        seqs = _SeqBlocks(session)

        conversation_rows = _dedupe_conversations(request.conversations)
        message_rows = _dedupe_messages(request.messages)

        existing_conversations = await _existing_conversations(
            session,
            [row.id for row in conversation_rows] + [row.conversation_id for row in message_rows],
        )

        # --- 会话 -------------------------------------------------
        writable: set[str] = set()
        #: 已删的会话（服务端墓碑 + 本批刚删的）。消息写进来时优先报这个原因，
        #: 比 conversation_missing 更准确，客户端据此丢行而不是重试。
        deleted_ids: set[str] = {
            row_id for row_id, meta in existing_conversations.items() if meta.user_id == user_id and meta.deleted
        }
        # 只统计未删除会话：墓碑是删除信号，不该永久占用会话数配额——删掉一个会话必须能再建一个。
        # 墓碑行因此可以累积（新建→删除反复做，或直接推未知 id 的墓碑）；这不是新问题，只由 push 的
        # 速率限制与单批行数上限约束，不由 live 配额约束。
        live_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Conversation)
                .where(Conversation.user_id == user_id, Conversation.deleted.is_(False))
            )
            or 0
        )
        quota_left = settings.sync_max_conversations_per_user - live_count

        # 同批「删一个存量活会话 + 建一个新会话」必须能一起过：`live_count` 是删除执行前的
        # 存量，而删除要到下面的批量 upsert 才落库，若不预扫回补，额度为 0 时新会话行会被
        # 先按 `quota_exceeded` 拒绝（前端把该原因标为不再重试，离线删除+新建于是永久卡住）。
        # 只回补本批确实要删、且当前是本用户存量活会话的行：不存在的 id（本批新建又删的行
        # 去重后也是不在存量里，墓碑不占额、无可回补）、已是墓碑的行（本就不计入 `live_count`）、
        # 别人的行、以及修订号比存量旧而会被 `stale` 拒掉的删除行都不回补；按 id 去重后
        # 同一会话重复删也只回补一次。上限封顶在配额本身，防止存量异常时回补溢出成超额放行。
        refunded_ids = {
            row.id
            for row in conversation_rows
            if row.deleted
            and (meta := existing_conversations.get(row.id)) is not None
            and meta.user_id == user_id
            and not meta.deleted
            and meta.client_rev <= row.client_rev
        }
        if refunded_ids:
            quota_left = min(
                settings.sync_max_conversations_per_user,
                quota_left + len(refunded_ids),
            )

        # 批量化的分界：先在内存里把每一行判定完（所有拒绝原因都来自这里），只把确定要写的
        # 行收进 `conversation_writes`，最后用一条多值 upsert 一次写掉。拒绝顺序要与逐行版
        # 一致（结果里可观察），所以内存拒绝和「RETURNING 差集还原的拒绝」都记下行在排序后
        # 的位置，合并时按位置排序。版本号在这里就分配完，与逐行版在同一位置取号一致。
        conversation_rejected: list[tuple[int, RejectedRow]] = []
        conversation_writes: list[tuple[ConversationIn, int]] = []
        conversation_write_positions: dict[str, int] = {}

        for position, row in enumerate(sorted(conversation_rows, key=lambda item: item.id)):
            current = existing_conversations.get(row.id)
            if current is not None:
                if current.user_id != user_id:
                    conversation_rejected.append((position, _reject("conversation", row.id, "not_owned")))
                    continue
                # 墓碑不能被「未删除」的行复活：删除是单向的。
                if current.deleted and not row.deleted:
                    conversation_rejected.append((position, _reject("conversation", row.id, "conversation_deleted")))
                    continue
                if current.client_rev > row.client_rev:
                    conversation_rejected.append((position, _reject("conversation", row.id, "stale")))
                    continue
                if current.client_rev == row.client_rev:
                    if _conversation_signature(current) == _conversation_signature(row):
                        # 完全相同的重放：不写库、不推进版本。否则每次重试都会白白唤醒
                        # 所有设备的 pull 并把同一行再推一遍。
                        accepted_conversations += 1
                        if not row.deleted:
                            writable.add(row.id)
                        continue
                    # 修订号没变但内容变了（客户端漏了 +1，例如直接改库）：静默丢弃会让
                    # 两端永久不一致，所以按内容应用并留日志。
                    logger.warning(
                        "同步行修订号未变但内容不同，按内容应用 (conversation=%s rev=%d)",
                        row.id,
                        row.client_rev,
                    )
            elif not row.deleted:
                if quota_left <= 0:
                    conversation_rejected.append((position, _reject("conversation", row.id, "quota_exceeded")))
                    continue
                quota_left -= 1
            # 服务端没有这条会话的墓碑也落到下面的批量 upsert：离线期间「新建又删除」的会话，删除行
            # 可能先于创建行到达；不落墓碑时后到的创建会把它复活（用户删掉的东西自己回来了）。
            # 为任意 id 写墓碑并不比「为任意 id 创建会话」多给攻击者什么：两种都能预占 id、都能刷行。

            version = await versions.take()
            conversation_writes.append((row, version))
            conversation_write_positions[row.id] = position

        deleted_conversation_ids: list[str] = []
        if conversation_writes:
            written_ids = set(
                (await session.execute(_conversation_upsert(user_id, conversation_writes))).scalars().all()
            )
            for row, _version in conversation_writes:
                if row.id not in written_ids:
                    # 前置校验已挡住所有已知情况；留着这条兜住未来的新分支，
                    # 宁可少写一行并明确拒绝，也不要静默变成「推送成功」。
                    conversation_rejected.append(
                        (conversation_write_positions[row.id], _reject("conversation", row.id, "not_owned"))
                    )
                    continue
                accepted_conversations += 1
                wrote_rows = True
                if row.deleted:
                    deleted_ids.add(row.id)
                    deleted_conversation_ids.append(row.id)
                else:
                    writable.add(row.id)
            if deleted_conversation_ids:
                # 墓碑留下，消息清掉：墓碑是删除信号，消息没有保留价值。一条 IN 删除清掉与
                # 逐行版逐个删的同一批行，仍在下面查 existing_messages 之前执行。
                await session.execute(delete(Message).where(Message.conversation_id.in_(deleted_conversation_ids)))

        rejected.extend(item for _position, item in sorted(conversation_rejected, key=lambda pair: pair[0]))

        for row_id, meta in existing_conversations.items():
            if meta.user_id == user_id and not meta.deleted and row_id not in deleted_ids:
                writable.add(row_id)

        # --- 消息 -------------------------------------------------
        existing_messages = await _existing_messages(session, [row.id for row in message_rows])
        # 配额基数直接用会话的发号计数：`seq_counter` 就是「这个会话发过多少条消息」，
        # 而消息只在会话被删时随会话一起清掉。原先这里对每个会话做一次
        # `COUNT(*) GROUP BY conversation_id`，而客户端**每条消息**都 push：5000 条会话
        # 的单会话就是 5000 个索引项，多会话批次线性累加。
        message_counts: dict[str, int] = {
            conversation_id: existing_conversations[conversation_id].seq_counter
            for conversation_id in writable
            if conversation_id in existing_conversations
        }

        # 修订号相同的行才需要读 payload 比对；纯重放批次里这一步是 O(1) 次往返。
        equal_rev_ids = [
            row.id
            for row in message_rows
            if (meta := existing_messages.get(row.id)) is not None
            and meta.user_id == user_id
            and meta.client_rev == row.client_rev
        ]
        unchanged_payloads = await _existing_message_payloads(session, equal_rev_ids) if equal_rev_ids else {}

        ordered = sorted(message_rows, key=lambda item: (item.conversation_id, item.created_at, item.id))

        # 每个会话本批**可能**新插入多少条：seq 块按这个数取，故意一个号都不多要。
        # 理由见 `_SeqBlocks`：`seq_counter` 同时是配额基数，多要 63 个号会让「一条一条 push」
        # 的会话按 64 倍速撞上 `sync_max_messages_per_conversation`。
        # 这些行后面仍可能被拒绝（`too_large` / `quota_exceeded`）而留下空洞——那最多浪费几十个
        # 号，且只会发生在异常批次里，可以接受。
        planned_new: dict[str, int] = {}
        for row in ordered:
            if row.id in existing_messages or row.conversation_id in deleted_ids:
                continue
            planned_new[row.conversation_id] = planned_new.get(row.conversation_id, 0) + 1

        # 与会话同一分界：内存判定全做完并把 seq/version 都在此时算好，只把确定要写的行
        # 收进 `message_writes`，最后一条多值 upsert 写掉。`seq` 与配额计数在批量执行前就
        # 已消耗（与逐行版「先占用、后执行」一致，包括执行后被 RETURNING 差集拒绝的行），
        # 拒绝顺序按行在 `ordered` 里的位置合并还原。
        message_rejected: list[tuple[int, RejectedRow]] = []
        message_writes: list[tuple[MessageIn, int, int]] = []
        message_write_positions: dict[str, int] = {}

        for position, row in enumerate(ordered):
            current = existing_messages.get(row.id)
            if current is not None and current.user_id != user_id:
                # 不区分「存在但不是你的」与「会话不存在」，否则可拿消息 id 探测别人的行
                # 是否存在（L-11）；消息 id 是 uuid，正常客户端不会碰到。
                message_rejected.append((position, _reject("message", row.id, "conversation_missing")))
                continue
            if row.conversation_id in deleted_ids:
                message_rejected.append((position, _reject("message", row.id, "conversation_deleted")))
                continue
            if row.conversation_id not in writable:
                message_rejected.append((position, _reject("message", row.id, "conversation_missing")))
                continue
            if current is not None and current.client_rev > row.client_rev:
                message_rejected.append((position, _reject("message", row.id, "stale")))
                continue
            if current is not None and current.client_rev == row.client_rev:
                if current.role == row.role and unchanged_payloads.get(row.id) == row.payload:
                    # 纯重放：只记账，不落库、不推进版本。
                    accepted_messages += 1
                    continue
                # 修订号没变但内容变了：见会话分支的同一条理由。
                logger.warning("同步行修订号未变但内容不同，按内容应用 (message=%s rev=%d)", row.id, row.client_rev)
            if _payload_too_large(row.payload):
                message_rejected.append((position, _reject("message", row.id, "too_large")))
                continue

            if current is None:
                used = message_counts.get(row.conversation_id, 0)
                if used >= settings.sync_max_messages_per_conversation:
                    message_rejected.append((position, _reject("message", row.id, "quota_exceeded")))
                    continue
                message_counts[row.conversation_id] = used + 1
                # seq 只在插入时赋值：后面内容再变（流式助手消息）也不许动它，
                # 否则消息会在列表里跳位。
                seq = await seqs.take(
                    row.conversation_id,
                    want=planned_new.get(row.conversation_id, 1),
                )
                # 用掉一个就减一：块大小始终跟着「本批还剩几条要插」，不多占号。
                planned_new[row.conversation_id] = planned_new.get(row.conversation_id, 1) - 1
            else:
                seq = current.seq

            version = await versions.take()
            message_writes.append((row, seq, version))
            message_write_positions[row.id] = position

        if message_writes:
            written_ids = set((await session.execute(_message_upsert(user_id, message_writes))).scalars().all())
            for row, _seq, _version in message_writes:
                if row.id not in written_ids:
                    message_rejected.append((message_write_positions[row.id], _reject("message", row.id, "not_owned")))
                    continue
                accepted_messages += 1
                wrote_rows = True

        rejected.extend(item for _position, item in sorted(message_rejected, key=lambda pair: pair[0]))

        version_after = await _head_version(session, user_id)

    if wrote_rows:
        # 提交之后再唤醒：提交前唤醒会让等待方读到旧版本，然后白等一轮。
        notify_change(user_id)

    # 删除会话不拆机器：机器按用户分，同一人的其他会话可能正靠它跑着（装好的依赖、在跑
    # 的结果都在里面），它会照常被空闲回收带走。

    _record_rejections(rejected)

    logger.info(
        "同步推送 user=%s conversations=%d messages=%d rejected=%d version=%d",
        user_id,
        accepted_conversations,
        accepted_messages,
        len(rejected),
        version_after,
    )
    return PushResult(
        version=version_after,
        accepted=PushAccepted(conversations=accepted_conversations, messages=accepted_messages),
        rejected=rejected,
    )


def _record_rejections(rejected: Sequence[RejectedRow]) -> None:
    """按拒绝原因分桶计数。

    `stale` / `conversation_deleted` 是「拒绝但最终会被全量重拉修好」的一类，`too_large` /
    `quota_exceeded` 是「永远推不上去」的一类；两者比例没有任何信号能看得到——在此之前
    只能靠用户报障。原因码是有限枚举，基数安全（`MAX_SERIES_PER_METRIC`）。
    """
    for reason, count in Counter(row.reason for row in rejected).items():
        metrics.increment(SYNC_PUSH_REJECTED_TOTAL, count, reason=reason)


# ---------------------------------------------------------------------
# pull
# ---------------------------------------------------------------------


async def pull(user_id: uuid.UUID, since: int, limit: int | None = None) -> PullResult:
    """增量拉取：返回 `version > since` 的会话与消息。

    两种游标失效（都抛 `StaleCursor` → HTTP 410 → 客户端丢游标全量重拉）：
    - `since` 大于服务端当前 head（回滚过库、换过数据目录）；
    - `since` 早于已回收的墓碑版本（`sync_counter.purged_before`，见下面的注释）。
    """
    max_rows = settings.sync_pull_max_rows
    if limit is not None and limit > 0:
        max_rows = min(limit, max_rows)

    async with async_session_maker() as session:
        head, purged_before = await _counter_state(session, user_id)
        if since > head:
            raise StaleCursor(f"游标 {since} 超出服务端当前版本 {head}")

        # 墓碑会过期回收（`maintenance.cleanup_sync_tombstones`）。回收之后那条删除信号就再也不
        # 出现在任何增量结果里，所以游标落后的客户端必须整库重拉，否则它会永远留着一条服务端
        # 已经删掉的会话——没有任何后续 pull 能纠正它。
        #
        # `since == 0` 例外：那是「从零开始」的全量拉取，本来就没有已消费过的版本范围，
        # 也不会有「漏掉中间某段」的问题。对它报 410 只会让客户端在
        # 「410 → 丢游标全量拉 → 又是 410」之间原地打转（前端 cursor-reset 只给 3 次机会就
        # 停下来报错），而它拉到的正是回收之后的当前全量，已经是想要的答案。
        if 0 < since < purged_before:
            raise StaleCursor(f"游标 {since} 早于已回收的墓碑版本 {purged_before}，需要全量重拉")

        conversation_rows = list(
            (
                await session.execute(
                    select(Conversation)
                    .where(Conversation.user_id == user_id, Conversation.version > since)
                    .order_by(Conversation.version)
                    .limit(max_rows + 1)
                )
            )
            .scalars()
            .all()
        )
        message_rows = list(
            (
                await session.execute(
                    select(Message)
                    .where(Message.user_id == user_id, Message.version > since)
                    .order_by(Message.version)
                    .limit(max_rows + 1)
                )
            )
            .scalars()
            .all()
        )

        conversations_more = len(conversation_rows) > max_rows
        messages_more = len(message_rows) > max_rows
        if conversations_more:
            conversation_rows = conversation_rows[:max_rows]
        if messages_more:
            message_rows = message_rows[:max_rows]

        # 行数上限挡不住大响应：500 行 × 256 KB 最坏 128 MB，故再按累计字节截一次；
        # 至少保留一行，否则超大单行会让游标原地打转。
        kept: list[Message] = []
        used_bytes = 0
        for row in message_rows:
            try:
                size = _payload_size(row.payload)
            except (ValueError, TypeError):
                # JSONB 里理论上不可能有 NaN（PG 自己就拒收），真遇到只可能是历史脏数据：
                # 当成「超大行」截断即可，一次拉取不该因此变成 500。
                logger.warning("拉取时遇到无法序列化的 payload，按超限处理 (message=%s)", row.id)
                size = settings.sync_pull_max_bytes + 1
            if kept and used_bytes + size > settings.sync_pull_max_bytes:
                messages_more = True
                break
            kept.append(row)
            used_bytes += size
        if len(kept) != len(message_rows):
            messages_more = True
        message_rows = kept

        # 计数器与行查询不在同一快照（READ COMMITTED 每条语句一个新快照）：墓碑回收若刚好
        # 插在两次读之间，本次看到旧的 `purged_before`（不触发 410）、却看不到已被删掉的
        # 墓碑行，随后把游标推进到 head，下一次 410 再也不会触发。查完行再读一次水位，
        # 用较大值判定；最坏只是多一次保守的 410。
        _, purged_after = await _counter_state(session, user_id)
        if purged_after > purged_before:
            purged_before = purged_after
            if 0 < since < purged_before:
                raise StaleCursor(f"游标 {since} 早于已回收的墓碑版本 {purged_before}，需要全量重拉")

        # 游标只能前进到「两路都拉完」的位置：只截断一路就取那一路的最后一行，两路都
        # 截断取较小值。被多返回的行客户端会重复收到一次，无害。
        stops = []
        if conversations_more:
            stops.append(conversation_rows[-1].version)
        if messages_more:
            stops.append(message_rows[-1].version)
        cursor_version = min(stops) if stops else head

        # 记实际返回的行数（截断之后）：它跟 410 / 拒绝原因放一起才能回答「这个账号是不是
        # 一直拉不干净」——永远压在 `sync_pull_max_rows` 上说明它在反复追一大段积压。
        metrics.increment(SYNC_PULL_ROWS_TOTAL, len(conversation_rows), kind="conversation")
        metrics.increment(SYNC_PULL_ROWS_TOTAL, len(message_rows), kind="message")

        return PullResult(
            cursor=encode_cursor(cursor_version),
            has_more=conversations_more or messages_more,
            conversations=[ConversationOut.model_validate(row) for row in conversation_rows],
            messages=[MessageOut.model_validate(row) for row in message_rows],
        )
