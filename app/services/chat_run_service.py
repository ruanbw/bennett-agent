"""后台 run 的服务端编排：run 行状态机、事件日志与 detached segment 执行。

设计依据 `docs/design/background-runs.md`（一期最小切片）：生成从 HTTP 解耦后由本模块的
executor 任务消费既有 `stream_chat_events`，每条事件先写 Redis List 事件日志、再扇给本进程
的初始观看者，客户端断开只摘掉观看者、不动任务。状态面在 Postgres（`chat_run` 行，迁移走
条件 UPDATE），事件面在 Redis List，任一进程的续看端点都能按 seq 读到同一份日志。

一期不做的（设计二期，见各 TODO）：取消端点与 `CancellationToken` 透传、worker 存活键 +
清扫判死、沙箱回收排除在途 run 的租约（`find_destroyable`）、续看 pub/sub 唤醒。
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import async_session_maker
from app.db.models.chat_run import (
    CHAT_RUN_ACTIVE_STATES,
    ChatRun,
    new_run_id,
)
from app.schemas.chat import ChatRequest
from app.schemas.events import ApprovalRequiredEvent, ChatEvent, Done, StreamError
from app.services.chat_service import STREAM_TIMEOUT_MESSAGE, stream_chat_events
from app.services.redis_client import get_redis, warn_throttled

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# 常量（数值依据见各项注释；Q1/Q5 未决数值的落点在 settings 描述里）
# ---------------------------------------------------------------------
#: 续看端点轮询 List 长度的间隔（秒）。设计 §3.3/§4.2：一期用轮询代替 pub/sub，
#: 250ms 起步——长任务的事件密度以秒计，这个延迟不可感（§10 Q8 待真实体感校准）。
FOLLOW_POLL_INTERVAL_SECONDS = 0.25

#: executor 分片等待的片长（秒）：等下一事件时每片醒一次，核对 deadline 与沙箱硬顶收窄，
#: 长工具执行（300s 无事件）期间也不至于全程睡死过点才发现（设计 §4.3 对分片等待的要求，
#: 一期先用来守 deadline，取消标志的双查是二期 §4.3 的事）。
DEADLINE_CHECK_INTERVAL_SECONDS = 2.0

#: 沙箱硬顶复核的节流（秒）：复核要读租约行，别每次分片醒来都查。一期在 segment 启动、每次
#: last_seq 落库批、以及分片超时且距上次复核超过本值时复核（设计 §5.2「每消费一条事件后」
#: 的工程化折中，理由是写放大；deadline 本身每片都查，内存里的生效 deadline 随复核收窄）。
SANDBOX_CAP_RECHECK_INTERVAL_SECONDS = 10.0

#: last_seq 回写 DB 的批大小：逐事件写库是纯写放大（增量事件可达上万条），攒批或攒时间
#: 二选一先到就写（设计 §3.3「每批事件后一次短命 session」）。
LAST_SEQ_FLUSH_EVENTS = 50
LAST_SEQ_FLUSH_INTERVAL_SECONDS = 1.0

#: 续看端点单次 LRANGE 的条数上限：一次读太多会把一整个长回答塞进内存一口气下发，
#: 分批读、循环继续即可，游标语义不受影响。
FOLLOW_READ_BATCH_EVENTS = 500

#: `stream_chat_events` 审批验签失败分支的文案前缀（chat_service.py 验签失败处）。
#: 一期 executor 靠它识别「这不是真失败、是回执过期/被用」：段内权威验签失败时 run 回到
#: `waiting_approval`（带 `error_code=approval_expired`），不判终态失败（设计 §4.4）。
#: 这是文案耦合的临时识别，二期给 `StreamError` 加 code 字段后改按 code 判定。
_APPROVAL_UNVERIFIED_MESSAGE_PREFIX = "审批信息已失效"

_ERROR_CODE_EVENT_STORE_UNAVAILABLE = "event_store_unavailable"
_ERROR_CODE_EVENT_LOG_FULL = "event_log_full"
_ERROR_CODE_TIMEOUT = "timeout"
_ERROR_CODE_STREAM_ERROR = "stream_error"
_ERROR_CODE_INTERRUPTED = "interrupted"
_ERROR_CODE_INTERNAL = "internal_error"
_ERROR_CODE_APPROVAL_EXPIRED = "approval_expired"
_ERROR_CODE_WORKER_LOST = "worker_lost"


class RunNotFoundError(Exception):
    """run 不存在，或不属于当前用户——两者在端点上统一回 404，不区分（设计 §9）。"""


class ActiveRunConflictError(Exception):
    """每用户已有一个在途 run，部分唯一索引拒绝了第二个（设计 §5.1）。"""

    def __init__(self, active: RunSnapshot | None) -> None:
        super().__init__("当前已有进行中的后台任务")
        self.active = active


class RunStateConflictError(Exception):
    """续跑时 CAS 没抢到（状态已变：别的设备先批了、已过期转 paused 等）。"""

    def __init__(self, current: RunSnapshot) -> None:
        super().__init__("run 状态已变化，无法从当前状态续跑")
        self.current = current


class _EventStoreUnavailableError(Exception):
    """事件 append 失败：按设计 §6.4 失败关闭，整 run 判失败而不是丢事件假装完整。"""


class _EventLogFullError(Exception):
    """单 run 事件条数触顶：不截断头部（seq=下标+1 会整体移位），整 run 判失败。"""


@dataclass(frozen=True, slots=True)
class RunSnapshot:
    """run 行的只读快照：端点与服务层之间传这份，不传 ORM 行（session 关了行就过期）。"""

    run_id: str
    user_id: uuid.UUID
    conversation_id: str | None
    state: str
    segment_no: int
    last_seq: int
    model: str | None
    client_message_id: str | None
    deadline_at: datetime
    cancel_requested_at: datetime | None
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    @property
    def cancel_requested(self) -> bool:
        """「已请求取消、未必已生效」的布尔投影（设计 §4.2 快照字段）。"""
        return self.cancel_requested_at is not None


def snapshot_of(row: ChatRun) -> RunSnapshot:
    """把 ORM 行摘成快照。调用方须在 session 还能读属性时调（commit 前或 expire_on_commit=False）。"""
    return RunSnapshot(
        run_id=row.id,
        user_id=row.user_id,
        conversation_id=row.conversation_id,
        state=row.state,
        segment_no=row.segment_no,
        last_seq=row.last_seq,
        model=row.model,
        client_message_id=row.client_message_id,
        deadline_at=_as_aware(row.deadline_at),
        cancel_requested_at=_as_aware(row.cancel_requested_at) if row.cancel_requested_at else None,
        error_code=row.error_code,
        created_at=_as_aware(row.created_at),
        updated_at=_as_aware(row.updated_at),
        finished_at=_as_aware(row.finished_at) if row.finished_at else None,
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value: datetime) -> datetime:
    """naive 时间戳按 UTC 补齐时区：真库 TIMESTAMPTZ 回来是 aware，测试 sqlite 回来是 naive，
    统一成 aware 才不会在 deadline 比较处炸（两种存储读到的都是 UTC 墙钟）。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


# ---------------------------------------------------------------------
# Redis 事件日志（设计 §3.3）：List，seq 从 1 起等于下标 +1，单生产者 RPUSH
# ---------------------------------------------------------------------
def events_key(run_id: str) -> str:
    """事件 List 的键：`{redis_key_prefix}:chat_run:{run_id}:events`（前缀风格同 inflight）。"""
    return f"{settings.redis_key_prefix}:chat_run:{run_id}:events"


def _followers_key(run_id: str) -> str:
    return f"{settings.redis_key_prefix}:chat_run:{run_id}:followers"


def _events_ttl_seconds(deadline_at: datetime, *, now: datetime) -> int:
    """活跃期键的 TTL：到「deadline + 保留期」为止，每次 append 顺带刷新，防中途过期（§3.3）。"""
    remaining = int((deadline_at - now).total_seconds())
    return max(60, remaining + int(settings.chat_background_run_event_retention_seconds))


async def events_length(run_id: str) -> int:
    """当前 List 长度 = 最后一个事件的 seq（seq=下标+1）。"""
    return int(await get_redis().llen(events_key(run_id)))


def _decode_payload(value: bytes | str) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


async def read_events_after(
    run_id: str, after_seq: int, *, limit: int = FOLLOW_READ_BATCH_EVENTS
) -> list[tuple[int, str]]:
    """读 seq 大于 `after_seq` 的存量事件：下标即 seq-1，故 LRANGE 起点就是 `after_seq`。

    返回 `[(seq, payload_json)]`，payload 是事件的 `model_dump_json()` 原文、与实时流同形。
    """
    raw = await get_redis().lrange(events_key(run_id), after_seq, after_seq + limit - 1)
    return [(after_seq + index + 1, _decode_payload(item)) for index, item in enumerate(raw)]


async def acquire_follower(run_id: str) -> bool:
    """占一个续看连接名额（设计 §5.1：单 run 上限默认 3，超限回 429）。

    计数键的 TTL 只在第一个连接时设总窗（时限+保留期+余量）：计数靠连接结束时的 DECR 归还，
    进程死掉时靠这个 TTL 兜底回收（与 inflight 计数同一套思路）。
    """
    client = get_redis()
    key = _followers_key(run_id)
    count = int(await client.incr(key))
    if count == 1:
        ttl = (
            int(settings.chat_background_run_max_seconds)
            + int(settings.chat_background_run_event_retention_seconds)
            + 3600
        )
        await client.expire(key, ttl)
    if count > settings.chat_background_run_max_followers:
        await client.decr(key)
        return False
    return True


async def release_follower(run_id: str) -> None:
    """归还续看名额；减到零以下或读不到都按「删键」收口，重复归还不会锁死连接数。"""
    client = get_redis()
    key = _followers_key(run_id)
    remaining = int(await client.decr(key))
    if remaining <= 0:
        await client.delete(key)


# ---------------------------------------------------------------------
# run 行读写：短命 session、条件 UPDATE 抢状态（设计 §3.2）
# ---------------------------------------------------------------------
async def _fetch_row(
    session: Any,  # noqa: ANN401 - AsyncSession（fake 会话同样 duck-type 进来）
    run_id: str,
    *,
    user_id: uuid.UUID | None = None,
) -> ChatRun | None:
    stmt = select(ChatRun).where(ChatRun.id == run_id)
    if user_id is not None:
        stmt = stmt.where(ChatRun.user_id == user_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _transition(
    run_id: str,
    *,
    from_state: str,
    to_state: str,
    values: dict[str, Any] | None = None,
) -> bool:
    """条件迁移：`UPDATE ... WHERE id=? AND state=<期望>`，rowcount 是「谁抢到了」的唯一裁决。"""
    async with async_session_maker() as session:
        result = await session.execute(
            update(ChatRun)
            .where(ChatRun.id == run_id, ChatRun.state == from_state)
            .values(state=to_state, updated_at=_now(), **(values or {}))
        )
        # execute 对 UPDATE 回 CursorResult（带 rowcount），cast 只为类型检查器。
        won = cast(CursorResult[Any], result).rowcount == 1
        await session.commit()
    return won


async def _expire_waiting_approval_if_stale(
    session: Any,  # noqa: ANN401
    row: ChatRun,
    *,
    now: datetime,
) -> bool:
    """审批回执窗（`approval_token_ttl_seconds`，设计 §4.4 一期保持 900s）过后，把停在
    `waiting_approval` 的 run 机会式转 `paused`。常驻清扫是二期（§5.5）；
    一期在读路径上顺手做这一次 CAS，不另起循环。返回是否发生了迁移。"""
    if row.state != "waiting_approval":
        return False
    stale_before = now - timedelta(seconds=int(settings.approval_token_ttl_seconds))
    if _as_aware(row.updated_at) > stale_before:
        return False
    result = await session.execute(
        update(ChatRun)
        .where(ChatRun.id == row.id, ChatRun.state == "waiting_approval")
        .values(state="paused", updated_at=now, error_code=_ERROR_CODE_APPROVAL_EXPIRED)
    )
    return result.rowcount == 1


async def _fail_stale_paused(session: Any, user_id: uuid.UUID, *, now: datetime) -> None:  # noqa: ANN401
    """建新 run 前的机会式清扫：停在 `paused` 且又过了一个回执窗的 run 已无任何续跑可能，
    按设计 §3.2 的 `paused → failed`（恢复窗口过期）判终态，腾出每用户一个在途的名额。
    没有它、一期又没有取消端点，审批过期一次就把这个用户永久堵死（已知缺口到二期取消链路）。"""
    stale_before = now - timedelta(seconds=int(settings.approval_token_ttl_seconds))
    rows = (
        (
            await session.execute(
                select(ChatRun).where(
                    ChatRun.user_id == user_id,
                    ChatRun.state == "paused",
                )
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if _as_aware(row.updated_at) > stale_before:
            continue
        await session.execute(
            update(ChatRun)
            .where(ChatRun.id == row.id, ChatRun.state == "paused")
            .values(
                state="failed",
                updated_at=now,
                finished_at=now,
                error_code=_ERROR_CODE_APPROVAL_EXPIRED,
            )
        )


async def get_owned_run(run_id: str, user_id: uuid.UUID) -> RunSnapshot:
    """按 `(id, user_id)` 双条件取行，不属于与不存在一样抛 `RunNotFoundError`（端点统一 404）。"""
    now = _now()
    async with async_session_maker() as session:
        row = await _fetch_row(session, run_id, user_id=user_id)
        if row is None:
            raise RunNotFoundError(run_id)
        if await _expire_waiting_approval_if_stale(session, row, now=now):
            await session.commit()
            row = await _fetch_row(session, run_id, user_id=user_id)
            if row is None:  # 并发删除的极窄窗口：按不存在处理，与双查口径一致
                raise RunNotFoundError(run_id)
        return snapshot_of(row)


async def list_active_runs(
    user_id: uuid.UUID,
    *,
    conversation_id: str | None = None,
) -> list[RunSnapshot]:
    """自己的在途 run 列表（刷新恢复入口，设计 §4 的 `?state=active` 与 §7.2）：只回
    queued/running/waiting_approval/paused。顺带机会式转掉过期的 waiting 行。"""
    now = _now()
    async with async_session_maker() as session:
        stmt = (
            select(ChatRun)
            .where(ChatRun.user_id == user_id, ChatRun.state.in_(CHAT_RUN_ACTIVE_STATES))
            .order_by(ChatRun.created_at.desc())
        )
        if conversation_id:
            stmt = stmt.where(ChatRun.conversation_id == conversation_id)
        rows = list((await session.execute(stmt)).scalars().all())
        changed = False
        for row in rows:
            changed = await _expire_waiting_approval_if_stale(session, row, now=now) or changed
        if changed:
            await session.commit()
            rows = list((await session.execute(stmt)).scalars().all())
        return [snapshot_of(row) for row in rows]


async def find_resume_target(user_id: uuid.UUID, run_id: str | None) -> RunSnapshot | None:
    """审批续跑时找到要绑的 run 行（一期最小接法，见 `ChatRequest.run_id` 的说明）：

    - 带了 `run_id`：按 `(id, user_id)` 查，查不到抛 `RunNotFoundError`（不静默降级——
      客户端明说绑哪一个却绑不上，继续跑别的行等于替用户做决定）；
    - 没带：每用户至多一个在途 run，回退到那唯一一行（且必须是 `waiting_approval` 才算续跑目标）；
    - 没找到续跑目标返回 `None`，由端点层走现行同步路径（灰度切换中途的在途轮次不丢）。
    """
    if run_id is not None:
        return await get_owned_run(run_id, user_id)
    now = _now()
    async with async_session_maker() as session:
        rows = list(
            (
                await session.execute(
                    select(ChatRun)
                    .where(ChatRun.user_id == user_id, ChatRun.state.in_(CHAT_RUN_ACTIVE_STATES))
                    .order_by(ChatRun.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        changed = False
        for row in rows:
            changed = await _expire_waiting_approval_if_stale(session, row, now=now) or changed
        if changed:
            await session.commit()
            rows = list(
                (
                    await session.execute(
                        select(ChatRun)
                        .where(ChatRun.user_id == user_id, ChatRun.state.in_(CHAT_RUN_ACTIVE_STATES))
                        .order_by(ChatRun.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
        for row in rows:
            if row.state == "waiting_approval":
                return snapshot_of(row)
    return None


async def _fetch_active_snapshot(user_id: uuid.UUID) -> RunSnapshot | None:
    async with async_session_maker() as session:
        row = (
            await session.execute(
                select(ChatRun)
                .where(ChatRun.user_id == user_id, ChatRun.state.in_(CHAT_RUN_ACTIVE_STATES))
                .order_by(ChatRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return snapshot_of(row) if row is not None else None


async def create_run_row(
    *,
    user_id: uuid.UUID,
    conversation_id: str | None,
    model_key: str | None,
    client_message_id: str | None,
) -> RunSnapshot:
    """插入 `queued` 行：deadline 在此算定（`now + chat_background_run_max_seconds`，设计 §5.2）。

    撞上部分唯一索引（该用户已有在途 run）抛 `ActiveRunConflictError`，携带在途行快照供端点
    回 409 时附带说明——判断在库层谓词，不在「先查后写」（查到空也可能被并发插入顶掉）。
    """
    now = _now()
    deadline = now + timedelta(seconds=int(settings.chat_background_run_max_seconds))
    row = ChatRun(
        id=new_run_id(),
        user_id=user_id,
        conversation_id=conversation_id,
        state="queued",
        segment_no=1,
        last_seq=0,
        model=model_key,
        client_message_id=client_message_id,
        deadline_at=deadline,
        created_at=now,
        updated_at=now,
    )
    try:
        async with async_session_maker() as session:
            await _fail_stale_paused(session, user_id, now=now)
            session.add(row)
            await session.flush()
            snapshot = snapshot_of(row)
            await session.commit()
    except IntegrityError:
        active = await _fetch_active_snapshot(user_id)
        raise ActiveRunConflictError(active) from None
    return snapshot


# ---------------------------------------------------------------------
# 沙箱硬顶双 cap（设计 §5.2）：deadline 只收窄不放宽
# ---------------------------------------------------------------------
async def _narrow_deadline_by_sandbox_cap(
    run_id: str,
    user_id: uuid.UUID,
    effective_deadline: datetime,
) -> datetime:
    """读当前活跃租约的 `hard_expires_at`，比 run deadline 早就把行上的 deadline 收窄到它并回新值。

    租约此时不存在（还没起机器）就不动——第一个工具调用建机后、flush 或分片复核时会再收窄。
    读取失败只记警告：双 cap 是上界保护不是正确性前提，机器先于 run 到期时工具层有既有降级。
    """
    candidate: datetime | None = None
    try:
        from app.services.sandbox.lease import get_active_lease

        async with async_session_maker() as session:
            lease = await get_active_lease(session, user_id=user_id)
            if lease is not None and lease.hard_expires_at is not None:
                candidate = _as_aware(lease.hard_expires_at)
    except Exception:  # noqa: BLE001 - 复核失败不掐断生成，只告警（见 docstring）
        logger.warning("run %s 复核沙箱硬顶失败，本轮不收窄 deadline", run_id, exc_info=True)
        return effective_deadline
    if candidate is None or candidate >= effective_deadline:
        return effective_deadline
    try:
        async with async_session_maker() as session:
            await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.deadline_at > candidate)
                .values(deadline_at=candidate, updated_at=_now())
            )
            await session.commit()
    except Exception:  # noqa: BLE001 - 写窄失败同上：不掐断生成
        logger.warning("run %s 收窄 deadline 到沙箱硬顶失败", run_id, exc_info=True)
        return effective_deadline
    return candidate


# ---------------------------------------------------------------------
# 本进程观看者扇出：初始观看流（/api/chat 灰度路径的 SSE 本体）
# ---------------------------------------------------------------------
#: run_id -> 本进程内等着看这个 run 的队列集合。executor 每条事件 append 成功后扇给一份；
#: 跨进程的观看者不归这里、走续看端点的 Redis 轮询（设计 §6.2）。队列无界是刻意的：
#: 观看者就是当前 HTTP 连接的发送速度，慢到积压说明连接已死、摘队列在断开时发生。
_subscribers: dict[str, set[asyncio.Queue[tuple[int, str] | None]]] = {}


def subscribe_run(run_id: str) -> asyncio.Queue[tuple[int, str] | None]:
    """登记一个观看者并返回它的队列。元组 `(seq, payload)`，segment 结束时收到 `None` 哨兵。"""
    queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
    _subscribers.setdefault(run_id, set()).add(queue)
    return queue


def unsubscribe_run(run_id: str, queue: asyncio.Queue[tuple[int, str] | None]) -> None:
    """摘掉观看者（客户端断开时调用）：只摘队列，executor 任务不受任何影响——这正是解耦点。"""
    queues = _subscribers.get(run_id)
    if queues is None:
        return
    queues.discard(queue)
    if not queues:
        _subscribers.pop(run_id, None)


def _fanout(run_id: str, item: tuple[int, str] | None) -> None:
    for queue in list(_subscribers.get(run_id, ())):
        queue.put_nowait(item)


# ---------------------------------------------------------------------
# detached segment 任务的登记：强引用防被 GC（asyncio 只弱引用任务）
# ---------------------------------------------------------------------
_segment_tasks: dict[str, asyncio.Task] = {}


def segment_task_for(run_id: str) -> asyncio.Task | None:
    """取某个 run 的 segment 任务（测试等待收尾用）。"""
    return _segment_tasks.get(run_id)


def _spawn_segment_task(run_id: str, coro: Any) -> asyncio.Task:  # noqa: ANN401 - 协程对象
    task = asyncio.create_task(coro, name=f"chat-run-{run_id}")
    _segment_tasks[run_id] = task

    def _cleanup(_done: asyncio.Task, rid: str = run_id, ref: asyncio.Task | None = task) -> None:
        if _segment_tasks.get(rid) is ref:
            _segment_tasks.pop(rid, None)

    task.add_done_callback(_cleanup)
    return task


def _segment_event_source(
    snapshot: Any,  # noqa: ANN401 - ChatModelSnapshot（鸭子类型，免为测试替身引模型模块）
    request: ChatRequest,
    *,
    user_id: uuid.UUID,
    total_budget_seconds: float,
) -> AsyncIterator[ChatEvent]:
    """构造一个 segment 的事件源：原样走既有 `stream_chat_events`，只多传总预算参数。

    作用域注入照旧由 `stream_chat_events` 自己在生成器内完成（`cache_scope`/`sandbox_scope`/
    `tool_audit_scope` 都在它内部开），detached 任务只是把它在新上下文里迭代——`create_task`
    复制的是创建时刻的上下文，而这三个作用域的注入点在生成器内部而非请求处理器，所以不依赖
    工厂时刻的上下文快照（由测试钉住沙箱/审计作用域在 detached 任务里不丢）。
    """
    return stream_chat_events(
        snapshot,
        request.messages,
        reasoning_effort=request.reasoning_effort,
        context_anchor=request.context_anchor,
        cache_scope_key=str(user_id),
        user_id=user_id,
        session_id=request.session_id,
        approvals=request.approvals,
        approval_token=request.approval_token,
        approval_reasons=request.approval_reasons,
        sync_head=request.sync_head,
        permissions=request.permissions,
        total_budget_seconds=total_budget_seconds,
    )


async def start_segment(
    run_id: str,
    *,
    snapshot: Any,  # noqa: ANN401 - ChatModelSnapshot
    request: ChatRequest,
    user_id: uuid.UUID,
    from_state: str,
    segment_no: int,
    initial_seq: int,
    deadline_at: datetime,
) -> RunSnapshot:
    """把 run CAS 到 `running` 并起 detached executor 任务，返回迁移后的快照。

    CAS 失败抛 `RunStateConflictError`（附当前快照）——生产者唯一性靠这一下，不是任务亲和性。
    """
    won = await _transition(
        run_id,
        from_state=from_state,
        to_state="running",
        values={
            "segment_no": segment_no,
            "worker_id": _worker_id(),
            "error_code": None,
        },
    )
    if not won:
        raise RunStateConflictError(await get_owned_run(run_id, user_id))
    effective_deadline = await _narrow_deadline_by_sandbox_cap(run_id, user_id, _as_aware(deadline_at))
    remaining = max(0.1, (effective_deadline - _now()).total_seconds())
    event_source = _segment_event_source(
        snapshot,
        request,
        user_id=user_id,
        total_budget_seconds=remaining,
    )
    _spawn_segment_task(
        run_id,
        execute_segment(
            run_id,
            user_id=user_id,
            event_source=event_source,
            deadline_at=effective_deadline,
            initial_seq=initial_seq,
        ),
    )
    return await get_owned_run(run_id, user_id)


async def create_and_start_segment(
    *,
    user_id: uuid.UUID,
    snapshot: Any,  # noqa: ANN401 - ChatModelSnapshot
    request: ChatRequest,
) -> RunSnapshot:
    """发起一轮（设计 §4.1 的处理顺序后半）：预算/模型解析由端点先做，本函数只管建行 + 起任务。

    模型路由键取快照的 `key` 落行；无会话（`session_id` 缺失）的请求同样建行（设计 §3.1）。
    """
    row_snapshot = await create_run_row(
        user_id=user_id,
        conversation_id=request.session_id,
        model_key=getattr(snapshot, "key", None) or None,
        client_message_id=request.client_message_id,
    )
    return await start_segment(
        row_snapshot.run_id,
        snapshot=snapshot,
        request=request,
        user_id=user_id,
        from_state="queued",
        segment_no=1,
        initial_seq=0,
        deadline_at=row_snapshot.deadline_at,
    )


async def resume_approval_segment(
    *,
    run_id: str,
    user_id: uuid.UUID,
    snapshot: Any,  # noqa: ANN401 - ChatModelSnapshot
    request: ChatRequest,
) -> RunSnapshot:
    """审批续跑：把 `waiting_approval` 的 run CAS 起新 segment（设计 §4.4）。

    CAS 抢不到（别的设备已批、已转 paused、已终态）抛 `RunStateConflictError`，端点回 409 附快照。
    回执的权威验签仍在新 segment 的 `stream_chat_events` 内完成（与现行两段式同一套）；
    验签失败由 executor 把 run 转回 `waiting_approval` 带 `approval_expired`，不停在终态——
    一次性消费语义使「端点同步预验 + 段内再验」不存在干净做法（预验烧掉 `jti` 段内必失败，
    只预验不烧又要复制整段历史转换逻辑），故一期取「202 + 段内验签 + 失败回等待态」。

    TODO（二期复现设计目标）： approvals 端点同步回 422、且 run 不自动终止——停 waiting 等清扫。
    """
    current = await get_owned_run(run_id, user_id)
    if current.state != "waiting_approval":
        raise RunStateConflictError(current)
    return await start_segment(
        run_id,
        snapshot=snapshot,
        request=request,
        user_id=user_id,
        from_state="waiting_approval",
        segment_no=current.segment_no + 1,
        initial_seq=current.last_seq,
        deadline_at=current.deadline_at,
    )


# ---------------------------------------------------------------------
# executor：消费一个 segment 的事件流，落日志、扇出、盯 deadline、推状态机
# ---------------------------------------------------------------------
def _stream_error_code(event: StreamError) -> str:
    if event.code:
        return str(event.code)
    if event.message == STREAM_TIMEOUT_MESSAGE:
        return _ERROR_CODE_TIMEOUT
    return _ERROR_CODE_STREAM_ERROR


async def execute_segment(
    run_id: str,
    *,
    user_id: uuid.UUID,
    event_source: AsyncIterator[ChatEvent],
    deadline_at: datetime,
    initial_seq: int = 0,
    check_interval: float = DEADLINE_CHECK_INTERVAL_SECONDS,
) -> str:
    """跑完一个 segment：消费事件 → 写日志 → 扇观看者 → 按终态事件推 run 状态。

    返回最终 run 状态（`completed`/`failed`/`waiting_approval`）。失败关闭口径（设计 §6.4）：
    事件写不进 Redis 就中止 segment、run 判 `failed` + `error_code=event_store_unavailable`，
    不学限流降级到进程内——降级后别的进程的跟随端点是全盲的，比失败更坏。
    deadline 检查点是分片等待的每次唤醒（片长 `check_interval`，默认 2s）：到点就取消正在等的
    下一事件（shield 在任务上反复 `wait`，不能反复 `wait_for(anext)`——后者超时即取消生成器，
    现行 `_iterate_with_total_budget` 正是拿这个语义当总超时用的，见 chat_service）。
    """
    loop = asyncio.get_running_loop()
    client = get_redis()
    key = events_key(run_id)
    effective_deadline = _as_aware(deadline_at)
    seq = initial_seq
    last_flushed_seq = initial_seq
    last_flush_monotonic = loop.time()
    last_cap_check = 0.0
    pending: asyncio.Task | None = None

    final_state: str | None = None
    final_error_code: str | None = None
    saw_approval = False
    # 本段第一个事件就是验签失败的 error 事件 → 回等待态而不是失败（见模块常量说明）。
    first_event = True

    async def append_event(event: ChatEvent) -> int:
        """写一条事件进 List 并扇给观看者，返回其 seq。超限/写失败抛专用异常由外层收尾。"""
        nonlocal seq
        if seq >= int(settings.chat_background_run_max_events):
            raise _EventLogFullError(run_id)
        payload = event.model_dump_json()
        try:
            stored_length = int(await client.rpush(key, payload))
        except Exception as exc:  # noqa: BLE001 - 写失败即失败关闭（设计 §6.4）
            warn_throttled(
                "chat_run_event_store",
                f"run {run_id} 事件写入 Redis 失败，已中止该段生成（失败关闭）",
            )
            logger.warning("run %s 事件 append 失败: %s", run_id, exc)
            raise _EventStoreUnavailableError(run_id) from exc
        # 单生产者下 stored_length 就是 seq（seq=下标+1）；万一日志被外部清过，以真实长度为准，
        # 游标过期由续看端点的 410 口径处理（设计 §4.2），不在这里假装连续。
        seq = stored_length
        try:
            await client.expire(key, _events_ttl_seconds(effective_deadline, now=_now()))
        except Exception:  # noqa: BLE001 - TTL 没刷上不丢数据，只是键可能早退场；告警后继续
            warn_throttled("chat_run_event_store", f"run {run_id} 事件键 EXPIRE 刷新失败")
        _fanout(run_id, (seq, payload))
        return seq

    async def flush_progress() -> None:
        """攒批写回 last_seq（与设计 §3.3 同一写回点），顺带在节流窗外复核沙箱硬顶。"""
        nonlocal last_flushed_seq, last_flush_monotonic, effective_deadline, last_cap_check
        effective_deadline = await _narrow_deadline_by_sandbox_cap(run_id, user_id, effective_deadline)
        last_cap_check = loop.time()
        try:
            async with async_session_maker() as session:
                await session.execute(
                    update(ChatRun)
                    .where(ChatRun.id == run_id, ChatRun.state == "running")
                    .values(last_seq=seq, updated_at=_now())
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - 状态面写不进只告警：段内executor仍能收尾时重试
            warn_throttled("chat_run_state", f"run {run_id} last_seq 回写失败")
        last_flushed_seq = seq
        last_flush_monotonic = loop.time()

    async def cleanup_source() -> None:
        """停掉还在等的下一事件并关生成器：取消的任务先 gather 收尸，再 aclose 跑完生成器的 finally。"""
        nonlocal pending
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        pending = None
        aclose = getattr(event_source, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - 收尾动作不该盖住已经定好的段结局
                logger.debug("run %s 关闭事件源时出错（已忽略）", run_id, exc_info=True)

    try:
        aiter = event_source.__aiter__()
        while True:
            if pending is None:
                pending = asyncio.ensure_future(aiter.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=check_interval)
            if not done:
                # 分片唤醒：这一片没等到事件，就核对 deadline（检查点）与沙箱硬顶节流复核。
                now_mono = loop.time()
                if now_mono - last_cap_check >= SANDBOX_CAP_RECHECK_INTERVAL_SECONDS:
                    effective_deadline = await _narrow_deadline_by_sandbox_cap(run_id, user_id, effective_deadline)
                    last_cap_check = now_mono
                if _now() >= effective_deadline:
                    logger.warning("run %s 已到 deadline，segment 按超时中止", run_id)
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    pending = None
                    await append_event(StreamError(message=STREAM_TIMEOUT_MESSAGE, retryable=True))
                    final_state, final_error_code = "failed", _ERROR_CODE_TIMEOUT
                    break
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                pending = None
                break
            pending = None
            event_first = first_event
            first_event = False
            await append_event(event)

            if isinstance(event, ApprovalRequiredEvent):
                saw_approval = True
                break
            if isinstance(event, Done):
                final_state, final_error_code = "completed", None
                break
            if isinstance(event, StreamError):
                if event_first and event.message.startswith(_APPROVAL_UNVERIFIED_MESSAGE_PREFIX):
                    saw_approval = True
                    final_error_code = _ERROR_CODE_APPROVAL_EXPIRED
                    break
                final_state = "failed"
                final_error_code = _stream_error_code(event)
                break

            if (
                seq - last_flushed_seq >= LAST_SEQ_FLUSH_EVENTS
                or loop.time() - last_flush_monotonic >= LAST_SEQ_FLUSH_INTERVAL_SECONDS
            ):
                await flush_progress()
    except _EventStoreUnavailableError:
        final_state, final_error_code = "failed", _ERROR_CODE_EVENT_STORE_UNAVAILABLE
    except _EventLogFullError:
        final_state, final_error_code = "failed", _ERROR_CODE_EVENT_LOG_FULL
        logger.warning(
            "run %s 事件条数触顶（上限 %d），整段判失败不截断头部（seq=下标+1）",
            run_id,
            int(settings.chat_background_run_max_events),
        )
    except asyncio.CancelledError:
        # executor 任务本身被取消（进程停机）：尽量把行判失败留痕再上抛，收尾用 shield 挡一次取消。
        await cleanup_source()
        try:
            await asyncio.wait_for(
                asyncio.shield(
                    _transition(
                        run_id,
                        from_state="running",
                        to_state="failed",
                        values={
                            "last_seq": seq,
                            "error_code": _ERROR_CODE_WORKER_LOST,
                            "finished_at": _now(),
                        },
                    )
                ),
                timeout=5,
            )
        except Exception:  # noqa: BLE001 - 停机路径上最后的留痕，失败也不该遮蔽取消本身
            logger.debug("run %s 取消时判失败未写成", run_id, exc_info=True)
        raise
    except Exception:  # noqa: BLE001 - 事件源炸了：段结局是失败，不把异常抛给没人接的任务
        logger.exception("run %s 的 segment 事件源异常，判失败收尾", run_id)
        final_state, final_error_code = "failed", _ERROR_CODE_INTERNAL

    await cleanup_source()

    # 生成器无声结束（既不是审批停顿、也不是终态事件）：这是「中断」不是失败，
    # 补一条终态 error 事件再判 failed，与现行流中断口径一致（设计 §5.5 的文案）。
    if final_state is None and not saw_approval:
        try:
            await append_event(StreamError(message="生成意外中断，请重试", retryable=True))
            final_state, final_error_code = "failed", _ERROR_CODE_INTERRUPTED
        except _EventStoreUnavailableError:
            final_state, final_error_code = "failed", _ERROR_CODE_EVENT_STORE_UNAVAILABLE
        except _EventLogFullError:
            final_state, final_error_code = "failed", _ERROR_CODE_EVENT_LOG_FULL

    try:
        if saw_approval:
            # 先落事件（上面已 append）再迁移；迁移用 CAS，失败说明行已被别人动过，只记警告。
            won = await _transition(
                run_id,
                from_state="running",
                to_state="waiting_approval",
                values={
                    "last_seq": seq,
                    "error_code": final_error_code,
                    "finished_at": None,
                },
            )
            final_state = "waiting_approval"
            if not won:
                logger.warning("run %s 转 waiting_approval 时 CAS 未命中，行状态已被他人改变", run_id)
        else:
            assert final_state is not None  # 上面的无声结束分支已给全单结局
            won = await _transition(
                run_id,
                from_state="running",
                to_state=final_state,
                values={
                    "last_seq": seq,
                    "error_code": final_error_code,
                    "finished_at": _now() if final_state != "running" else None,
                },
            )
            if not won:
                logger.warning("run %s 转 %s 时 CAS 未命中，行状态已被他人改变", run_id, final_state)
            # 终态后把键 TTL 重置为保留窗（设计 §3.3）：best-effort，失败也只是键多活一段。
            try:
                await client.expire(key, int(settings.chat_background_run_event_retention_seconds))
            except Exception:  # noqa: BLE001
                warn_throttled("chat_run_event_store", f"run {run_id} 终态 TTL 重置失败")
    except Exception:  # noqa: BLE001 - 状态迁移失败不该让任务以未捕获异常形态死掉
        logger.exception("run %s 状态迁移失败（段已结束，行状态待清扫核对）", run_id)

    # 段结束哨兵：本进程的初始观看流到此为止（与现行「审批/终态后 SSE 自然结束」同形）。
    _fanout(run_id, None)
    return final_state or "failed"


__all__ = [
    "FOLLOW_POLL_INTERVAL_SECONDS",
    "ActiveRunConflictError",
    "RunNotFoundError",
    "RunSnapshot",
    "RunStateConflictError",
    "acquire_follower",
    "create_and_start_segment",
    "create_run_row",
    "events_key",
    "events_length",
    "execute_segment",
    "find_resume_target",
    "get_owned_run",
    "list_active_runs",
    "read_events_after",
    "release_follower",
    "resume_approval_segment",
    "segment_task_for",
    "snapshot_of",
    "start_segment",
    "subscribe_run",
    "unsubscribe_run",
]
