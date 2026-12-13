"""维护动作：过期/按用户清理会话行，墓碑回收，以及 API Key 解密审计。"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text

from app.config.secret_box import PREFIX, SecretDecryptError, decrypt_secret
from app.db.base import async_session_maker
from app.db.models.attachment import Attachment
from app.db.models.user import AccessToken
from app.db.session_cache import _session_cache_delete
from app.services.storage import ObjectStoreError, get_object_store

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


#: 回收的第一句：找出本轮有「过期墓碑」的用户，按用户分组处理。
#:
#: 分组是为了锁粒度：能拿来当锁键的只有 user_id（见 `sync_service._lock_user`），而回收必须与
#: push 用**同一把**锁，否则两边的加锁顺序会成环（见 `_purge_user_tombstones` 的说明）。
#: 用户数远小于行数（一个用户几十上百条墓碑），逐用户两条语句的代价可以接受。
#:
#: 这里只读、不持锁：它只是「谁需要处理」的快照，真正的判定在下面两条语句里按同一 cutoff 重做，
#: 所以快照里多出来的用户最多让下一轮白跑一次。
_TOMBSTONE_USERS_SQL = text(
    """
SELECT DISTINCT user_id FROM conversation
-- CAST 是显式的：text() 里的绑定参数没有声明类型，靠服务端从 `tombstoned_at < $1` 反推
-- 在部分驱动/计划下会变成「无法确定参数类型」，把一次回收变成日志里的一条 warning。
WHERE deleted AND tombstoned_at IS NOT NULL AND tombstoned_at < CAST(:cutoff AS TIMESTAMPTZ)
"""
)

#: 回收的第二句：推进 `sync_counter.purged_before`（锁 sync_counter 的行）。
#:
#: 必须是**先** counter 后 conversation，与 push 的加锁顺序完全一致：push 在用户锁内先 refill
#: `sync_counter`（`ON CONFLICT DO UPDATE` 拿行锁）再 upsert `conversation`；回收若反过来先 DELETE
#: conversation（锁会话行）再 upsert sync_counter，两条路径就构成「A 持 X 等 Y、B 持 Y 等 X」的环，
#: PG 会挑一个 abort —— 而 push 只捕获 `IntegrityError`，于是客户端拿到 500 且重试同一批永远 500。
#:
#: `max(version)` 取的是「即将被删的那批墓格里最大的版本」，它必须在删除之前读：删完就再也查不到
#: 这些版本号，而游标停在它们之前的客户端正是靠这个值收到 410 去全量重拉。
#: `HAVING count(*) > 0` 让「没有过期墓碑」的用户完全不碰 sync_counter：否则一轮回收会给全表用户
#: 各插一行 version=0 的计数器（无害但纯写放大，还会把冷用户的行锁进 WAL）。
#:
#: `GREATEST` 而不是直接赋值：两轮/两进程（多 worker）同时回收时，小的那个值不能把大的覆盖回去
#: ——回退会让「游标已经落后于被回收的墓碑」重新变得不可见，那台设备就再也不全量重拉了。
#: 冲突分支要写 `sync_counter.purged_before`（ON CONFLICT 里引用原行必须带表名）。
_TOMBSTONE_COUNTER_SQL = text(
    """
INSERT INTO sync_counter (user_id, version, purged_before)
SELECT CAST(:user_id AS UUID), 0, max(version) FROM conversation
WHERE user_id = CAST(:user_id AS UUID)
  AND deleted AND tombstoned_at IS NOT NULL
  AND tombstoned_at < CAST(:cutoff AS TIMESTAMPTZ)
HAVING count(*) > 0
ON CONFLICT (user_id) DO UPDATE
    SET purged_before = GREATEST(sync_counter.purged_before, EXCLUDED.purged_before)
"""
)

#: 回收的第三句：真正删掉这个用户的过期墓碑。条件与上面那句逐字相同——
#: 两句用同一 cutoff、同一 user_id，中间又持着该用户的 advisory lock（push 改不了这些行），
#: 所以「记了多少版本」与「删了哪些行」不会错位。
_TOMBSTONE_DELETE_SQL = text(
    """
DELETE FROM conversation
WHERE user_id = CAST(:user_id AS UUID)
  AND deleted AND tombstoned_at IS NOT NULL
  AND tombstoned_at < CAST(:cutoff AS TIMESTAMPTZ)
"""
)


async def _purge_user_tombstones(user_id: uuid.UUID, cutoff: datetime) -> int:
    """回收**一个**用户的过期墓碑，返回删除条数；一个事务三句：锁 → counter → conversation。

    锁顺序是这段代码的全部要点：它必须与 `sync_service._push_once` 一致（先 `sync_counter`、
    后 `conversation`），并且持着**同一把** per-user advisory lock。原先这里是一条
    `WITH purged AS (DELETE ...) INSERT ... ON CONFLICT` 的 CTE：先删会话行（锁行）、再 upsert 计数器，
    顺序与 push 正好相反。两边交错时 PG 检出环、挑一个事务 abort，而 push 只捕获 `IntegrityError`，
    `DeadlockDetected` 会变成 500——客户端重试同一批仍然是同一个 500。取了同一把锁之后，同一个
    用户的 push 与回收被串行化，环就不可能形成。

    `_lock_user` 用局部 import：`app/db/__init__.py` 在模块层 import 本模块，而
    `sync_service` 又从 `app.db` 取模型，模块层互相 import 会在「先导入 app.db」的那条路径上炸。
    """
    from app.services.sync_service import _lock_user

    async with async_session_maker() as session, session.begin():
        # 第一句就上锁：它之后的读与写都与该用户的 push 互斥（push 也是先取这把锁）。
        await _lock_user(session, user_id)
        await session.execute(_TOMBSTONE_COUNTER_SQL, {"user_id": str(user_id), "cutoff": cutoff})
        result = await session.execute(_TOMBSTONE_DELETE_SQL, {"user_id": str(user_id), "cutoff": cutoff})
        rowcount = getattr(result, "rowcount", 0) or 0
        assert isinstance(rowcount, int)  # DML 结果才有 rowcount；替身也按此契约供给

    return rowcount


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

    逐用户处理（而不是一条跨用户的 CTE）：锁的粒度只能是 user_id，而「先 counter 后 conversation」
    的加锁顺序必须与 push 一致才不会死锁——见 `_purge_user_tombstones`。每个用户独立事务，所以
    回收对一个用户的等待（push 持锁）不会拖住其他用户；单个用户失败只记日志跳过他，
    否则一个反复超时的用户会让所有人的墓碑都永远收不掉。
    """
    if retention_days <= 0:
        return 0

    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=retention_days)
    async with async_session_maker() as session:
        user_ids = list((await session.execute(_TOMBSTONE_USERS_SQL, {"cutoff": cutoff})).scalars())

    purged_rows = 0
    purged_users = 0
    for user_id in user_ids:
        try:
            removed = await _purge_user_tombstones(user_id, cutoff)
        except Exception:  # noqa: BLE001 - 单个用户失败（锁超时/死锁受害者）不能中断整轮
            logger.warning("回收同步墓碑失败，跳过该用户（下一轮重试）: user=%s", user_id, exc_info=True)
            continue
        purged_rows += removed
        if removed:
            purged_users += 1

    if purged_rows:
        # 只在真的删了东西时记 info：6 小时一轮的空转日志会把「这次回收了什么」淹掉。
        logger.info("同步墓碑回收: 删除=%d 涉及用户=%d (保留 %d 天)", purged_rows, purged_users, retention_days)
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

    多进程/多轮同时回收**不需要额外互斥**：每个用户的那三句都在同一把 per-user advisory lock 与
    同一个事务里（见 `_purge_user_tombstones`），后来者只会排队，删到的是同一批已过期的行；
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


#: 单轮附件回收的上限：孤儿通常只有几个，但一次「上传后集体失败」可能积下几百个；
#: 分批删避免一条 DELETE 长时间持锁，也避免一次性对对象存储发几百个并发请求。
ATTACHMENT_GC_BATCH = 200

#: 附件回收循环的间隔（秒）。孤儿只在「上传成功但一直没被聊天引用」时产生，
#: 6 小时一轮足够，和墓碑回收共用同一个节奏。
ATTACHMENT_SWEEP_INTERVAL_SECONDS = 6 * 60 * 60


async def cleanup_unused_attachments(retention_hours: int) -> int:
    """删除「上传后从未被聊天引用」的附件，返回真正删掉的行数。

    顺序是**先条件删行、后删对象**，与旧实现相反。旧写法先 SELECT 一批 id、删对象，
    再按 id 无条件删行：聊天侧在这中间把某条 `used_at` 写上去时，对象已经被删，行还会
    被一起删掉——用户刚发出的附件变成「读取失败 → 重新上传也不行」的死状态。

    现在用一条 `DELETE ... WHERE used_at IS NULL RETURNING storage_key` 把「判定 + 删除」
    合并成原子操作（聊天侧的 `SELECT ... FOR UPDATE` 与它串行），提交后再删对象。代价是
    对象删除失败时行已经没了、键只留在日志里（桶里多一个孤儿对象）；这比删掉用户刚引用的
    附件要好——前者是存储成本，后者是数据事故。

    `used_at` 由聊天请求在解析附件时写入（见 `services/attachments/service.py`），
    所以「创建超过保留期且没有 used_at」等价于「用户传了但从来没发出去」。
    """
    if retention_hours <= 0:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(hours=retention_hours)
    async with async_session_maker() as session:
        batch = (
            select(Attachment.id)
            .where(Attachment.used_at.is_(None), Attachment.created_at < cutoff)
            .order_by(Attachment.created_at)
            .limit(ATTACHMENT_GC_BATCH)
            .scalar_subquery()
        )
        storage_keys = list(
            (
                await session.execute(
                    delete(Attachment).where(Attachment.id.in_(batch)).returning(Attachment.storage_key)
                )
            )
            .scalars()
            .all()
        )
        await session.commit()

    if not storage_keys:
        return 0

    store = get_object_store()
    failed = 0
    for storage_key in storage_keys:
        try:
            await store.delete(storage_key)
        except ObjectStoreError:
            # 行已经删了，无法重试；把键留在日志里供运维清理桶内孤儿对象。
            failed += 1
            logger.warning("删除孤儿附件对象失败（行已删除，对象成为孤儿）: key=%s", storage_key, exc_info=True)

    logger.info(
        "孤儿附件回收: 删除行=%d 对象失败=%d (保留 %d 小时)",
        len(storage_keys),
        failed,
        retention_hours,
    )
    return len(storage_keys)


async def run_attachment_sweeper(
    stop: asyncio.Event,
    *,
    retention_hours: int,
    interval_seconds: float = ATTACHMENT_SWEEP_INTERVAL_SECONDS,
) -> None:
    """常驻的孤儿附件回收循环；写法与 `run_tombstone_sweeper` 一致。

    单轮失败只记日志：对象存储的瞬时故障不该永久关掉回收（它没有别的地方会再启动）。
    """
    if retention_hours <= 0 or interval_seconds <= 0:
        logger.info("附件回收循环未启动（retention=%sh interval=%ss）", retention_hours, interval_seconds)
        return

    while not stop.is_set():
        try:
            await cleanup_unused_attachments(retention_hours)
        except Exception:  # noqa: BLE001 - 单轮失败不能让循环退出
            logger.warning("孤儿附件回收失败（下一轮重试）", exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue
    logger.info("附件回收循环已停止")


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
