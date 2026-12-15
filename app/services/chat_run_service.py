"""后台 run 的服务端编排：run 行状态机、事件日志与 detached segment 执行。

设计依据 `docs/design/background-runs.md`（一期最小切片 + 二期取消/清扫）：生成从 HTTP 解耦后
由本模块的 executor 任务消费既有 `stream_chat_events`，每条事件先写 Redis List 事件日志、再扇
给本进程的初始观看者，客户端断开只摘掉观看者、不动任务。状态面在 Postgres（`chat_run` 行，
迁移走条件 UPDATE），事件面在 Redis List，任一进程的续看端点都能按 seq 读到同一份日志。

二期已落地：取消全链路（DB `cancel_requested_at` 权威 + Redis 提示键 + executor 分片检查点生效）、
worker 存活键 + 按存活判定的启动清扫与一次 TTL 延迟补扫（见 `run_worker_heartbeat` /
`sweep_orphaned_runs_on_startup` / `run_delayed_orphan_sweep`）。仍未做（见各 TODO）：
常驻清扫循环、续看 pub/sub 唤醒（跟随轮询维持）。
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

from pydantic_ai import CancellationToken
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import async_session_maker
from app.db.models.chat_run import (
    CHAT_RUN_ACTIVE_STATES,
    CHAT_RUN_TERMINAL_STATES,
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
#: 事件密集路径的守卫节流（秒）：相邻事件 < check_interval 时 `asyncio.wait` 每次都被
#: 事件叫醒，永远走不到「等超时」的取消/deadline 分支。正常流式事件可达上百条/秒，
#: 不能逐事件查 DB；每秒最多查一次 DB 的 `cancel_requested_at` 权威列与 deadline。
EVENT_GUARD_CHECK_INTERVAL_SECONDS = 1.0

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

#: worker 存活键的心跳间隔（秒）。键 TTL = 3×本值：一次写失败/事件循环短暂卡顿不会让键提前
#: 消失，连续失联超过一个 TTL 才判死。取 10s 的取舍：N 个 worker 每分钟 6N 次 SET，对 Redis
#: 是可忽略的写放大；而 worker 死后残留 run 最多滞留一个 TTL（30s）就会被下一次启动清扫看到，
#: 用户不会在重启后长时间看到一个永远 running 的旧 run。再短只是线性放大写、收益是秒级延迟。
WORKER_HEARTBEAT_INTERVAL_SECONDS = 10.0
#: 存活键 TTL：3 个心跳周期。最后一次成功写入后键还能活三拍，容忍偶发写失败与调度抖动。
WORKER_KEY_TTL_SECONDS = int(WORKER_HEARTBEAT_INTERVAL_SECONDS * 3)
#: 无 `worker_id` 老行的清扫宽限：2×键 TTL。老版本没有心跳可查，只能按 `updated_at` 判残留；
#: 宽限要覆盖「别的实例刚建好 queued 行、还没写 worker_id」的窗口，同时不能让真正的残留久留。
#: 有 `worker_id` 的行不看这个宽限——存活键缺失就是死的，长工具执行期间 `updated_at` 不动也不误判。
ORPHAN_RUN_GRACE_SECONDS = WORKER_KEY_TTL_SECONDS * 2

#: `request_cancel` 对 running 行的「取消自救」宽限（秒）：本进程没有该 run 的活任务，且拿不到
#: 可判死的 worker 存活键（无 worker_id 或 Redis 读失败）时，行 `updated_at` 早于这个宽限才
#: 把行 CAS 到 cancelled。worker 存活键明确不在（worker 已死）时不走宽限、当场收尾——崩溃前
#: 刚更新过行，第一次取消往往就落在宽限内。取 30s 与 worker 键 TTL 同量级，作无法判死时的
#: 保守兜底窗口。
UNOWNED_RUN_CANCEL_GRACE_SECONDS = 30.0

#: 终态迁移（running→completed/failed/cancelled）遇到异常时的短退避重试：首次 + 2 次重试，
#: 固定 200ms。只重试 DB 抖动/连接类异常；CAS 返回 False（输给别的迁移）不重试。
FINAL_TRANSITION_MAX_ATTEMPTS = 3
FINAL_TRANSITION_RETRY_BACKOFF_SECONDS = 0.2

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
_ERROR_CODE_CANCELLED = "cancelled_by_user"
_ERROR_CODE_WORKER_RESTARTED = "worker_restarted"

#: 取消生效时补进事件日志的终态事件文案：用户主动取消不是故障，`retryable=False` 让前端
#: 不给出「重试」按钮（既有终态渲染逻辑下，本地停止路径走 stopped 收尾；回放路径按普通
#: error 事件展示）。文案是类别短语，不带任何用户原文。
_CANCELLED_EVENT_MESSAGE = "生成已取消"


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


class _FinalTransitionRetryExhaustedError(Exception):
    """终态迁移在短退避重试耗尽后仍未写成：行保持原状态（running），留给取消自救/启动清扫。"""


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
    worker_id: str | None = None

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
        worker_id=row.worker_id,
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value: datetime) -> datetime:
    """naive 时间戳按 UTC 补齐时区：真库 TIMESTAMPTZ 回来是 aware，测试 sqlite 回来是 naive，
    统一成 aware 才不会在 deadline 比较处炸（两种存储读到的都是 UTC 墙钟）。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _worker_id() -> str:
    """本进程这一 incarnation 的 worker id：`host:pid:nonce`（上限 64 字符）。

    只带 host+pid 不够：Docker compose 里容器重启后 hostname 不变、PID 常是 1，新进程会
    拿到与已死旧进程完全相同的 id——启动清扫的 own-worker 豁免与旧存活键都会让残留
    `running` 行没人收。随机 nonce 让每次进程启动都是新身份（旧行的 worker_id 自然不与
    新 id 相等，按存活键判定）。
    """
    nonce = uuid.uuid4().hex[:8]
    stem = f"{socket.gethostname()}:{os.getpid()}"
    return f"{stem[: 64 - len(nonce) - 1]}:{nonce}"


#: 本进程的稳定标识：首次使用时生成并缓存。不能放模块导入期——`uvicorn --workers N` 的
#: fork 模式下子进程会继承父进程导入过的模块，缓存成父进程的 pid 会让所有 worker 共用一个 id
#: （心跳互相续命、清扫排除自己时连别人的行一起排除）。lifespan 在子进程里起心跳，第一次
#: 调用就发生在正确的进程上下文里；之后所有写入与判定都取同一个值。
_WORKER_ID: str | None = None


def current_worker_id() -> str:
    """取本进程 worker id（首次调用时生成并缓存）。"""
    global _WORKER_ID
    if _WORKER_ID is None:
        _WORKER_ID = _worker_id()
    return _WORKER_ID


# ---------------------------------------------------------------------
# Redis 事件日志（设计 §3.3）：List，seq 从 1 起等于下标 +1，单生产者 RPUSH
# ---------------------------------------------------------------------
def events_key(run_id: str) -> str:
    """事件 List 的键：`{redis_key_prefix}:chat_run:{run_id}:events`（前缀风格同 inflight）。"""
    return f"{settings.redis_key_prefix}:chat_run:{run_id}:events"


def _followers_key(run_id: str) -> str:
    return f"{settings.redis_key_prefix}:chat_run:{run_id}:followers"


def cancel_key(run_id: str) -> str:
    """取消提示键（设计 §4.3）：`{prefix}:chat_run:{run_id}:cancel` = `"1"`，TTL 取到 run deadline。

    它只是提示层：权威在 DB 的 `cancel_requested_at`，executor 分片检查点双查（提示键先探、
    DB 落库值兜底）。键写失败不影响取消成立——提交在前、提示在后，顺序与 sync 的
    「提交之后再唤醒」同序（`sync_service` 先例）。
    """
    return f"{settings.redis_key_prefix}:chat_run:{run_id}:cancel"


def worker_key(worker_id: str) -> str:
    """worker 存活键：`{prefix}:chat_run:worker:<worker_id>`，值 = 过期时刻（epoch 秒），TTL 见上。

    按进程而不是按 run 建键（设计 §5.5 原文是按 run）：一个 worker 可能同时只有一个 run
    （每用户一个在途），但它会连续跑多个 run，按进程建键的心跳写入量与 run 数无关，且清扫只
    关心「这个 worker 还活着吗」，不需要知道具体是哪个 run 的心跳。
    """
    return f"{settings.redis_key_prefix}:chat_run:worker:{worker_id}"


async def write_worker_heartbeat() -> None:
    """写一拍本进程存活键（best-effort）：值 = 过期时刻（epoch 秒），TTL = 3×间隔。

    单独暴露给 lifespan 在起任务前同步写一次：`create_task` 只登记协程，若不先写，理论上存在
    「本进程已开始接客、存活键还没写上」的窄窗口，别的实例恰好启动清扫就会把刚起的 run 判死。
    写失败只告警：循环会在下一拍重试，键会晚到而不是让启动失败。
    """
    worker_id = current_worker_id()
    try:
        await get_redis().set(
            worker_key(worker_id),
            str(int(_now().timestamp()) + WORKER_KEY_TTL_SECONDS),
            ex=WORKER_KEY_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 - 心跳是存活提示层，写失败不应阻断启动或让循环退出
        warn_throttled("chat_run_worker_heartbeat", f"worker {worker_id} 心跳写入失败")


async def run_worker_heartbeat(
    stop: asyncio.Event,
    *,
    interval_seconds: float = WORKER_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """常驻心跳：每 `interval_seconds` 写一次本进程存活键，`stop` 置位后退。

    循环先写再等，启动时立即发第一拍；写失败只告警并继续下一拍，最后一个成功写入的键在 TTL
    内仍然有效。优雅停机不主动删键：留一个 TTL 的缓冲，让正在收尾的 run 不被别的实例的
    下一次启动清扫立刻判死；键过期后由未来的启动清扫兜底（常驻清扫循环未做，取舍见
    `sweep_orphaned_runs_on_startup` 的 docstring）。
    """
    worker_id = current_worker_id()
    logger.info("后台 run worker 心跳启动（worker=%s 间隔=%ss）", worker_id, interval_seconds)
    while not stop.is_set():
        await write_worker_heartbeat()
        try:
            # 与 reaper/tombstone 同写法：wait_for 让停机信号立刻打断睡眠，不用等满一个间隔。
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue
    logger.info("后台 run worker 心跳已停止（worker=%s）", worker_id)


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


async def _append_terminal_error_event(run_id: str, *, message: str, retryable: bool, label: str) -> None:
    """best-effort 往事件日志尾补一条终态 error（启动清扫与取消自救共用）。

    行已在 DB 落终态，补不进只告警、不回滚（与活 executor 的收尾口径一致）。
    """
    try:
        payload = StreamError(message=message, retryable=retryable).model_dump_json()
        client = get_redis()
        await client.rpush(events_key(run_id), payload)
        await client.expire(events_key(run_id), int(settings.chat_background_run_event_retention_seconds))
    except Exception:  # noqa: BLE001 - 补事件是尽力而为：行已判终态，补不进不回滚
        warn_throttled("chat_run_event_store", f"run {run_id} {label}终态事件补写失败")


#: 占续看名额：`INCR` 与补 TTL 必须在同一次脚本里完成。
#:
#: 拆成两条命令时，进程恰好在 `INCR` 之后、`EXPIRE` 之前被杀（或 `EXPIRE` 抛错），计数键就
#: **永不过期**且从 1 起算：后续归还只 `DECR` 回 1，`release_follower` 永远删不掉它，该 run
#: 永久少一个续看名额、攒满上限后一直回 429——与 inflight 的 `_ACQUIRE_SCRIPT` 是同一类泄漏。
#: TTL 是整轮总窗，只在键新建（或遇到历史泄漏的无 TTL 键）时补一次，不随每次占位续期。
_ACQUIRE_FOLLOWER_SCRIPT = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])

local count = redis.call('INCR', key)
-- 已有 TTL 的键不再续期：同一 run 的所有 follower 共用一个总窗
if redis.call('TTL', key) < 0 then
  redis.call('EXPIRE', key, ttl)
end
if count > limit then
  -- 先自增再判断，被拒的那次必须减回去，否则计数只增不减
  redis.call('DECR', key)
  return 0
end
return 1
"""


async def acquire_follower(run_id: str) -> bool:
    """占一个续看连接名额（设计 §5.1：单 run 上限默认 3，超限回 429）。

    计数键的 TTL 只在建键时设总窗（时限+保留期+余量）：计数靠连接结束时的 DECR 归还，
    进程死掉时靠这个 TTL 兜底回收（与 inflight 计数同一套思路）。
    """
    ttl = (
        int(settings.chat_background_run_max_seconds)
        + int(settings.chat_background_run_event_retention_seconds)
        + 3600
    )
    allowed = await get_redis().eval(
        _ACQUIRE_FOLLOWER_SCRIPT,
        1,
        _followers_key(run_id),
        int(settings.chat_background_run_max_followers),
        ttl,
    )
    return bool(int(allowed))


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


async def _park_waiting_approval(
    run_id: str,
    *,
    values: dict[str, Any],
) -> str:
    """把 running 行停到 `waiting_approval`，但不吞掉同窗口落地的取消意图。

    返回三种结局：`parked`（停车成功）、`cancelled`（取消在这场停车之前已受理）、
    `lost`（行已被别的迁移推走）。

    竞态：事件循环里的取消检查只发生在 append 之前，命中 `ApprovalRequiredEvent` 后直接 break，
    随后无条件 CAS `running→waiting_approval`。用户恰在审批卡出现后点取消，`request_cancel`
    对 running 行只写 `cancel_requested_at`（没有活任务才直接落终态），而本 executor 正是那个
    「活任务」——意图落库、202 已返回，却再没有任何代码消费它，run 停在等待态直到机会式过期
    （约 30 分钟后才转 paused）。所以停车 CAS 必须要求 `cancel_requested_at IS NULL`：抢输了
    就说明取消先到，直接落 `cancelled` 终态。
    """
    async with async_session_maker() as session:
        result = await session.execute(
            update(ChatRun)
            .where(
                ChatRun.id == run_id,
                ChatRun.state == "running",
                ChatRun.cancel_requested_at.is_(None),
            )
            .values(state="waiting_approval", updated_at=_now(), **values)
        )
        won = cast(CursorResult[Any], result).rowcount == 1
        await session.commit()
    if won:
        return "parked"
    async with async_session_maker() as session:
        row = (
            await session.execute(select(ChatRun.state, ChatRun.cancel_requested_at).where(ChatRun.id == run_id))
        ).first()
    if row is not None and row.state == "running" and row.cancel_requested_at is not None:
        return "cancelled"
    return "lost"


async def _transition_final_with_retry(
    run_id: str,
    *,
    to_state: str,
    values: dict[str, Any],
) -> bool:
    """把 running 行迁到终态，异常时短退避重试；CAS 返回 False（输给别的迁移）不重试。

    终态迁移是 run 行的唯一出口：收尾瞬间的 DB 抖动/连接池耗尽若只试一次，行会永远停在
    running（单进程下没有后续清扫会修它），该用户被每用户唯一索引永久挡住。只对异常重试，
    因为 False 表示行已被另一个迁移推走（取消/清扫先赢），再试也没有意义。重试耗尽记一条
    含 run_id 与目标状态的 error，行保持 running 交由 `request_cancel` 的取消自救或启动清扫。
    """
    last_exc: Exception | None = None
    for attempt in range(1, FINAL_TRANSITION_MAX_ATTEMPTS + 1):
        try:
            return await _transition(run_id, from_state="running", to_state=to_state, values=values)
        except Exception as exc:  # noqa: BLE001 - 收尾路径不把异常抛给没人接的 detached 任务
            last_exc = exc
            if attempt >= FINAL_TRANSITION_MAX_ATTEMPTS:
                break
            logger.warning(
                "run %s 终态迁移到 %s 第 %d/%d 次异常，%.0fms 后重试: %s",
                run_id,
                to_state,
                attempt,
                FINAL_TRANSITION_MAX_ATTEMPTS,
                FINAL_TRANSITION_RETRY_BACKOFF_SECONDS * 1000,
                exc,
            )
            await asyncio.sleep(FINAL_TRANSITION_RETRY_BACKOFF_SECONDS)
    logger.error(
        "run %s 终态迁移到 %s 重试耗尽（%d 次尝试），行保持 running",
        run_id,
        to_state,
        FINAL_TRANSITION_MAX_ATTEMPTS,
        exc_info=last_exc,
    )
    raise _FinalTransitionRetryExhaustedError(run_id) from last_exc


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


async def _reclaim_stale_waiting_approval(
    session: Any,  # noqa: ANN401
    user_id: uuid.UUID,
    *,
    now: datetime,
) -> None:
    """建新 run 前抢回占着唯一名额的过期审批行：审批回执已过期，且一期没有
    `paused → running` 的续跑路径，留在 `waiting_approval` 只会一直挡住该用户，故直接判
    终态 `failed`（`approval_expired`）。新 run 明确需要名额，不再等读路径那个额外的
    `paused` 窗口；读路径的 `waiting_approval → paused` 行为保持不变。"""
    stale_before = now - timedelta(seconds=int(settings.approval_token_ttl_seconds))
    await session.execute(
        update(ChatRun)
        .where(
            ChatRun.user_id == user_id,
            ChatRun.state == "waiting_approval",
            ChatRun.updated_at <= stale_before,
        )
        .values(
            state="failed",
            updated_at=now,
            finished_at=now,
            error_code=_ERROR_CODE_APPROVAL_EXPIRED,
        )
    )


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


async def _write_cancel_hint(run_id: str, deadline_at: datetime, *, now: datetime) -> None:
    """提交后写取消提示键（best-effort）：写不进只告警，DB 权威兜底让 executor 在分片点查到。"""
    try:
        ttl = max(60, int((_as_aware(deadline_at) - now).total_seconds()))
        await get_redis().set(cancel_key(run_id), "1", ex=ttl)
    except Exception:  # noqa: BLE001 - 提示层失败不应让已落库的取消意图回滚成错误
        warn_throttled(
            "chat_run_cancel_hint", f"run {run_id} 取消提示键写入失败（DB 意图已落库，executor 分片点双查兜底）"
        )


async def _cancel_unowned_running(run_id: str, snapshot: RunSnapshot, *, now: datetime) -> bool:
    """取消自救：本进程没有该 run 的活任务时，按 worker 存活判定把 running 直接落 cancelled。

    `running` 的正常收尾由 executor 在分片检查点消费取消意图；executor 已不在（进程死、
    优雅停机恰好取消在收尾迁移上、或终态迁移重试耗尽）时没人消费意图，行会永远 running，
    该用户被每用户唯一索引永久挡住。这里只在确认「本进程没有活任务」后动手，有活任务时
    行为完全不变（等 executor 自己收尾）。迁移仍是 CAS，输给别的迁移就停手。

    无本地活任务时先看 worker 存活键：键明确不在（worker 已死）就当场收尾，不受
    `updated_at` 宽限限制——重启后第一次取消常落在崩溃前刚更新的行上，旧宽限会把它挡掉
    并让意图永远没人消费。存活键还在=别的实例还活着，等它自己消费；读失败/无 worker_id
    不能证明死亡，才退回原 `updated_at` 宽限。
    """
    task = _segment_tasks.get(run_id)
    if task is not None and not task.done():
        return False
    worker_dead = False
    if snapshot.worker_id and snapshot.worker_id != current_worker_id():
        alive = await _worker_is_alive(snapshot.worker_id)
        if alive is True:
            return False
        worker_dead = alive is False
    if not worker_dead and _as_aware(snapshot.updated_at) > now - timedelta(
        seconds=UNOWNED_RUN_CANCEL_GRACE_SECONDS
    ):
        return False
    try:
        won = await _transition(
            run_id,
            from_state="running",
            to_state="cancelled",
            values={"error_code": _ERROR_CODE_CANCELLED, "finished_at": now},
        )
    except Exception:  # noqa: BLE001 - 自救失败保持现状，启动清扫兜底
        logger.warning("run %s 取消自救的终态迁移失败，保持 running", run_id, exc_info=True)
        return False
    if not won:
        return False
    await _append_terminal_error_event(
        run_id,
        message=_CANCELLED_EVENT_MESSAGE,
        retryable=False,
        label="取消自救",
    )
    logger.info(
        "run %s 无活任务且%s，直接判 cancelled",
        run_id,
        " worker 已死" if worker_dead else f"超过取消宽限 {UNOWNED_RUN_CANCEL_GRACE_SECONDS:.0f}s",
    )
    return True


async def request_cancel(run_id: str, user_id: uuid.UUID) -> RunSnapshot:
    """请求取消一个 run（设计 §4.3），返回提交后的快照；不属于/不存在抛 `RunNotFoundError`（端点 404）。

    状态语义按 §3.2/§4.3，本批的裁决是：

    - `running`：DB 只记意图（`cancel_requested_at` 条件更新，仅当还没记过时）+ 提交后写 Redis
      提示键；状态保持 `running`，快照里 `cancel_requested=true` 就是「已受理、run 将收尾」。
      executor 在下一个分片检查点（与 deadline 检查同一处，不另起轮询）中止当前 segment 并把行
      落 `cancelled` 终态。分片之间正在跑的单条工具调用不会被立即掐断——取消调的只是
      `CancellationToken` 与生成器收尾，沙箱命令进程按既有语义在容器里跑完，不在本批改动；
      若本进程没有该 run 的活任务：worker 存活键不在（worker 已死），或行 `updated_at` 已早于
      取消宽限（`UNOWNED_RUN_CANCEL_GRACE_SECONDS`，无 worker_id/读不到存活键时的保守兜底），
      说明 executor 已不在、意图没人消费，同一次调用直接 CAS 到 `cancelled` 并补终态事件；
    - `queued`/`waiting_approval`/`paused`：无 segment 在跑，直接条件迁移落 `cancelled` 终态
      （`error_code=cancelled_by_user`，只存类别不存原文）。`queued` 的 CAS 输给起任务方时
      按输者重读处理（下条）；
    - 已终态（`completed`/`failed`/`cancelled`）：幂等返回当前快照，不报错——前端停止键连点
      不该炸。与 approvals 的竞态靠 CAS 定序：谁的条件更新先把行推离前态谁赢；取消先落终态时
      后到的续跑在 `resume_approval_segment` 抢不到 `waiting_approval → running`，回 409。

    竞态处理：每轮先在短命 session 里双查行再条件更新，rowcount 是唯一裁决；抢不到就重读行
    按新状态再判一轮（至多三轮），三轮都抢不到最终回当前快照而不是抛错——取消是幂等动作，
    「别人刚把行推走」对调用方等价于「已经不是我能取消的那个状态了」。
    """
    for _attempt in range(3):
        now = _now()
        async with async_session_maker() as session:
            row = await _fetch_row(session, run_id, user_id=user_id)
            if row is None:
                raise RunNotFoundError(run_id)
            state = row.state
            current = snapshot_of(row)  # commit 后行属性可能过期，先摘快照、用快照字段推进
            if state in CHAT_RUN_TERMINAL_STATES:
                return current
            if state == "running":
                if row.cancel_requested_at is not None:
                    # 已受理过：幂等。顺手重写提示键（首写失败/键已过期时让 executor 更快探到）。
                    await _write_cancel_hint(run_id, current.deadline_at, now=now)
                    await _cancel_unowned_running(run_id, current, now=now)
                    return await get_owned_run(run_id, user_id)
                result = await session.execute(
                    update(ChatRun)
                    .where(
                        ChatRun.id == run_id,
                        ChatRun.user_id == user_id,
                        ChatRun.state == "running",
                        ChatRun.cancel_requested_at.is_(None),
                    )
                    .values(cancel_requested_at=now, updated_at=now)
                )
                won = cast(CursorResult[Any], result).rowcount == 1
                await session.commit()
                if won:
                    # 提示在提交之后（sync 先例同序）：executor 不会探到还没落库的意图。
                    await _write_cancel_hint(run_id, current.deadline_at, now=now)
                    # 意图落库后确认本进程有没有 executor 会消费它；没有且行已过宽限就当场收尾。
                    await _cancel_unowned_running(run_id, current, now=now)
                    return await get_owned_run(run_id, user_id)
                continue
            # queued / waiting_approval / paused：无活任务，直接落终态（CAS 与续跑抢同一行）。
            result = await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.user_id == user_id, ChatRun.state == state)
                .values(
                    state="cancelled",
                    cancel_requested_at=current.cancel_requested_at or now,
                    error_code=_ERROR_CODE_CANCELLED,
                    finished_at=now,
                    updated_at=now,
                )
            )
            won = cast(CursorResult[Any], result).rowcount == 1
            await session.commit()
            if won:
                await _write_cancel_hint(run_id, current.deadline_at, now=now)
                return await get_owned_run(run_id, user_id)
            # CAS 输了：行刚被别的写者推走（续跑起 segment、或同用户另一路取消已落终态），重读再判。
    return await get_owned_run(run_id, user_id)


#: `request_cancel` 的同义名：端点层按动词读法不同环境叫法不一，两边都留着导出面免得调用方猜。
cancel_run = request_cancel


async def _worker_is_alive(worker_id: str) -> bool | None:
    """查 worker 存活键：True=键在，False=键已过期，None=Redis 读失败（不能证明死亡）。

    读失败按「未知」处理而不是「死」：清扫是维护动作，宁可漏扫一轮（残留行下次启动或未来的
    常驻循环再收）也不能因为 Redis 瞬时故障把别的实例正在跑的 run 判失败。
    """
    try:
        return bool(await get_redis().exists(worker_key(worker_id)))
    except Exception:  # noqa: BLE001 - 见 docstring：无法证明死亡时保守跳过
        warn_throttled("chat_run_worker_liveness", f"worker {worker_id} 存活键读取失败，本轮不判死")
        return None


async def sweep_orphaned_runs_on_startup(*, now: datetime | None = None) -> int:
    """启动清扫：按 worker 存活键判死上次进程留下的非终态 run（设计 §5.5 的启动一次落法）。

    非 `paused` 行的判定（先取 `state IN (queued, running, waiting_approval, paused)`，再逐行）：

    - `worker_id` 为空（老版本/刚建好、还没起 segment）：没有心跳可查，只按 `updated_at`
      宽限判——早于 `ORPHAN_RUN_GRACE_SECONDS`（2×键 TTL）才视为残留，宽限内可能是别的实例
      刚建好 `queued` 行、马上要写 worker_id；
    - `worker_id` 非空：查 Redis 存活键。键在=worker 活着（长工具执行期间 `updated_at` 不动
      也不误判），跳过；键不在=worker 已死，判 `failed`；Redis 读失败=不能证明死亡，跳过并告警。
      `worker_id` 不设「等于本进程」的豁免：id 带每进程随机 nonce，同 host 同 PID 的重启也
      是新 id；启动清扫在接客前跑，此刻本进程还没有任何 segment 任务，不可能有本 id 的
      合法行留下。

    `paused` 不走存活键：它按既有机会式口径处置（与 `_fail_stale_paused` 同一回执窗、同一
    `error_code=approval_expired`，不另发明第二套）——只有又过了一个回执窗的才判 `failed`，
    窗口内的原样留着。已终态行不碰。判 `failed` 的补一条终态 error 事件进日志（best-effort，
    写不进只告警；对 `paused` 不补，它本来就没有活跃观看者）。所有迁移仍走条件 UPDATE
    （`WHERE id=? AND state=<读到的值>`），与原 executor 真活着时的收尾之间只有一个赢家，
    手慢的一方按 rowcount 停手。

    **取舍：只做启动清扫（加一次 TTL 后延迟补扫），不做常驻清扫循环。** 常驻循环需要额外的
    状态协调（多实例下谁负责扫、扫的间隔与宽限如何避免与滚动发布叠加误杀），本轮不扩大
    范围；因此 worker 死后其残留 run 最多要等到下一次任意实例启动、且存活键 TTL 已过，才会
    判 `failed`。启动那一次看不到「刚崩、旧心跳键还在 TTL 内」的行，由
    `run_delayed_orphan_sweep` 在 `WORKER_KEY_TTL_SECONDS` 之后再扫一遍兜底。本函数只在
    lifespan 接客前调用：启动时本进程还没有 segment 任务，不存在误杀自己的窗口。

    返回本次清扫的行数。
    """
    moment = now or _now()
    paused_stale_before = moment - timedelta(seconds=int(settings.approval_token_ttl_seconds))
    orphan_stale_before = moment - timedelta(seconds=ORPHAN_RUN_GRACE_SECONDS)
    worker_liveness: dict[str, bool | None] = {}
    async with async_session_maker() as session:
        rows = list(
            (
                await session.execute(
                    select(ChatRun).where(ChatRun.state.in_(("queued", "running", "waiting_approval", "paused")))
                )
            )
            .scalars()
            .all()
        )
        candidates: list[tuple[str, str]] = []
        for row in rows:
            if row.state == "paused":
                if _as_aware(row.updated_at) <= paused_stale_before:
                    candidates.append((row.id, row.state))
                continue
            if not row.worker_id:
                # 老行/未写 worker_id：没有心跳可查，只能按宽限兜底（宽限内不碰）。
                if _as_aware(row.updated_at) <= orphan_stale_before:
                    candidates.append((row.id, row.state))
                continue
            if row.worker_id not in worker_liveness:
                # 同一 worker 可能有多行（不同用户），一次清扫只查一次键。
                worker_liveness[row.worker_id] = await _worker_is_alive(row.worker_id)
            if worker_liveness[row.worker_id] is False:
                candidates.append((row.id, row.state))
        swept_ids: list[str] = []
        for run_id, state in candidates:
            result = await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.state == state)
                .values(
                    state="failed",
                    error_code=_ERROR_CODE_APPROVAL_EXPIRED if state == "paused" else _ERROR_CODE_WORKER_RESTARTED,
                    finished_at=moment,
                    updated_at=moment,
                )
            )
            if cast(CursorResult[Any], result).rowcount == 1:
                swept_ids.append(run_id)
        await session.commit()

    for run_id in swept_ids:
        state_hint = dict(candidates)[run_id]
        if state_hint == "paused":
            continue
        await _append_terminal_error_event(
            run_id,
            message="生成意外中断，请重试",
            retryable=True,
            label="启动清扫",
        )
    if swept_ids:
        logger.info("启动清扫残留后台 run: %d 个判 failed", len(swept_ids))
    return len(swept_ids)


async def run_delayed_orphan_sweep(
    stop: asyncio.Event,
    *,
    delay_seconds: float | None = None,
) -> None:
    """启动清扫的一次延迟补扫：等 worker 存活键 TTL 过后再扫一遍。

    重启发生在旧进程心跳键的 TTL 内时，`sweep_orphaned_runs_on_startup` 看到键还在，会把
    旧 worker 当成活的跳过；如果只扫这一次，那条 `running` 行就永远留着（每用户唯一索引
    会一直挡住新 run）。延迟到 TTL 之后旧键必然已过期，同一行就能被判 `failed`。

    `stop` 在 lifespan 停机时置位：等待会立刻返回，不把停机拖满一个 TTL（lifespan 负责
    等这个任务退出）。
    """
    delay = WORKER_KEY_TTL_SECONDS if delay_seconds is None else delay_seconds
    if delay > 0:
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            pass
    if stop.is_set():
        return
    try:
        swept = await sweep_orphaned_runs_on_startup()
    except Exception:  # noqa: BLE001 - 维护动作的任何故障都不该影响服务
        logger.warning("延迟清扫残留后台 run 失败（不影响服务）", exc_info=True)
        return
    if swept:
        logger.info("延迟清扫残留后台 run: %d 个判 failed", swept)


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
            await _reclaim_stale_waiting_approval(session, user_id, now=now)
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
    cancellation_token: CancellationToken | None = None,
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
        # 取消句柄透传（设计 §4.3）：executor 探到取消意图后 cancel() 中断 agent 流；
        # 沙箱命令进程不随协程消失，取消粒度仍是分段检查点（见 execute_segment）。
        cancellation_token=cancellation_token,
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
            "worker_id": current_worker_id(),
            "error_code": None,
        },
    )
    if not won:
        raise RunStateConflictError(await get_owned_run(run_id, user_id))
    effective_deadline = await _narrow_deadline_by_sandbox_cap(run_id, user_id, _as_aware(deadline_at))
    remaining = max(0.1, (effective_deadline - _now()).total_seconds())
    # 取消句柄在起 segment 时建、executor 与事件源共持一份（设计 §2.3 的现成句柄）：
    # 只有本进程的 executor 能 cancel 它，跨进程的取消意图靠 DB 权威列 + Redis 提示键传到这里。
    cancellation_token = CancellationToken()
    event_source = _segment_event_source(
        snapshot,
        request,
        user_id=user_id,
        total_budget_seconds=remaining,
        cancellation_token=cancellation_token,
    )
    _spawn_segment_task(
        run_id,
        execute_segment(
            run_id,
            user_id=user_id,
            event_source=event_source,
            deadline_at=effective_deadline,
            initial_seq=initial_seq,
            cancellation_token=cancellation_token,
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
    cancellation_token: CancellationToken | None = None,
) -> str:
    """跑完一个 segment：消费事件 → 写日志 → 扇观看者 → 按终态事件推 run 状态。

    返回最终 run 状态（`completed`/`failed`/`waiting_approval`/`cancelled`）。失败关闭口径（设计 §6.4）：
    事件写不进 Redis 就中止 segment、run 判 `failed` + `error_code=event_store_unavailable`，
    不学限流降级到进程内——降级后别的进程的跟随端点是全盲的，比失败更坏。
    deadline 检查点是分片等待的每次唤醒（片长 `check_interval`，默认 2s）：到点就取消正在等的
    下一事件（shield 在任务上反复 `wait`，不能反复 `wait_for(anext)`——后者超时即取消生成器，
    现行 `_iterate_with_total_budget` 正是拿这个语义当总超时用的，见 chat_service）。

    取消检查点与 deadline 检查点同一处（设计 §4.3 双查，不另起轮询）：每消费一条事件前先探
    Redis 提示键，长工具执行期间每次分片唤醒再查 DB 的 `cancel_requested_at` 权威列（提示键只在
    本进程提交路径上写、跨进程也写同一个键，但键写失败/已过期时 DB 兜底）。探到后先
    `cancellation_token.cancel()` 中断 agent 流，再取消等待中的下一事件、补取消终态事件、把行
    落 `cancelled`。分片之间正在跑的沙箱命令不会被立即掐断：协程取消不杀容器进程（既有语义），
    取消响应里也不承诺立即停工具（快照的 `cancel_requested=true` 就是这个意思）。
    """
    loop = asyncio.get_running_loop()
    client = get_redis()
    key = events_key(run_id)
    effective_deadline = _as_aware(deadline_at)
    seq = initial_seq
    last_flushed_seq = initial_seq
    last_flush_monotonic = loop.time()
    last_cap_check = 0.0
    last_guard_check = loop.time()
    pending: asyncio.Task | None = None

    final_state: str | None = None
    final_error_code: str | None = None
    saw_approval = False
    # 本段是否已探到取消意图并据此收尾：CancelledError 收尸分支据它区分「用户取消」与「进程死了」。
    cancel_seen = False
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

    def signal_cancel() -> None:
        """对 agent 流发取消信号：只中断框架侧的流，沙箱命令进程不在这一刀之内（见 docstring）。"""
        if cancellation_token is None:
            return
        try:
            cancellation_token.cancel()
        except Exception:  # noqa: BLE001 - 信号发不出还有 pending 取消 + aclose 两道收尾
            logger.debug("run %s 取消句柄 cancel() 失败（已忽略）", run_id, exc_info=True)

    async def cancel_hinted() -> bool:
        """Redis 提示层（设计 §4.3）：键存在即取消意图已提交（端点恒在 DB 提交后写键）。"""
        try:
            return bool(await client.exists(cancel_key(run_id)))
        except Exception:  # noqa: BLE001 - 提示层读不到不假装没有：分片点还有 DB 权威兜底
            return False

    async def cancel_requested_in_db() -> bool:
        """DB 权威层：`cancel_requested_at` 非空即已受理（跨进程的 executor 也靠这一列兜底）。"""
        try:
            async with async_session_maker() as session:
                requested_at = await session.scalar(select(ChatRun.cancel_requested_at).where(ChatRun.id == run_id))
        except Exception:  # noqa: BLE001 - 查不到意图时按「未取消」继续跑本片，下一片再查
            warn_throttled("chat_run_state", f"run {run_id} 分片点取消意图 DB 复核失败")
            return False
        return requested_at is not None

    try:
        aiter = event_source.__aiter__()
        while True:
            if pending is None:
                pending = asyncio.ensure_future(aiter.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=check_interval)
            if not done:
                # 分片唤醒：这一片没等到事件，就在同一检查点核对取消意图（DB 权威）、deadline 与沙箱硬顶节流复核。
                last_guard_check = loop.time()
                if await cancel_requested_in_db():
                    # 用户意图优先于 deadline：两刀同时到时记 cancelled 而不是 timeout。
                    cancel_seen = True
                    signal_cancel()
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    pending = None
                    await append_event(StreamError(message=_CANCELLED_EVENT_MESSAGE, retryable=False))
                    final_state, final_error_code = "cancelled", _ERROR_CODE_CANCELLED
                    break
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
            # 事件密集期（相邻事件 < check_interval）永远走不到上面的 not-done 分支：DB 的
            # cancel_requested_at 权威列与 deadline 也要在每条事件路径上查，否则只靠
            # best-effort 的 Redis 提示键（写失败/被淘汰就没有）时，已受理的取消会被
            # 接着到来的 Done 覆盖成 completed。节流到约每秒一次，不逐事件打 DB。
            now_mono = loop.time()
            if now_mono - last_guard_check >= EVENT_GUARD_CHECK_INTERVAL_SECONDS:
                last_guard_check = now_mono
                if await cancel_requested_in_db():
                    cancel_seen = True
                    signal_cancel()
                    await append_event(StreamError(message=_CANCELLED_EVENT_MESSAGE, retryable=False))
                    final_state, final_error_code = "cancelled", _ERROR_CODE_CANCELLED
                    break
                if now_mono - last_cap_check >= SANDBOX_CAP_RECHECK_INTERVAL_SECONDS:
                    effective_deadline = await _narrow_deadline_by_sandbox_cap(run_id, user_id, effective_deadline)
                    last_cap_check = now_mono
                if _now() >= effective_deadline:
                    logger.warning("run %s 已到 deadline，segment 按超时中止", run_id)
                    await append_event(StreamError(message=STREAM_TIMEOUT_MESSAGE, retryable=True))
                    final_state, final_error_code = "failed", _ERROR_CODE_TIMEOUT
                    break
            # 每条事件落日志前探提示键（设计 §4.3「每轮先查」）：事件密集期分片点（2s 无事件才唤醒）
            # 可能迟迟不触发，提示键让取消在下一条事件前生效。这条刚到的事件随之丢弃——它到达时
            # 取消已受理，继续落日志再判完成/审批会与取消终态抢同一行（CAS 定序下多半是白落）。
            if await cancel_hinted():
                cancel_seen = True
                signal_cancel()
                await append_event(StreamError(message=_CANCELLED_EVENT_MESSAGE, retryable=False))
                final_state, final_error_code = "cancelled", _ERROR_CODE_CANCELLED
                break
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
        # executor 任务本身被取消（进程停机）：尽量把行留痕再上抛，收尾用 shield 挡一次取消。
        # 若取消意图已探到（或句柄已被 cancel() 过），行落 cancelled 而不是 worker_lost——
        # 终态要诚实地区分「用户要停」与「进程死了」（设计 §4.3 末条：标志没人消费时才判失败）。
        await cleanup_source()
        user_cancelled = cancel_seen or (cancellation_token is not None and cancellation_token.cancelled)
        try:
            await asyncio.wait_for(
                asyncio.shield(
                    _transition(
                        run_id,
                        from_state="running",
                        to_state="cancelled" if user_cancelled else "failed",
                        values={
                            "last_seq": seq,
                            "error_code": _ERROR_CODE_CANCELLED if user_cancelled else _ERROR_CODE_WORKER_LOST,
                            "finished_at": _now(),
                        },
                    )
                ),
                timeout=5,
            )
        except Exception:  # noqa: BLE001 - 停机路径上最后的留痕，失败也不该遮蔽取消本身
            logger.debug("run %s 取消时判终态未写成", run_id, exc_info=True)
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
            # 先落事件（上面已 append）再迁移；停车 CAS 要求 `cancel_requested_at IS NULL`：
            # 取消恰在这条审批事件之后、停车之前落地时，抢输的那一方必须落 `cancelled`，
            # 否则意图已受理却没有 executor 会再消费，run 停在等待态。
            outcome = await _park_waiting_approval(
                run_id,
                values={
                    "last_seq": seq,
                    "error_code": final_error_code,
                    "finished_at": None,
                },
            )
            if outcome == "cancelled":
                final_state = "cancelled"
                try:
                    await append_event(StreamError(message=_CANCELLED_EVENT_MESSAGE, retryable=False))
                except _EventStoreUnavailableError:
                    final_error_code = _ERROR_CODE_EVENT_STORE_UNAVAILABLE
                except _EventLogFullError:
                    final_error_code = _ERROR_CODE_EVENT_LOG_FULL
                won = await _transition_final_with_retry(
                    run_id,
                    to_state="cancelled",
                    values={
                        "last_seq": seq,
                        "error_code": _ERROR_CODE_CANCELLED,
                        "finished_at": _now(),
                    },
                )
                if not won:
                    logger.warning("run %s 转 cancelled 时 CAS 未命中，行状态已被他人改变", run_id)
                # 与其它终态一致：落终态后把键 TTL 重置为保留窗（best-effort）。
                try:
                    await client.expire(key, int(settings.chat_background_run_event_retention_seconds))
                except Exception:  # noqa: BLE001
                    warn_throttled("chat_run_event_store", f"run {run_id} 终态 TTL 重置失败")
            else:
                final_state = "waiting_approval"
                if outcome == "lost":
                    logger.warning("run %s 转 waiting_approval 时 CAS 未命中，行状态已被他人改变", run_id)
        else:
            assert final_state is not None  # 上面的无声结束分支已给全单结局
            won = await _transition_final_with_retry(
                run_id,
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
    except _FinalTransitionRetryExhaustedError:
        # helper 已记 error（含 run_id 与目标状态）；行保持 running，交给取消自救/启动清扫。
        pass
    except Exception:  # noqa: BLE001 - 状态迁移失败不该让任务以未捕获异常形态死掉
        logger.exception("run %s 状态迁移失败（段已结束，行状态待清扫核对）", run_id)

    # 段结束哨兵：本进程的初始观看流到此为止（与现行「审批/终态后 SSE 自然结束」同形）。
    _fanout(run_id, None)
    return final_state or "failed"


__all__ = [
    "FINAL_TRANSITION_MAX_ATTEMPTS",
    "FINAL_TRANSITION_RETRY_BACKOFF_SECONDS",
    "FOLLOW_POLL_INTERVAL_SECONDS",
    "ORPHAN_RUN_GRACE_SECONDS",
    "UNOWNED_RUN_CANCEL_GRACE_SECONDS",
    "WORKER_HEARTBEAT_INTERVAL_SECONDS",
    "WORKER_KEY_TTL_SECONDS",
    "ActiveRunConflictError",
    "RunNotFoundError",
    "RunSnapshot",
    "RunStateConflictError",
    "acquire_follower",
    "cancel_key",
    "cancel_run",
    "create_and_start_segment",
    "create_run_row",
    "current_worker_id",
    "events_key",
    "events_length",
    "execute_segment",
    "find_resume_target",
    "get_owned_run",
    "list_active_runs",
    "read_events_after",
    "release_follower",
    "request_cancel",
    "resume_approval_segment",
    "run_worker_heartbeat",
    "run_delayed_orphan_sweep",
    "segment_task_for",
    "sweep_orphaned_runs_on_startup",
    "snapshot_of",
    "start_segment",
    "subscribe_run",
    "unsubscribe_run",
    "worker_key",
    "write_worker_heartbeat",
]
