"""沙箱回收循环：把「没有心跳」的机器拆掉，并保证拆之前产物已经落了盘。

必须常驻：触发条件是「没人发请求了」，挂在请求路径上就永远不触发。判定顺序为心跳 →
条件 UPDATE 抢占 → 导出产物 → 销毁；销毁失败不是终态，下一轮重来，否则机器永久泄漏。

中间态也要有人终结：卡在 `destroying`、超过 `DESTROYING_STALE_SECONDS` 的租约同样进候选集，
有 `provider_ref` 就再销毁一次（provider 契约保证幂等），没有 ref 则只能告警并终结。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.db import async_session_maker
from app.services.redis_client import get_redis
from app.services.sandbox import get_provider
from app.services.sandbox.artifacts import export_workspace
from app.services.sandbox.base import SandboxError, SandboxProvider, owner_tag
from app.services.sandbox.lease import (
    DESTROY_ERROR,
    DESTROY_HARD_TTL,
    DESTROY_IDLE,
    DESTROY_USER_BANNED,
    DESTROYING_STALE_SECONDS,
    STATE_DESTROY_FAILED,
    STATE_DESTROYING,
    LeaseView,
    find_destroyable,
    find_stale_provisioning,
    heartbeat_alive,
    list_active_for_user,
    mark_destroy_failed,
    mark_destroyed,
    mark_destroying,
    set_artifact_uri,
)

logger = logging.getLogger(__name__)

#: 回收循环的间隔。比心跳间隔（30s）大、比空闲阈值（600s）小得多：
#: 再小只是白扫表，再大则「静置 10 分钟回收」会变成「静置 15 分钟」。
REAP_INTERVAL_SECONDS = 60

#: 回收权租约的 Redis 键尾缀与 TTL。TTL 必须 > 间隔：拿到租约的进程每轮续期，
#: 而它崩溃后最多等 3 轮就有别人接手——否则「两个进程同时回收」和「没人回收」都会发生。
REAPER_LEASE_KEY_SUFFIX = "sandbox:reaper:leader"

#: 单台机器「导出 + 销毁」的客户端总预算。SDK 的 exec 把 read 超时设为 None，服务端不回包/
#: 不关流时协程永不返回；回收循环会被一台卡死的机器整体阻塞，之后所有到期机器都不再回收。
REAP_OPERATION_TIMEOUT_SECONDS = 300.0
REAPER_LEASE_TTL_SECONDS = REAP_INTERVAL_SECONDS * 3


@dataclass(slots=True)
class ReapSummary:
    """一轮回收的结果。写日志与测试断言共用，避免两边各数一遍。"""

    candidates: int = 0
    skipped_heartbeat: int = 0
    #: 抢占时发现「扫描之后又被 touch 过」而放弃的数量（陈旧快照，见 `mark_destroying(idle_before=…)`）。
    skipped_stale_snapshot: int = 0
    destroyed: int = 0
    failed: int = 0
    stale_provisioning: int = 0
    #: 卡在 `destroying` 且没有 `provider_ref`、只能终结不能销毁的数量（机器句柄已随建机方丢失）。
    stalled_without_ref: int = 0

    def __bool__(self) -> bool:
        return bool(self.destroyed or self.failed or self.stale_provisioning or self.stalled_without_ref)


async def reap_once(*, now: datetime | None = None, provider: SandboxProvider | None = None) -> ReapSummary:
    """跑一轮回收。幂等、可重入；失败只影响这一台机器。"""
    summary = ReapSummary()
    moment = now or datetime.now(timezone.utc)

    async with async_session_maker() as session:
        candidates = await find_destroyable(session, now=moment, idle_seconds=settings.sandbox_idle_seconds)
        stale = await find_stale_provisioning(
            session, older_than=moment - timedelta(seconds=settings.sandbox_idle_seconds)
        )

    summary.candidates = len(candidates)

    # 本轮扫描用的空闲阈值：扫描之后用户完全可能重新开始用（touch + 一条长命令），所以
    # 「活动时间早于这一刻」必须和状态检查进同一条条件 UPDATE（见 `mark_destroying(idle_before=…)`）。
    idle_before = moment - timedelta(seconds=settings.sandbox_idle_seconds)

    redis = get_redis()
    for candidate in candidates:
        lease = candidate.lease
        # 卡住的 `destroying` 重试（候选查询已按 `DESTROYING_STALE_SECONDS` 筛过时限）：机器早已
        # 被判死、用户也拿不到它，心跳与活动时间都不该再给这条重试续命，见下面两处判据。
        stalled_destroying = lease.state == STATE_DESTROYING
        try:
            # 硬上限到期的候选不看心跳：provider 侧的 `timeout=hard_ttl` 已经把机器杀了，心跳只
            # 证明「客户端还在看」。用心跳否决它，租约就会停在 `ready` 且 `provider_ref` 指向一台
            # 不存在的机器——之后每次 exec 都 `SandboxNotFound`，工具回「请重试」却永远重建不出新
            # 机器，用户只能等心跳过期。软时钟只能给软上限续命。
            #
            # `destroy_failed` 同样不看心跳：它的定义是「provider 说没销毁成功」，机器一定还在跑，
            # 而 `get_active_lease` 不认它（用户开不出新环境）、reset 以前也抢不到它。用心跳拖住重试
            # 等于让一台拆不掉的机器一直占着该用户唯一的容量位，直到用户关掉页面为止。
            #
            # `destroying` 同理：它已经离开可复用状态（`get_active_lease` 不认），却仍在 `OPEN_STATES`
            # 里占容量。上一次销毁者崩在 `mark_destroyed` 之前时，客户端可能一直开着页面发心跳；用心跳
            # 否决重试，这行就会「既不能用、又不终结」地拖到硬上限（4h），期间用户建不出新环境。
            heartbeat_can_veto = candidate.reason != DESTROY_HARD_TTL and lease.state not in (
                STATE_DESTROY_FAILED,
                STATE_DESTROYING,
            )
            if heartbeat_can_veto and await heartbeat_alive(redis, lease.id):
                summary.skipped_heartbeat += 1
                continue
        except Exception:  # noqa: BLE001 - Redis 抖动时保守处理：这一轮先不动它
            logger.warning("回收：读取心跳失败，跳过 (lease=%s)", lease.id, exc_info=True)
            summary.skipped_heartbeat += 1
            continue

        reason = candidate.reason or DESTROY_ERROR
        # 只有「空闲回收」把活动时间当作判据，才需要复查它：硬上限到期由硬时钟兜底（对活动时间
        # 网开一面就等于硬上限可以被一次 touch 无限续命），`destroy_failed` 则是「机器已经坏了，
        # 越早重试越好」，用空闲阈值拖住它只会把这台机器留得更久。`destroying` 重试同样不复查：
        # 机器已经在拆了，`touch_activity` 又只对 `LIVE_STATES` 生效，这条谓词挡不住任何新活动，
        # 只会在快照与抢占之间多一个恒真（或恒假）的判据。
        claim_idle_before = idle_before if reason == DESTROY_IDLE and not stalled_destroying else None
        try:
            async with async_session_maker() as session:
                claimed = await mark_destroying(session, lease.id, idle_before=claim_idle_before)
                if claimed is None:
                    # 抢占失败可能是「别人抢先了」（另一个 worker，或用户主动 reset），也可能是
                    # 「扫描之后它又被用起来了」——后者正是这条复查要挡的情形，不算错误。
                    summary.skipped_stale_snapshot += 1
                    continue
            # 用 UPDATE 的 RETURNING 快照：候选可能是 provisioning 时读的（provider_ref 为空），
            # 建机方随后补上了 ref，旧快照会让我们以为没有机器可销毁。
            lease = claimed
            if stalled_destroying and not lease.provider_ref:
                # 空 ref 的 destroying 只有两种来路：建机方已经接管（它会销毁自己刚建出的句柄，
                # 行随即终结/级联删除），或者建机方在拿到 ref 之前崩了——后者没有句柄可恢复，
                # 继续留在 destroying 只会永久占着容量位（`get_active_lease` 不认它、reset 也
                # 只能重抢同一行）。所以记 error 报告「可能有机器残留」再终结，交给 provider 的
                # 硬超时兜底清理。
                logger.error(
                    "回收：卡住的 destroying 租约（超过 %ss）没有 provider_ref（建机方崩溃，机器句柄已丢失），"
                    "已终结租约；provider 侧可能残留机器，需按 owner_tag/lease 元数据人工核对 (lease=%s)",
                    DESTROYING_STALE_SECONDS,
                    lease.id,
                )
                async with async_session_maker() as session:
                    await mark_destroyed(session, lease.id, reason=reason, artifact_uri=lease.artifact_uri)
                summary.stalled_without_ref += 1
                continue
            if await _destroy_lease(lease, reason=reason, provider=provider):
                summary.destroyed += 1
            else:
                summary.failed += 1
        except Exception:  # noqa: BLE001 - 一台失败只影响这一台
            # 不隔开就会穿出这个 for、被 `run_reaper` 的最外层接住：整轮中止，后面所有到期机器
            # 都要再等一轮（60s），而这一台会停在 `destroying`，要等 `DESTROYING_STALE_SECONDS`
            # （15 分钟）才能重抢——期间它按 `OPEN_STATES` 占着该用户唯一的容量位。
            logger.warning("回收：处理租约时出现未预期异常，跳过这一台 (lease=%s)", lease.id, exc_info=True)
            summary.failed += 1

    # 卡在 provisioning 的残留：机器可能建出来了也可能没有。标记 + 告警，不猜着销毁。
    for lease in stale:
        async with async_session_maker() as session:
            await mark_destroy_failed(
                session,
                lease.id,
                error="建机过程未完成（控制面可能中途崩溃）；provider 侧是否留有机器需人工核对。",
            )
        summary.stale_provisioning += 1
        logger.warning("回收：租约卡在 provisioning，已标记失败待人工核对 (lease=%s)", lease.id)

    if summary:
        logger.info(
            "沙箱回收一轮：候选=%d 心跳存活=%d 抢先失败或已过期=%d 已销毁=%d 失败=%d 残留=%d 无句柄终结=%d",
            summary.candidates,
            summary.skipped_heartbeat,
            summary.skipped_stale_snapshot,
            summary.destroyed,
            summary.failed,
            summary.stale_provisioning,
            summary.stalled_without_ref,
        )
    return summary


async def _acquire_reaper_lease(instance_id: str) -> bool:
    """抢回收权：拿到（或已经持有）返回 True。

    为什么需要它：回收循环有两个启动点（`main.py` 的常驻任务与 `app.server:lifespan`），
    以 `python main.py` 启动时两个都在跑。`mark_destroying` 是条件 UPDATE，双跑不会重复
    销毁同一台，但两轮扫描会把同样的机器各查一遍、日志也重复。

    Redis 不可用时**照常回收**：回收是清理资源，停手比重复跑更危险（机器会一直占配额）。
    """
    key = f"{settings.redis_key_prefix}:{REAPER_LEASE_KEY_SUFFIX}"
    try:
        redis = get_redis()
        if await redis.set(key, instance_id, nx=True, ex=REAPER_LEASE_TTL_SECONDS):
            return True
        current = await redis.get(key)
        # `get_redis()` 固定 decode_responses=False，真 Redis 返回 bytes；直接与 str 比较
        # 恒为 False，续期永远失败，回收周期退化成 TTL 的 3 倍（测试替身返回 str 时测不到）。
        if isinstance(current, bytes):
            current = current.decode()
        if current == instance_id:
            await redis.expire(key, REAPER_LEASE_TTL_SECONDS)
            return True
        return False
    except Exception:  # noqa: BLE001 - 见 docstring
        logger.warning("回收：取不到 Redis 租约，本轮照常回收（可能与其它进程重复扫）", exc_info=True)
        return True


async def run_reaper(stop: asyncio.Event) -> None:
    """worker 里的常驻循环。`stop` 由 SIGTERM 置位，等当前这一轮跑完再退。"""
    instance_id = uuid.uuid4().hex
    logger.info("沙箱回收循环启动（间隔 %ss）", REAP_INTERVAL_SECONDS)
    while not stop.is_set():
        if not await _acquire_reaper_lease(instance_id):
            logger.debug("回收：另一个进程持有回收权，本轮跳过")
        else:
            try:
                await reap_once()
            except Exception:  # noqa: BLE001 - 一轮失败不该让循环退出，否则再也不回收
                logger.warning("沙箱回收失败（下一轮重试）", exc_info=True)
        try:
            # 用 wait_for 而不是 sleep：收到停机信号时能立刻退出，不用等满 60 秒。
            await asyncio.wait_for(stop.wait(), timeout=REAP_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
    logger.info("沙箱回收循环已停止")


# ---------------------------------------------------------------------
# 强制销毁入口（会话被删 / 用户被封）
# ---------------------------------------------------------------------
async def destroy_leases_for_user(
    user_id: uuid.UUID,
    *,
    reason: str = DESTROY_USER_BANNED,
    provider: SandboxProvider | None = None,
) -> int:
    """封禁用户时拆掉他名下所有机器。

    封号是「立刻失效」语义（认证依赖会拒绝他）；机器也必须一起失效，否则被改过的客户端
    仍能靠已存在的租约继续用算力。
    """
    async with async_session_maker() as session:
        leases = await list_active_for_user(session, user_id=user_id)
    return await _destroy_many(leases, reason=reason, provider=provider)


async def _destroy_many(leases: list[LeaseView], *, reason: str, provider: SandboxProvider | None = None) -> int:
    destroyed = 0
    for lease in leases:
        try:
            async with async_session_maker() as session:
                claimed = await mark_destroying(session, lease.id)
                if claimed is None:
                    logger.warning("强制销毁：抢不到销毁权，跳过这一台 (lease=%s state=%s)", lease.id, lease.state)
                    continue
            if await _destroy_lease(claimed, reason=reason, provider=provider):
                destroyed += 1
        except Exception:  # noqa: BLE001 - 一台失败不能放过剩下的机器
            # 封禁/删号的语义是「立刻全部失效」：这里抛出去会让剩下几台机器继续跑，
            # 而调用方（封禁端点）拿到的是 500，运维只能从日志里猜还有哪几台没拆。
            logger.warning("强制销毁：处理租约时出现未预期异常，跳过这一台 (lease=%s)", lease.id, exc_info=True)
    return destroyed


async def _destroy_lease(lease: LeaseView, *, reason: str, provider: SandboxProvider | None = None) -> bool:
    """导出产物 → 销毁机器 → 落终态。返回是否成功。

    任何一步失败都走 `mark_destroy_failed`：下一轮回收会重新抢它（失败不是终态）。
    """
    try:
        backend = provider or get_provider()
    except SandboxError as exc:
        async with async_session_maker() as session:
            await mark_destroy_failed(session, lease.id, error=f"provider 不可用：{exc}")
        return False

    try:
        artifact = await asyncio.wait_for(
            _export_or_none(backend, lease),
            timeout=REAP_OPERATION_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        # 导出是尽力而为：超时按「没有产物」处理，但机器必须继续销毁。
        logger.warning("回收：产物导出超时，跳过产物 (lease=%s)", lease.id)
        artifact = None
    artifact = artifact or lease.artifact_uri
    if artifact and artifact != lease.artifact_uri:
        # 先落库再销毁：否则 destroy 报错时键只活在局部变量里，重试会把它写成 None。
        try:
            async with async_session_maker() as session:
                await set_artifact_uri(session, lease.id, artifact)
        except Exception:  # noqa: BLE001 - 落键失败不该阻止机器回收，但要能查
            logger.warning("回收：产物键落库失败，重试时可能丢失 (lease=%s)", lease.id, exc_info=True)

    try:
        if lease.provider_ref:
            await asyncio.wait_for(
                backend.destroy(lease.provider_ref, owner_tag=owner_tag(lease.user_id)),
                timeout=REAP_OPERATION_TIMEOUT_SECONDS,
            )
    except asyncio.TimeoutError:
        async with async_session_maker() as session:
            await mark_destroy_failed(session, lease.id, error="销毁超时")
        logger.warning("回收：销毁超时 (lease=%s)", lease.id)
        return False
    except SandboxError as exc:
        async with async_session_maker() as session:
            await mark_destroy_failed(session, lease.id, error=f"销毁失败：{exc}")
        logger.warning("回收：销毁失败 (lease=%s)：%s", lease.id, exc)
        return False

    async with async_session_maker() as session:
        await mark_destroyed(session, lease.id, reason=reason, artifact_uri=artifact)
    return True


async def _export_or_none(backend: SandboxProvider, lease: LeaseView) -> str | None:
    """导出产物，失败一律当「没有产物」。
    导出链路里的 `provider.exec` 抛的不是 `SandboxError`（httpx 超时、SDK 内部异常），不在这里
    拦就整台机器都不会被销毁——产物是尽力而为，机器必须回收（否则对象存储抖一下就等于永久占机）。
    `CancelledError` 是 `BaseException`，停机取消照样穿出去，不会被当成导出失败。
    """
    try:
        return await export_workspace(backend, lease, workdir=settings.sandbox_workdir)
    except Exception:  # noqa: BLE001 - 见 docstring
        logger.warning("回收：导出产物时出现未预期异常，继续销毁 (lease=%s)", lease.id, exc_info=True)
        return None


__all__ = [
    "REAP_INTERVAL_SECONDS",
    "ReapSummary",
    "destroy_leases_for_user",
    "reap_once",
    "run_reaper",
]
