"""沙箱租约的状态机、两个时钟（`last_activity` 在 DB、心跳在 Redis）与命令审计。
状态迁移只能是一条条件 UPDATE；心跳不进 DB，所以 `find_destroyable` 只给候选、全靠调用方复核。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from redis.asyncio import Redis
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import ChatRun, SandboxCommand, SandboxLease
from app.db.models.chat_run import CHAT_RUN_ACTIVE_STATES
from app.services.sandbox.base import (
    SandboxCapacityError,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
    owner_tag,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------
# 状态。取值与 DB 里的字符串一致，别改：历史行不会跟着迁移。
# ---------------------------------------------------------------------
STATE_PROVISIONING = "provisioning"
STATE_READY = "ready"
STATE_PAUSED = "paused"
STATE_DESTROYING = "destroying"
STATE_DESTROYED = "destroyed"
STATE_FAILED = "failed"
STATE_DESTROY_FAILED = "destroy_failed"

# ---------------------------------------------------------------------
# 销毁原因（写进 `destroy_reason`）
# ---------------------------------------------------------------------
DESTROY_IDLE = "idle"
DESTROY_HARD_TTL = "hard_ttl"
DESTROY_SESSION_DELETED = "session_deleted"
DESTROY_USER_BANNED = "user_banned"
DESTROY_USER_RESET = "user_reset"
#: provider 侧销毁失败。独立原因，好让「机器还在、租约说没了」被一条 SQL 捞出来。
DESTROY_ERROR = "error"
#: provider 说这台机器已经不存在（`SandboxNotFound`）：既不是用户要求的重置，也不是我们拆的。
#: 单独一个原因，运维才能把「机器自己没了」与「我们拆掉了」分开统计。
DESTROY_VANISHED = "vanished"

#: 唯一索引覆盖的状态：同一 `(user_id, session_id)` 同时最多一条；`paused` 也算活着，
#: 它随时能恢复，同一会话再建一台会让用户看到两个 workspace。
LIVE_STATES = (STATE_PROVISIONING, STATE_READY, STATE_PAUSED)

#: 未结束的状态：用于展示与容量计数。`destroying` 与 `destroy_failed` 也算——provider 确认之前
#: 那台机器的 CPU/内存还没还给节点池，按它不占容量放行会打爆节点池；`destroy_failed` 的定义恰恰是
#: 「provider 说没销毁成功」，机器一定还在跑，不计数就会「reset 失败一次 → 下一轮 exec 立刻再建
#: 一台」，同一用户两台机器、全局上限也失效。
#: 它不能并进 `LIVE_STATES`：那个谓词喂部分唯一索引（同一用户至多一台），而 `destroy_failed` 的
#: 用户必须能重建新机器（`mark_destroying` 允许从它重抢，`ensure_lease` 也不复用它）。
OPEN_STATES = (*LIVE_STATES, STATE_DESTROYING, STATE_DESTROY_FAILED)

#: `destroying` 停留多久算卡住、该重试（见 `find_destroyable`）。没有它，被硬杀留下的
#: 一行会永久吃掉该用户唯一的容量位：`mark_destroying` 抢不回来、`get_active_lease` 也不认它。
DESTROYING_STALE_SECONDS = 15 * 60

#: 心跳键前缀。不带 `settings.redis_key_prefix`：它是跨部署共享的约定（运维脚本按它捞键），
#: 而 Redis 库本身已按环境分开。
HEARTBEAT_KEY_PREFIX = "sbx:hb:"

#: 容量被「上一次销毁失败」占满时的文案（见 `_reject_if_at_capacity`）。
#: 不能复用手边唯一那句「资源已满」：它暗示「等别人用完就好」，而这里的占用者永远不会自己消失
#: （`get_active_lease` 不认 `destroy_failed`，回收循环又要等心跳过期才重试）。用户照着「资源已满」
#: 能做的只有反复重试；真正有效的是「等销毁重试」或主动 reset（reset 会把这条租约重新抢进销毁流程）。
CAPACITY_DESTROY_RETRYING_MESSAGE = "上一次执行环境销毁失败，正在重试；请稍后再试，或调用重置丢弃该环境后重建。"


@dataclass(frozen=True, slots=True)
class LeaseView:
    """租约的只读快照。
    不把 ORM 行交给上层：改一个字段就会在下次 flush 时顺手写库，绕过条件 UPDATE。
    """

    id: str
    user_id: uuid.UUID
    session_id: str
    provider: str
    provider_ref: str | None
    state: str
    artifact_uri: str | None
    #: 只给界面显示「还有多久回收」；回收判定不读它（看 `DestroyCandidate.reason`）。
    hard_expires_at: datetime | None = None
    #: 已销毁时记的原因（idle / hard_ttl / …），界面据此说清「为什么没了」而不是「坏了」。
    destroy_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CommandView:
    """命令审计的只读快照：字段与用户端响应一一对应，不带 `lease_id` 等服务端句柄。"""

    seq: int
    command: str
    exit_code: int | None
    duration_ms: int | None
    output_bytes: int | None
    output_head: str | None
    truncated: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DestroyCandidate:
    """一条回收候选：租约 + 判定时算出的销毁原因。
    原因必须随候选一起返回：`hard_expires_at` / `last_activity` 不在 `LeaseView` 里，重算会分裂 now。
    """

    lease: LeaseView
    reason: str


def new_lease_id() -> str:
    """`sbx_<32 hex>`：服务端生成的随机 id。
    不用自增：id 会进日志与告警，自增值会泄露「全站建过多少台」。
    """
    return f"sbx_{uuid.uuid4().hex}"


def _command_view(row: SandboxCommand) -> CommandView:
    return CommandView(
        seq=row.seq,
        command=row.command,
        exit_code=row.exit_code,
        duration_ms=row.duration_ms,
        output_bytes=row.output_bytes,
        output_head=row.output_head,
        truncated=row.truncated,
        created_at=row.created_at,
    )


def _view(row: SandboxLease) -> LeaseView:
    return LeaseView(
        id=row.id,
        user_id=row.user_id,
        session_id=row.session_id,
        provider=row.provider,
        provider_ref=row.provider_ref,
        state=row.state,
        artifact_uri=row.artifact_uri,
        hard_expires_at=row.hard_expires_at,
        destroy_reason=row.destroy_reason,
    )


def _error_text(exc: BaseException) -> str:
    """失败的完整描述。带上类型名：`SandboxCapacityError` 与 `RuntimeError` 的处理方式完全不同。"""
    return f"{type(exc).__name__}: {exc}"[:2_000]


# ---------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------
async def get_active_lease(session: AsyncSession, *, user_id: uuid.UUID) -> LeaseView | None:
    """该用户当前可复用的机器（每人至多一台），只看 `LIVE_STATES`——`destroying` 的机器正在被拆。
    寻址只看 `user_id`：会话共享同一台，`session_id` 只记「最后谁在用」，拿它过滤就回到一会话一台。
    """
    row = await session.scalar(
        select(SandboxLease)
        .where(SandboxLease.user_id == user_id, SandboxLease.state.in_(LIVE_STATES))
        .order_by(SandboxLease.created_at.desc())
        .limit(1)
    )
    return None if row is None else _view(row)


async def get_resettable_lease(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> LeaseView | None:
    """该用户「还能被销毁一次」的租约：活动状态 + `destroy_failed` + 卡住的 `destroying`。

    为什么不能只用 `get_active_lease`：那个口径是「能不能复用」，只认 `LIVE_STATES`。而重置要回答的是
    「有没有机器还在跑」。`destroy_failed` 的定义就是「provider 说没销毁成功」——机器一定还在跑，却既
    不在 `LIVE_STATES`（reset 会说「无需重置」）也不被回收循环重试（心跳活着就跳过），于是用户既用不了
    （`ensure_lease` 撞容量）也删不掉。卡住的 `destroying` 同理：它的 TTL 判据已经过期，说明那次销毁
    半路失联，机器同样可能还在。

    排序优先 `LIVE_STATES`：同一用户可能同时有「上一台没拆掉的 destroy_failed」和「刚建好的活动租约」，
    要重置的显然是正在用的那台。
    """
    moment = now or datetime.now(timezone.utc)
    stalled_before = moment - timedelta(seconds=DESTROYING_STALE_SECONDS)
    row = await session.scalar(
        select(SandboxLease)
        .where(
            SandboxLease.user_id == user_id,
            or_(
                SandboxLease.state.in_(LIVE_STATES),
                SandboxLease.state == STATE_DESTROY_FAILED,
                # 卡住的 `destroying` 才允许重抢：无条件认它会与「另一个正在销毁的进程」各拆一次。
                and_(
                    SandboxLease.state == STATE_DESTROYING,
                    func.coalesce(SandboxLease.destroying_since, SandboxLease.created_at) < stalled_before,
                ),
            ),
        )
        .order_by(
            case((SandboxLease.state.in_(LIVE_STATES), 0), else_=1),
            SandboxLease.created_at.desc(),
        )
        .limit(1)
    )
    return None if row is None else _view(row)


async def get_latest_lease(session: AsyncSession, *, user_id: uuid.UUID) -> LeaseView | None:
    """该用户最近一条租约，不管状态。界面要能说清「环境已回收（产物在这里）」，而不是「没有环境」。"""
    row = await session.scalar(
        select(SandboxLease).where(SandboxLease.user_id == user_id).order_by(SandboxLease.created_at.desc()).limit(1)
    )
    return None if row is None else _view(row)


async def get_latest_artifact_lease(session: AsyncSession, *, user_id: uuid.UUID) -> LeaseView | None:
    """该用户最近一条**带产物**的租约。

    产物清单不能只看最新租约：机器回收后用户只要再用一次沙箱，就会插入一条新的
    `provisioning` 行（`artifact_uri` 为空），最新租约从此永远不是有产物的那条，导出的
    文件还在桶里却再也没有入口能签出下载链接。
    """
    row = await session.scalar(
        select(SandboxLease)
        .where(SandboxLease.user_id == user_id, SandboxLease.artifact_uri.is_not(None))
        .order_by(SandboxLease.created_at.desc())
        .limit(1)
    )
    return None if row is None else _view(row)


async def list_active_for_user(session: AsyncSession, *, user_id: uuid.UUID) -> list[LeaseView]:
    """某用户全部尚未结束的租约（容量面板 / 封禁时批量销毁的清单）。新的在前。
    口径是 `OPEN_STATES`：`destroy_failed` 必须在内，否则被封禁的用户那台「没拆掉的」机器会漏掉。
    """
    rows = await session.scalars(
        select(SandboxLease)
        .where(SandboxLease.user_id == user_id, SandboxLease.state.in_(OPEN_STATES))
        .order_by(SandboxLease.created_at.desc())
    )
    return [_view(row) for row in rows]


async def list_commands_for_user(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[CommandView], int]:
    """该用户全部租约的命令历史（时间倒序，同刻按 `id` 倒序），连同总数。

    `sandbox_command` 没有 `user_id` 列：归属只能联表到 `sandbox_lease.user_id`。
    只按命令表过滤会在这里悄悄看到别人的审计行，所以联表条件与分页、总数共用同一条
    基础查询形状，避免总数与列表各算各的。
    """
    filtered = (
        select(SandboxCommand)
        .join(SandboxLease, SandboxCommand.lease_id == SandboxLease.id)
        .where(SandboxLease.user_id == user_id)
    )
    total = (
        await session.scalar(
            select(func.count())
            .select_from(SandboxCommand)
            .join(SandboxLease, SandboxCommand.lease_id == SandboxLease.id)
            .where(SandboxLease.user_id == user_id)
        )
        or 0
    )
    rows = await session.scalars(
        filtered.order_by(SandboxCommand.created_at.desc(), SandboxCommand.id.desc()).limit(limit).offset(offset)
    )
    return [_command_view(row) for row in rows], int(total)


async def find_destroyable(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    idle_seconds: int | None = None,
) -> list[DestroyCandidate]:
    """回收候选集：`ready`/`paused`/`destroy_failed`/`destroying` 中到期或空闲过久的租约。
    只给候选，不是「该杀的」：心跳在 Redis，调用方必须逐个用 `heartbeat_alive` 复核后再销毁。

    在途 run 排除（设计 `docs/design/background-runs.md` §5.3，二期落地）：灰度开关开启时，
    `user_id` 在 `chat_run` 有在途状态行且 `deadline_at > now` 的租约整条退出候选集——后台 run
    期间用户关了页就没有心跳、审批等待期必然超过空闲阈值、模型长推理的跨步间隙也可能超过空闲
    阈值，靠心跳/活动时间在这里都会误拆正在被任务等着的机器。排除做在候选查询层（NOT EXISTS
    子查询）而不是 reaper 循环里逐条过滤：与 tombstone 回收按服务端时刻判据同一风格，且候选数、
    日志口径都不被污染。在途状态集与部分唯一索引谓词逐字对齐（`CHAT_RUN_ACTIVE_STATES`：
    queued/running/waiting_approval/paused）；叠加 `deadline_at > now` 是因为在途行过了硬 deadline
    本就该让路——executor 分片点会把行推向终态，残留行等启动清扫。

    双时钟关系（写明，免得下次读代码的人以为排除能延长机器寿命）：硬 TTL 候选同样被这条排除
    拦下，但这只是**不让 reaper 先拆**——provider 侧建机时就用 `sandbox_hard_ttl_seconds` 当超时，
    到点仍会真杀机器，排除不回拨那只钟。run 侧的一期双 cap 已按此对齐：executor 在 segment
    启动、每批回写与分片节流复核时把 `deadline_at` 收窄到租约的 `hard_expires_at`（只窄不宽），
    所以 cap 生效后 `deadline_at > now` 蕴含机器还没到硬顶，硬 TTL 候选与本排除的实际重叠仅剩
    cap 复核节流窗（10s 量级）的滞后窗口。开关关闭时本条件整体不进查询（见下面闸门），候选
    语义与灰度前逐字一致。
    """
    now = now or datetime.now(timezone.utc)
    idle = settings.sandbox_idle_seconds if idle_seconds is None else idle_seconds
    idle_before = now - timedelta(seconds=idle)
    # `destroying` 的重试门槛要比「120s 打包 + 200MB 读回」宽松，又不能宽到硬杀后一直占着容量位。
    destroying_before = now - timedelta(seconds=DESTROYING_STALE_SECONDS)

    conditions = [
        SandboxLease.state.in_((STATE_READY, STATE_PAUSED, STATE_DESTROY_FAILED, STATE_DESTROYING)),
        # `destroying` 的判据必须与另外三种互斥：通用的空闲分支对它几乎必然成立，
        # age 门槛会被直接绕过，所以两类分开写。
        or_(
            and_(
                SandboxLease.state != STATE_DESTROYING,
                or_(
                    SandboxLease.hard_expires_at < now,
                    # coalesce：`last_activity` 为空表示还没跑过命令，那就从创建起算空闲。
                    func.coalesce(SandboxLease.last_activity, SandboxLease.created_at) < idle_before,
                ),
            ),
            and_(
                SandboxLease.state == STATE_DESTROYING,
                # 没有 `destroying_since` 的旧数据按 `created_at` 兜底：宁可晚点重试，
                # 也别让它永久占着容量位。
                func.coalesce(SandboxLease.destroying_since, SandboxLease.created_at) < destroying_before,
            ),
        ),
    ]
    if settings.chat_background_runs_enabled:
        # 开关关时条件整体不出现在这里（不是「条件成立但子查询查空」）：关时查询形状与灰度前
        # 逐字一致，灰度回滚不需要再动回收路径。开时同一条 NOT EXISTS 拦全部候选原因（见 docstring
        # 的双时钟说明）——reaper 循环里不逐条过滤，候选集出口即终局。
        active_run_exists = (
            select(1)
            .where(
                ChatRun.user_id == SandboxLease.user_id,
                ChatRun.state.in_(CHAT_RUN_ACTIVE_STATES),
                ChatRun.deadline_at > now,
            )
            .exists()
        )
        conditions.append(~active_run_exists)

    rows = await session.scalars(
        select(SandboxLease)
        .where(*conditions)
        # 先到期的先回收：候选数受节点池容量约束，不发 limit 也不会失控。
        .order_by(SandboxLease.hard_expires_at)
    )
    return [
        DestroyCandidate(
            lease=_view(row),
            reason=(
                row.destroy_reason or DESTROY_ERROR
                if row.state == STATE_DESTROY_FAILED
                else (DESTROY_HARD_TTL if row.hard_expires_at < now else DESTROY_IDLE)
            ),
        )
        for row in rows
    ]


# ---------------------------------------------------------------------
# 创建
# ---------------------------------------------------------------------
async def find_stale_provisioning(session: AsyncSession, *, older_than: datetime) -> list[LeaseView]:
    """卡在 `provisioning` 的租约（控制面在建机中途被硬杀），特征是 `provider_ref` 为空。
    `older_than` 太短会误判正在启动的机器；机器是否存在只有 provider 知道，所以只标记 + 告警。
    """
    rows = (
        await session.scalars(
            select(SandboxLease)
            .where(SandboxLease.state == STATE_PROVISIONING, SandboxLease.created_at < older_than)
            .order_by(SandboxLease.created_at)
        )
    ).all()
    return [_view(row) for row in rows]


async def _has_destroy_failed(session: AsyncSession, *, user_id: uuid.UUID | None = None) -> bool:
    """是否有一条 `destroy_failed` 租约占着容量（`user_id=None` 表示看全站）。
    只在「已经判定超限」之后才查：正常路径一次都不发这条 SQL，不为一句更准的文案让每次 exec 多一次查询。
    """
    conditions = [SandboxLease.state == STATE_DESTROY_FAILED]
    if user_id is not None:
        conditions.append(SandboxLease.user_id == user_id)
    return bool(await session.scalar(select(SandboxLease.id).where(*conditions).limit(1)))


async def _reject_if_at_capacity(session: AsyncSession, user_id: uuid.UUID) -> None:
    """容量保护（不是付费分级）：超限直接抛错，不静默排队。
    不加全局锁，并发可能少量超发；在建机路径上加跨用户锁会把「节点池慢」升级成所有人排队。

    文案要区分「别人在用」与「你自己上一次没拆掉」：后者的占用者不会自己消失，笼统说「资源已满」
    只会让用户反复重试一个永远不会成功的请求（见 `CAPACITY_DESTROY_RETRYING_MESSAGE`）。
    """
    per_user_limit = settings.sandbox_max_per_user
    mine = await session.scalar(
        select(func.count())
        .select_from(SandboxLease)
        .where(SandboxLease.user_id == user_id, SandboxLease.state.in_(OPEN_STATES))
    )
    if (mine or 0) >= per_user_limit:
        if await _has_destroy_failed(session, user_id=user_id):
            raise SandboxCapacityError(CAPACITY_DESTROY_RETRYING_MESSAGE)
        raise SandboxCapacityError(
            f"每个用户最多同时保留 {per_user_limit} 个执行环境：请先结束其他会话的环境，或在当前会话里继续用。"
        )

    global_limit = settings.sandbox_max_concurrent
    total = await session.scalar(
        select(func.count()).select_from(SandboxLease).where(SandboxLease.state.in_(OPEN_STATES))
    )
    if (total or 0) >= global_limit:
        if await _has_destroy_failed(session):
            raise SandboxCapacityError(CAPACITY_DESTROY_RETRYING_MESSAGE)
        raise SandboxCapacityError("执行环境资源已满，请稍后再试。")


def _build_spec(lease_id: str, user_id: uuid.UUID) -> SandboxSpec:
    """把配置 + 租约翻成 provider 契约。`owner_tag` 让机器自己记住归属。"""
    return SandboxSpec(
        lease_id=lease_id,
        template=settings.sandbox_template,
        template_version=settings.sandbox_template_version,
        owner_tag=owner_tag(user_id),
        cpu=settings.sandbox_cpu,
        memory_mb=settings.sandbox_memory_mb,
        workdir=settings.sandbox_workdir,
    )


async def ensure_lease(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    session_id: str,
    create: Callable[[SandboxSpec], Awaitable[SandboxHandle]],
    destroy: Callable[[str], Awaitable[None]] | None = None,
    now: datetime | None = None,
) -> tuple[LeaseView, bool]:
    """取或建这个用户的机器，返回 `(租约, 是否本次新建)`；寻址只看 `user_id`，会话共享一台。
    顺序必须「插 `provisioning` → commit → `create` → 改 `ready`」，反过来并发会建出两台机器。
    """
    existing = await get_active_lease(session, user_id=user_id)
    if existing is not None:
        if existing.session_id != session_id:
            # 纯归因用途（排障时看这台机器最后给哪个会话用了），不参与寻址。
            await session.execute(
                update(SandboxLease).where(SandboxLease.id == existing.id).values(session_id=session_id)
            )
            await session.commit()
            existing = replace(existing, session_id=session_id)
        return existing, False

    await _reject_if_at_capacity(session, user_id)

    now = now or datetime.now(timezone.utc)
    lease_id = new_lease_id()
    row = SandboxLease(
        id=lease_id,
        user_id=user_id,
        session_id=session_id,
        provider=settings.sandbox_provider,
        provider_ref=None,
        template=settings.sandbox_template,
        template_version=settings.sandbox_template_version,
        state=STATE_PROVISIONING,
        created_at=now,
        last_activity=None,
        hard_expires_at=now + timedelta(seconds=settings.sandbox_hard_ttl_seconds),
    )
    try:
        # savepoint：撞唯一索引时只回滚这一条 INSERT，外层事务还能继续用（去读回赢家那行）。
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        # 另一路刚提交了同一用户的租约，这是并发下最正常的结果。
        winner = await get_active_lease(session, user_id=user_id)
        if winner is None:
            # 冲突了却读不到活动行：赢家刚终结了自己，重试才有意义，交给调用方。
            raise
        await session.commit()
        return winner, False
    await session.commit()

    try:
        handle = await create(_build_spec(lease_id, user_id))
    except BaseException as exc:
        # 连 `CancelledError` 一起拦：被取消的那台机器可能已经建出来了，停在
        # `provisioning` 的行会让这个会话以后每次都读回一台没有 ref 的租约。
        await _mark_provision_failed(session, lease_id, exc)
        raise

    claimed = await session.scalar(
        update(SandboxLease)
        .where(SandboxLease.id == lease_id, SandboxLease.state == STATE_PROVISIONING)
        .values(state=STATE_READY, provider_ref=handle.ref)
        .returning(SandboxLease.id)
    )
    await session.commit()
    if claimed is None:
        # 建机期间租约离开了 provisioning：要么被销毁路径抢成 destroying，要么行已被级联删除。
        # 刚建出的这台机器只有本函数手里有 ref（销毁方在 provisioning 快照上看不到 ref），
        # 所以由建机方自己销毁句柄，绝不 claim 成 ready 留下无主机器；销毁失败只告警留 ref 待人工
        # 回收。随后仍按既有契约抛 SandboxError，让调用方把本次执行收尾为失败。
        if destroy is not None:
            try:
                await destroy(handle.ref)
                logger.warning(
                    "建机期间租约已被销毁请求接管，已销毁刚建出的句柄: lease_id=%s ref=%s", lease_id, handle.ref
                )
            except Exception:  # noqa: BLE001 - 销毁失败不吞 ref，靠日志人工回收
                logger.warning(
                    "建机期间销毁刚建出的句柄失败，需人工回收: lease_id=%s ref=%s", lease_id, handle.ref, exc_info=True
                )
        raise SandboxError(
            f"租约在建机期间离开了 provisioning（lease_id={lease_id}, ref={handle.ref}）：本次执行环境不可用。"
        )

    return (
        LeaseView(
            id=lease_id,
            user_id=user_id,
            session_id=session_id,
            provider=settings.sandbox_provider,
            provider_ref=handle.ref,
            state=STATE_READY,
            artifact_uri=None,
        ),
        True,
    )


async def _mark_provision_failed(session: AsyncSession, lease_id: str, exc: BaseException) -> None:
    """把建机失败写成 `failed`，独立提交：调用方抛出后随时可能回滚。
    会 `rollback()` 掉会话里任何未提交的改动，所以调用方不该在同一会话上挂自己的写入。
    """
    # 丢掉失败前的任何未提交状态（`create` 不该写库，但 provider 实现里可能有别的写入）。
    await session.rollback()
    await session.execute(
        update(SandboxLease)
        .where(SandboxLease.id == lease_id, SandboxLease.state == STATE_PROVISIONING)
        .values(state=STATE_FAILED, error=_error_text(exc))
    )
    await session.commit()
    logger.warning("沙箱建机失败: lease_id=%s error=%s", lease_id, _error_text(exc))


# ---------------------------------------------------------------------
# 活动与状态迁移
# ---------------------------------------------------------------------
async def touch_activity(session: AsyncSession, lease_id: str, *, now: datetime | None = None) -> None:
    """记一次「服务端观察到的工作」（exec / 文件读写的开始与结束），只对 `LIVE_STATES` 生效。
    刻意不带 `user_id`：`lease_id` 必须由调用方先用 `get_active_lease(user_id=...)` 解析。
    """
    await session.execute(
        update(SandboxLease)
        .where(SandboxLease.id == lease_id, SandboxLease.state.in_(LIVE_STATES))
        .values(last_activity=now or datetime.now(timezone.utc))
    )
    await session.commit()


async def mark_destroying(
    session: AsyncSession,
    lease_id: str,
    *,
    now: datetime | None = None,
    idle_before: datetime | None = None,
) -> LeaseView | None:
    """抢占销毁权。返回刚抢到的那一行快照（`None` = 别人已在销毁，或它不是活动状态）。
    检查与改必须在同一条 UPDATE 里；`destroying` 只在超过 `DESTROYING_STALE_SECONDS` 后允许重抢。

    返回值必须来自这条 UPDATE 的 `RETURNING`，不能是调用方读候选时拿到的旧快照：候选读出来时
    租约可能还在 `provisioning`（`provider_ref` 为 NULL），随后建机方赶在这条 UPDATE 之前把它
    claim 成 `ready` 并写入 ref。条件 UPDATE 仍会命中（它接受 `ready`），旧快照却看不到 ref，
    调用方会跳过 `provider.destroy` 直接 `mark_destroyed`，把机器永久泄漏。

    `idle_before`（可选）：再叠一条「活动时间必须早于这一刻」。回收循环必须传——它手里的候选是几轮
    SQL 之前的快照，而排在前面的候选可能要拆几分钟（导出产物 + provider 销毁），期间用户完全可能
    touch 过租约、并在上面开始一条长命令。不复查活动时间，条件 UPDATE 就会照着陈旧快照把正在跑的
    机器抽走。用户主动重置等其它调用方不传：它们是「用户当场要求销毁」，活动时间是新的才正常。
    """
    moment = now or datetime.now(timezone.utc)
    stalled_before = moment - timedelta(seconds=DESTROYING_STALE_SECONDS)

    conditions = [
        SandboxLease.id == lease_id,
        or_(
            # 正常入口：四种「可以开始销毁」的状态。provisioning 也在内：建机窗口里来封禁/重置时
            # 必须先把租约抢进 destroying，否则建机方 claim 成 ready 后这台机器就逃逸了（ref 只有它知道）。
            SandboxLease.state.in_((STATE_PROVISIONING, STATE_READY, STATE_PAUSED, STATE_DESTROY_FAILED)),
            # 重入入口：`destroying` 只在那次销毁真的卡住后才允许重抢——无条件的
            # `state='destroying'` 会让两个并发回收者都满足条件各自提交。
            and_(
                SandboxLease.state == STATE_DESTROYING,
                func.coalesce(SandboxLease.destroying_since, SandboxLease.created_at) < stalled_before,
            ),
        ),
    ]
    if idle_before is not None:
        # coalesce：`last_activity` 为空表示还没跑过命令，从创建起算（与 `find_destroyable` 同口径，
        # 否则空活动的租约永远小于阈值、永远抢不到）。
        conditions.append(func.coalesce(SandboxLease.last_activity, SandboxLease.created_at) < idle_before)

    row = (
        await session.execute(
            update(SandboxLease)
            .where(*conditions)
            .values(state=STATE_DESTROYING, destroying_since=moment)
            .returning(
                SandboxLease.id,
                SandboxLease.user_id,
                SandboxLease.session_id,
                SandboxLease.provider,
                SandboxLease.provider_ref,
                SandboxLease.state,
                SandboxLease.artifact_uri,
                SandboxLease.hard_expires_at,
                SandboxLease.destroy_reason,
            )
        )
    ).first()
    await session.commit()
    if row is None:
        return None
    return LeaseView(
        id=row.id,
        user_id=row.user_id,
        session_id=row.session_id,
        provider=row.provider,
        provider_ref=row.provider_ref,
        state=row.state,
        artifact_uri=row.artifact_uri,
        hard_expires_at=row.hard_expires_at,
        destroy_reason=row.destroy_reason,
    )


async def mark_destroyed(
    session: AsyncSession,
    lease_id: str,
    *,
    reason: str,
    artifact_uri: str | None = None,
) -> None:
    """`destroying → destroyed`。只允许从 `destroying` 迁移。
    `reason` 由调用方判定时决定并原样传下来（重算会把归因写错）。`artifact_uri` 为空时保留租约上
    已有的键：`finish_reset` 不导出产物，不能把 export-now / destroy_failed 已落库的键抹掉。
    """
    await session.execute(
        update(SandboxLease)
        .where(SandboxLease.id == lease_id, SandboxLease.state == STATE_DESTROYING)
        .values(
            state=STATE_DESTROYED,
            destroyed_at=datetime.now(timezone.utc),
            # 清掉：留着会让「下次销毁」的 age 门槛拿上一次的时间算，永远判成立。
            destroying_since=None,
            destroy_reason=reason,
            artifact_uri=func.coalesce(artifact_uri, SandboxLease.artifact_uri),
        )
    )
    await session.commit()


async def set_artifact_uri(session: AsyncSession, lease_id: str, artifact_uri: str) -> None:
    """把已上传的产物键先落库，再尝试销毁机器。

    不能等 `mark_destroyed` 才写：导出成功、`destroy` 报错（超时/5xx，但服务端可能已经删了）
    时，键只存在局部变量里；下一轮 `export_workspace` 因机器不存在返回 None，终态就会被写成
    `artifact_uri=None`，用户的计算结果还在桶里却再也签不出链接。

    认的状态是 `OPEN_STATES`（含活动三态）：除了回收路径（`destroying` 时先落键），
    活机器上的手动导出（`POST /api/sandbox/export-now`）也要把键写回这条还活着的租约，
    否则导出的归档在桶里却没有任何一行能签出下载链接。`destroyed`/`failed` 是终态，
    不再接受落键——已销毁租约的键由 `mark_destroyed` 一次写入。
    """
    await session.execute(
        update(SandboxLease)
        .where(
            SandboxLease.id == lease_id,
            SandboxLease.state.in_(OPEN_STATES),
        )
        .values(artifact_uri=artifact_uri)
    )
    await session.commit()


async def mark_destroy_failed(
    session: AsyncSession,
    lease_id: str,
    *,
    error: str,
    reason: str = DESTROY_ERROR,
) -> None:
    """`destroying | provisioning → destroy_failed`（provider 销毁失败、或建机过程卡死）。
    必须与重试路径成对存在：`mark_destroying` 允许重抢、`find_destroyable` 放进候选，少一条就永久泄漏。
    """
    await session.execute(
        update(SandboxLease)
        .where(
            SandboxLease.id == lease_id,
            SandboxLease.state.in_((STATE_DESTROYING, STATE_PROVISIONING)),
        )
        .values(
            state=STATE_DESTROY_FAILED,
            # 失败态不再用它做判据，留着会误导下一次抢占的时间判断。
            destroying_since=None,
            destroy_reason=reason,
            error=error[:2_000],
        )
    )
    await session.commit()


async def mark_vanished(session: AsyncSession, lease_id: str, *, now: datetime | None = None) -> bool:
    """`LIVE_STATES → destroyed`：provider 明确说这台机器已经不存在（`SandboxNotFound`）。返回是否改到。

    机器被外部删掉（宿主机重启、节点池回收、控制面被硬杀）之后，租约仍停在 `ready`，
    `get_active_lease` 会一直把同一台不存在的机器交回去，于是每次 exec 都失败——直到 600s 空闲回收
    或 4h 硬上限，而用户看到的只有「请重试」。

    为什么直接到 `destroyed` 而不绕 `destroying`：那个中间态的用途是「销毁权已被某个进程抢到、
    机器可能还在跑」，而这里机器已经没了，没有第二个销毁者要争、也没有资源要还；多绕一步只会在
    中途失败时留下一个既不是活动租约、也不会被重试的行。
    为什么不是 `destroy_failed`：它在 `OPEN_STATES` 里，会继续占住该用户唯一的容量位
    （`sandbox_max_per_user` 默认 1），下一次 exec 拿到的是「资源已满」——正是要修的那个死循环。
    `destroyed` 既不在 `LIVE_STATES`（不再被复用）也不在 `OPEN_STATES`（不再占容量），下一次调用
    就能重建。
    """
    claimed = await session.scalar(
        update(SandboxLease)
        .where(SandboxLease.id == lease_id, SandboxLease.state.in_(LIVE_STATES))
        .values(
            state=STATE_DESTROYED,
            destroyed_at=now or datetime.now(timezone.utc),
            destroy_reason=DESTROY_VANISHED,
        )
        .returning(SandboxLease.id)
    )
    await session.commit()
    return claimed is not None


async def record_command(
    session: AsyncSession,
    lease_id: str,
    *,
    command: str,
    exit_code: int | None,
    duration_ms: int | None,
    output_bytes: int | None,
    output_head: str | None,
    truncated: bool,
) -> None:
    """写一条命令审计，不参与任何金额计算（计量只有 token）。
    `seq` 靠先锁租约行再取 `max(seq)+1` 保证并发唯一；`output_head` 原样落库，再截会扔掉尾部。
    """
    # 锁父行而不是命令表：命令表没有「每租约一行」的锚点，锁它等于锁住整个租约的审计。
    locked = await session.scalar(select(SandboxLease.id).where(SandboxLease.id == lease_id).with_for_update())
    if locked is None:
        # 租约行被级联删除了：命令已经跑完，让它失败会把成功的执行变成错误，所以只告警。
        logger.warning("租约不存在，跳过命令审计: lease_id=%s", lease_id)
        return

    next_seq = (
        await session.scalar(
            select(func.coalesce(func.max(SandboxCommand.seq), 0)).where(SandboxCommand.lease_id == lease_id)
        )
        or 0
    ) + 1
    session.add(
        SandboxCommand(
            lease_id=lease_id,
            seq=next_seq,
            command=command,
            exit_code=exit_code,
            duration_ms=duration_ms,
            output_bytes=output_bytes,
            output_head=output_head or "",
            truncated=truncated,
        )
    )
    await session.commit()


# ---------------------------------------------------------------------
# 心跳（Redis，不写库）
# ---------------------------------------------------------------------
def heartbeat_key(lease_id: str) -> str:
    """心跳键：`sbx:hb:<lease_id>`。运维脚本与面板按这个形状捞键。"""
    return f"{HEARTBEAT_KEY_PREFIX}{lease_id}"


async def touch_heartbeat(redis: Redis, lease_id: str, *, ttl_seconds: int | None = None) -> None:
    """刷新心跳 TTL（`SET ... EX`），默认 TTL 取 `sandbox_idle_seconds`：一次心跳 = 再给一个空闲窗口。
    `redis` 由调用方传入：心跳跑在独立循环里，连接生命周期与 HTTP 请求不同。
    """
    ttl = settings.sandbox_idle_seconds if ttl_seconds is None else ttl_seconds
    await redis.set(heartbeat_key(lease_id), "1", ex=ttl)


async def heartbeat_alive(redis: Redis, lease_id: str) -> bool:
    """心跳键存在 = 用户最近还在看这个会话。
    Redis 故障时让异常抛出去：返回 `False` 会让回收循环瞬间拆掉全部机器。
    """
    return bool(await redis.exists(heartbeat_key(lease_id)))


__all__ = [
    "CAPACITY_DESTROY_RETRYING_MESSAGE",
    "DESTROY_ERROR",
    "DESTROY_HARD_TTL",
    "DESTROY_IDLE",
    "DESTROY_SESSION_DELETED",
    "DESTROY_USER_BANNED",
    "DESTROY_USER_RESET",
    "DESTROY_VANISHED",
    "DESTROYING_STALE_SECONDS",
    "HEARTBEAT_KEY_PREFIX",
    "LIVE_STATES",
    "OPEN_STATES",
    "STATE_DESTROYED",
    "STATE_DESTROYING",
    "STATE_DESTROY_FAILED",
    "STATE_FAILED",
    "STATE_PAUSED",
    "STATE_PROVISIONING",
    "STATE_READY",
    "CommandView",
    "DestroyCandidate",
    "LeaseView",
    "ensure_lease",
    "find_destroyable",
    "find_stale_provisioning",
    "get_active_lease",
    "get_latest_lease",
    "get_resettable_lease",
    "heartbeat_alive",
    "heartbeat_key",
    "list_active_for_user",
    "list_commands_for_user",
    "mark_destroy_failed",
    "mark_destroyed",
    "mark_destroying",
    "mark_vanished",
    "new_lease_id",
    "record_command",
    "touch_activity",
    "touch_heartbeat",
]
