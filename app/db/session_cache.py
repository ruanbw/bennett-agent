"""Redis 会话热缓存：`access_token` 摘要 → 行内容的 cache-aside 读写与失效。

刻意与 `models/user.py` 单向依赖：本模块只在函数内 import `AccessToken`（构造缓存命中行），
否则 `models/user.py` 要调用本模块、本模块又在模块层 import 它，形成循环。

撤销用**同一个键上的墓碑值**表示，而不是另开一个 `session_revoked:` 键：

- 命中路径只需一次 `GET` 就能同时回答「是否已撤销」与「行内容」（两键方案是 EXISTS + GET）；
- 回填用 `SET NX`，失败时再 `GET` 判断是不是墓碑。撤销与回填在 Redis 的单线程语义下只有两种
  顺序——先回填后撤销（墓碑覆盖会话）或先撤销后回填（NX 失败、看到墓碑、放弃），都得到正确
  结果，不存在「查完标记、写缓存之前刚好被撤销」的窗口；
- 单键在 Redis Cluster 下不会跨 slot（两键的 Lua 做不到这一点）。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from app.config import settings

if TYPE_CHECKING:
    from app.db.models.user import AccessToken

logger = logging.getLogger(__name__)

#: 撤销墓碑。写成合法 JSON 之外的字节串：`_session_cache_get_checked` 先比墓碑、再解析 JSON，
#: 所以它不会和任何会话行混淆。
_REVOKED_VALUE = b"__revoked__"

#: 墓碑比缓存多活的秒数。
#:
#: 墓碑必须活得比任何缓存行久：缓存 TTL 最多 `redis_session_cache_ttl_seconds`，墓碑要是先过期，
#: 「撤销后又有一次迟到回填」的洞就原样回来了。多留 5 分钟只是容忍时钟与网络抖动。
_REVOCATION_GRACE_SECONDS = 300


def _session_key(hashed_token: str) -> str:
    return f"{settings.redis_key_prefix}:session:{hashed_token}"


def _revocation_ttl() -> int:
    return max(int(settings.redis_session_cache_ttl_seconds), 1) + _REVOCATION_GRACE_SECONDS


async def _session_cache_get_checked(hashed_token: str) -> tuple[bool, AccessToken | None]:
    """一次 GET 返回 `(是否已撤销, 会话行)`；未启用/未命中/故障都返回 `(False, None)`。

    为什么合成一次：命中路径原先要先 EXISTS 撤销标记、再 GET 缓存行，两个 RTT 都在每轮对话的
    首字节之前；而「标记在、行也在」本身是自相矛盾的状态，拆成两次读只会多一次往返。
    """
    if not settings.redis_session_cache_enabled:
        return (False, None)
    from app.services.redis_client import get_redis

    try:
        raw = await get_redis().get(_session_key(hashed_token))
    except Exception:  # noqa: BLE001 - 缓存故障绝不阻塞认证
        logger.warning("读取会话缓存失败，回源数据库", exc_info=True)
        return (False, None)

    if not raw:
        return (False, None)
    if raw == _REVOKED_VALUE:
        return (True, None)

    from app.db.models.user import AccessToken

    try:
        payload = json.loads(raw)
        return (
            False,
            AccessToken(
                token=hashed_token,
                user_id=uuid.UUID(payload["user_id"]),
                created_at=datetime.fromisoformat(payload["created_at"]),
            ),
        )
    except (ValueError, KeyError, TypeError):
        # 结构不认识（版本升级/别的写者）：当作 miss，并让键尽快过期
        logger.warning("会话缓存内容无法解析，已忽略")
        return (False, None)


async def _session_cache_get(hashed_token: str) -> AccessToken | None:
    """从 Redis 取会话行；撤销墓碑与任何故障都按 miss 处理（回源数据库）。

    保留这个函数给「只需要行、不关心撤销状态」的调用方与测试；生产读路径用
    `_session_cache_get_checked`，省掉一次单独的撤销检查。
    """
    _, row = await _session_cache_get_checked(hashed_token)
    return row


async def _session_cache_backfill(hashed_token: str, row) -> bool:  # noqa: ANN001
    """尝试把会话行回填进缓存；返回 `False` **仅**表示「已被撤销」，调用方必须拒绝本次会话。

    `SET NX` 是关键：键上已有墓碑时不写；键上已有别的请求刚回填的有效行时也不写（那一份有效，
    本次调用方仍可继续用自己从库里读到的行）。NX 失败后再 `GET` 一次区分这两种情况——只在
    「键已存在」的少数路径上多一个 RTT，正常回填仍是一个 RTT。

    任何 Redis 故障都返回 `True`（按未撤销处理）：撤销的权威在数据库，缓存层不承担正确性；
    Redis 抖动时把所有人判成已登出，比多读一次数据库危险得多。
    """
    if not settings.redis_session_cache_enabled:
        return True
    ttl = _session_cache_ttl(row.created_at)
    if ttl <= 0:
        # 会话本身就快过期了：不缓存，但仍允许本次请求继续用库里的行。
        return True

    from app.services.redis_client import get_redis

    key = _session_key(hashed_token)
    payload = json.dumps(
        {"user_id": str(row.user_id), "created_at": row.created_at.isoformat()},
        separators=(",", ":"),
    )
    try:
        created = await get_redis().set(key, payload, ex=ttl, nx=True)
        if created:
            return True
        # 键已存在：要么是撤销墓碑（必须拒绝），要么是别的请求刚回填的有效行（可以继续）。
        current = await get_redis().get(key)
        return current != _REVOKED_VALUE
    except Exception:  # noqa: BLE001 - 回填失败只影响下一次读的性能
        logger.warning("写入会话缓存失败（不影响本次请求）", exc_info=True)
        return True


async def _session_cache_set(hashed_token: str, row) -> None:  # noqa: ANN001
    """兼容 `app.db` 的导出名：等价于 `_session_cache_backfill`，**不会覆盖撤销墓碑**。

    保留无条件版本会把「写了墓碑之后又被别的调用方覆盖」重新变成可能；这里直接委托给带 NX
    的回填，路径只有一条，就不存在「某个入口忘了检查撤销」。
    """
    await _session_cache_backfill(hashed_token, row)


async def _session_cache_delete(hashed_token: str) -> None:
    """撤销一个会话的缓存：用墓碑**原子替换**这个键（一次 SET，而不是「写标记 + 删键」两步）。

    为什么不再先写标记再删键：两步之间有一次迟到回填的窗口，而且多一个 RTT。墓碑直接覆盖
    缓存行之后，读路径下一次 GET 看到的就是「已撤销」；回填路径的 `SET NX` 也写不进去。
    失败只告警：库已经是权威状态，缓存最迟随 TTL 过期。
    """
    if not settings.redis_session_cache_enabled:
        return
    from app.services.redis_client import get_redis

    try:
        await get_redis().set(_session_key(hashed_token), _REVOKED_VALUE, ex=_revocation_ttl())
    except Exception:  # noqa: BLE001
        logger.warning("删除会话缓存失败（该会话最迟在缓存 TTL 后失效）", exc_info=True)


def _session_cache_ttl(created_at: datetime) -> int:
    """缓存剩余有效秒数：min(配置上限, 会话剩余寿命)。"""
    lifetime = settings.session_lifetime_seconds
    if lifetime <= 0:
        return 0
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    remaining = int((created_at + timedelta(seconds=lifetime) - datetime.now(timezone.utc)).total_seconds())
    return max(0, min(int(settings.redis_session_cache_ttl_seconds), remaining))
