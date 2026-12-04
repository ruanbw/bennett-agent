"""维护动作：过期/按用户清理会话行，墓碑回收，以及 API Key 解密审计。"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text

from app.config.secret_box import PREFIX, SecretDecryptError, decrypt_secret
from app.db.base import async_session_maker
from app.db.models.user import AccessToken
from app.db.session_cache import _session_cache_delete

logger = logging.getLogger(__name__)


async def audit_provider_key_decryption() -> list[str]:
    """逐条试解 `model_provider.api_key`，返回解不开的提供商 id（十六进制字符串）。

    必须用原始 SQL：经过 `EncryptedText` 后拿到的已是解密结果，分不清「没配」与「解不开」。
    换 `AUTH_SECRET` 是允许的运维动作，其症状指向填错 key，所以要由启动日志与就绪探针说出真相。
    """
    async with async_session_maker() as session:
        rows = (await session.execute(text("SELECT id, api_key FROM model_provider"))).all()
    broken: list[str] = []
    for row in rows:
        raw = row[1]
        if not raw or not str(raw).startswith(PREFIX):
            continue
        try:
            decrypt_secret(str(raw))
        except SecretDecryptError:
            broken.append(str(row[0]))
    return broken


async def cleanup_expired_access_tokens(lifetime_seconds: int) -> int:
    """删除已过期的会话行，返回删除条数。

    `DatabaseStrategy.read_token` 只把 `created_at` 当过滤条件、从不删行，没有这个维护动作
    表会随登录次数无限增长。用独立会话：调用方通常正处于自己的事务里，这是无关的维护动作。
    """
    if lifetime_seconds <= 0:
        # 与 services/auth.py 的 get_database_strategy 同源：lifetime<=0 时 cutoff 落在现在或未来，
        # 会把全部有效会话当成过期删掉，比不清理危险得多。
        raise ValueError(
            f"cleanup_expired_access_tokens 的 lifetime_seconds 必须 > 0，当前为 {lifetime_seconds}："
            "0/负值会让服务端会话永不过期，按此清理会误删全部有效会话。"
        )

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=lifetime_seconds)
    async with async_session_maker() as session:
        stale = (
            await session.execute(
                select(AccessToken.__table__.c.token).where(AccessToken.__table__.c.created_at < cutoff)
            )
        ).scalars()
        tokens = list(stale)
        await session.execute(delete(AccessToken).where(AccessToken.__table__.c.created_at < cutoff))
        await session.commit()

    # 缓存与库一起清：只删库时，已登出的会话还能从 Redis 里取出来用（最坏到 TTL）。
    for token in tokens:
        await _session_cache_delete(token)
    return len(tokens)


#: 墓碑回收的一条语句完成「删行 → 按用户取 MAX(version) → 推进 purged_before」。
#:
#: 为什么必须是一条 CTE 而不是「先 SELECT、再 DELETE、再 upsert」三段：中间隔开时，另一台设备
#: 完全可能在这几步之间读到「墓碑已经没了、purged_before 还是旧值」的窗口，于是它的游标既不
#: 会被判过期（不报 410），也拉不到那条删除——那个会话就永远留在它本地。删和记账同语句 =
#: 同一事务快照，窗口不存在。
#:
#: `GREATEST` 而不是直接赋值：两个进程/两轮同时回收时，小的那个值不能把大的覆盖回去。
#: 冲突分支要写 `sync_counter.purged_before`（ON CONFLICT 里引用原行必须带表名）。
#: 最后 `count(*)` 只为本函数返回条数（日志与测试用），不影响写入语义。
_TOMBSTONE_PURGE_SQL = text(
    """
WITH purged AS (
    DELETE FROM conversation
    -- CAST 是显式的：text() 里的绑定参数没有声明类型，靠服务端从 `tombstoned_at < $1` 反推
    -- 在部分驱动/计划下会变成「无法确定参数类型」，把一次回收变成启动日志里的一条 warning。
    WHERE deleted AND tombstoned_at IS NOT NULL AND tombstoned_at < CAST(:cutoff AS TIMESTAMPTZ)
    RETURNING user_id, version
), highs AS (
    SELECT user_id, max(version) AS max_version FROM purged GROUP BY user_id
), advanced AS (
    -- version 先给 0：这一行只在「用户还没有 sync_counter 行」时被插入，而不存在计数器的用户
    -- 也就没有任何已发出的版本号，0 正是正确的起点。
    INSERT INTO sync_counter (user_id, version, purged_before)
    SELECT user_id, 0, max_version FROM highs
    ON CONFLICT (user_id) DO UPDATE
        SET purged_before = GREATEST(sync_counter.purged_before, EXCLUDED.purged_before)
    RETURNING user_id
)
SELECT (SELECT count(*) FROM purged) AS purged_rows, (SELECT count(*) FROM highs) AS users
"""
)


async def cleanup_sync_tombstones(retention_days: int, *, now: datetime | None = None) -> int:
    """回收超过保留期的同步墓碑，返回被物理删除的会话行数。

    为什么需要它：`conversation.deleted=true` 的行没有任何删除路径，表只增不减，而每次全量重拉
    都要把全部历史墓碑翻一遍。墓碑是「删除信号」，只在有设备还没收到它时才有价值；过了保留期
    仍没来同步的设备，用 `sync_counter.purged_before` + 410 让它整库重拉更便宜。

    `retention_days <= 0` 表示**永不回收**，直接返回 0 而不是报错：0 是合法配置（想保留全部
    删除信号）。这与 `cleanup_expired_access_tokens` 的 `lifetime_seconds <= 0` 故意不同——那里
    的 0 会把全部有效会话当过期删掉，是危险配置。

    判据只能是 `tombstoned_at`（服务端 now()）：客户端的 `created_at/updated_at` 可被填成 1970，
    那样一条刚写下的墓碑立刻满足回收条件，删除信号对其它设备永久丢失。

    这里**故意不取** push 用的那把 per-user advisory lock：回收的是 30 天前的墓碑，而 push 只会
    写「未删除的会话」与「刚变成墓碑的行」，两者在时间上几乎不可能相交；真撞上也只是 PG 把两条
    语句按行锁排队（条件 DELETE 与 ON CONFLICT DO UPDATE 都是行级的），不会算错数据。为了这个
    不存在的冲突去拿全用户的锁，会把一台机器的回收变成所有 push 的等待源。
    """
    if retention_days <= 0:
        return 0

    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=retention_days)
    async with async_session_maker() as session:
        result = await session.execute(_TOMBSTONE_PURGE_SQL, {"cutoff": cutoff})
        row = result.one()
        await session.commit()

    purged_rows, users = int(row[0] or 0), int(row[1] or 0)
    if purged_rows:
        # 只在真的删了东西时记 info：6 小时一轮的空转日志会把「这次回收了什么」淹掉。
        logger.info("同步墓碑回收: 删除=%d 涉及用户=%d (保留 %d 天)", purged_rows, users, retention_days)
    return purged_rows


async def run_tombstone_sweeper(
    stop: asyncio.Event,
    *,
    retention_days: int,
    interval_seconds: float,
) -> None:
    """常驻的墓碑回收循环：每 `interval_seconds` 跑一轮，`stop` 置位后退。

    为什么必须常驻：回收的触发条件是「时间过去了」，挂不到任何请求路径上（不清理的后果是表无界
    增长，只在几个月的尺度上显现，所以更不会被谁顺手触发）。

    写法与 `services/sandbox/reaper.py:run_reaper` 一致：用 `asyncio.wait_for(stop.wait(), …)`
    而不是 `asyncio.sleep`，停机信号能立刻打断睡眠；单轮失败只记日志不退出，否则一次数据库
    抖动就会永久关掉回收（而它没有任何别的地方会再启动）。

    回收不需要 `pg_advisory_xact_lock` 之外的互斥：多进程同时跑只会各自删掉自己匹配到的行，
    唯一的共享写是 `purged_before = GREATEST(...)`，单调不会回退。
    """
    if retention_days <= 0 or interval_seconds <= 0:
        # 启动那一次调用已经跑过（见 server.lifespan）；这里不建任务，也不打日志噪音。
        logger.info("墓碑回收循环未启动（retention_days=%s interval=%ss）", retention_days, interval_seconds)
        return

    logger.info("墓碑回收循环启动（间隔 %ss，保留 %s 天）", interval_seconds, retention_days)
    while not stop.is_set():
        try:
            await cleanup_sync_tombstones(retention_days)
        except Exception:  # noqa: BLE001 - 单轮失败不能让循环退出，否则再也不回收
            logger.warning("同步墓碑回收失败（下一轮重试）", exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue
    logger.info("墓碑回收循环已停止")


async def delete_user_access_tokens(user_id: uuid.UUID) -> int:
    """删除某个用户的全部会话行，返回删除条数（改密 / 踢人 / 停用账号用）。

    只按 `user_id` 过滤，否则改 A 的密码会把 B 踢下线。必须先读出摘要再删：缓存键就是摘要，
    不知道键名撤销就拖到一个 TTL 才生效。每用户几十条顶天，一次全取不成为负担。
    """
    async with async_session_maker() as session:
        tokens = list(
            (
                await session.execute(
                    select(AccessToken.__table__.c.token).where(AccessToken.__table__.c.user_id == user_id)
                )
            ).scalars()
        )
        result = await session.execute(delete(AccessToken).where(AccessToken.__table__.c.user_id == user_id))
        await session.commit()

    for token in tokens:
        await _session_cache_delete(token)
    rowcount = getattr(result, "rowcount", 0)
    assert isinstance(rowcount, int)  # DML 结果才有 rowcount；替身也按此契约供给
    return rowcount or 0
