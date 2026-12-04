"""Redis 会话热缓存：`access_token` 摘要 → 行内容的 cache-aside 读写与失效。

刻意与 `models/user.py` 单向依赖：本模块只在函数内 import `AccessToken`（构造缓存命中行），
否则 `models/user.py` 要调用本模块、本模块又在模块层 import 它，形成循环。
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

#: 撤销标记（`<prefix>:session_revoked:<摘要>`）比缓存多活的秒数。
#:
#: 标记必须活得比任何缓存行久：缓存 TTL 最多 `redis_session_cache_ttl_seconds`，标记要是先过期，
#: 「撤销后又有一次迟到回填」的洞就原样回来了。多留 5 分钟只是容忍时钟与网络抖动。
_REVOCATION_GRACE_SECONDS = 300


def _revoked_key(hashed_token: str) -> str:
    return f"{settings.redis_key_prefix}:session_revoked:{hashed_token}"


def _revocation_ttl() -> int:
    return max(int(settings.redis_session_cache_ttl_seconds), 1) + _REVOCATION_GRACE_SECONDS


async def _session_cache_get(hashed_token: str) -> AccessToken | None:
    """从 Redis 取会话行；未启用/未命中/任何故障都返回 None，即回源数据库。

    刻意不抛异常：认证路径上多一个可失败的依赖，等于把 Redis 抖动升级成全站 401。
    """
    if not settings.redis_session_cache_enabled:
        return None
    from app.services.redis_client import get_redis

    try:
        raw = await get_redis().get(f"{settings.redis_key_prefix}:session:{hashed_token}")
    except Exception:  # noqa: BLE001 - 缓存故障绝不阻塞认证
        logger.warning("读取会话缓存失败，回源数据库", exc_info=True)
        return None
    if not raw:
        return None
    from app.db.models.user import AccessToken

    try:
        payload = json.loads(raw)
        return AccessToken(
            token=hashed_token,
            user_id=uuid.UUID(payload["user_id"]),
            created_at=datetime.fromisoformat(payload["created_at"]),
        )
    except (ValueError, KeyError, TypeError):
        # 结构不认识（版本升级/别的写者）：当作 miss，并让键尽快过期
        logger.warning("会话缓存内容无法解析，已忽略")
        return None


async def _session_cache_set(hashed_token: str, row) -> None:  # noqa: ANN001
    """把会话行写进 Redis，TTL 取「缓存上限」与「会话剩余寿命」的较小值。

    缓存不能比会话本身活得更久，否则已过期的会话还能从缓存里被取出来。
    """
    if not settings.redis_session_cache_enabled:
        return
    ttl = _session_cache_ttl(row.created_at)
    if ttl <= 0:
        return
    from app.services.redis_client import get_redis

    payload = json.dumps(
        {"user_id": str(row.user_id), "created_at": row.created_at.isoformat()},
        separators=(",", ":"),
    )
    try:
        await get_redis().set(
            f"{settings.redis_key_prefix}:session:{hashed_token}",
            payload,
            ex=ttl,
        )
    except Exception:  # noqa: BLE001 - 回填失败只影响下一次读的性能
        logger.warning("写入会话缓存失败（不影响本次请求）", exc_info=True)


async def _session_cache_mark_revoked(hashed_token: str) -> None:
    """写「这个摘要已被撤销」的标记，TTL 比缓存本身更长。

    为什么光删键不够：`get_by_token` 的顺序是「查缓存 → 回源库 → 回填缓存」。一次并发请求完全可能
    在库查询返回后、回填之前被撤销（登出 / 改密 / 踢人删掉了行并删掉了键），于是它紧接着把**已经
    删除的会话**写回 Redis，TTL 60 秒——「撤销立即生效」实际变成最多 60 秒的窗口。
    有了标记，回填路径会先看到它并直接放弃写（见 `models/user.py:get_by_token`）。

    失败只告警：Redis 不可用时缓存本来也不会命中，撤销仍由数据库（唯一的权威）保证。
    """
    if not settings.redis_session_cache_enabled:
        return
    from app.services.redis_client import get_redis

    try:
        await get_redis().set(_revoked_key(hashed_token), b"1", ex=_revocation_ttl())
    except Exception:  # noqa: BLE001 - 标记写失败不该让登出失败
        logger.warning("写入会话撤销标记失败（撤销仍以数据库为准）", exc_info=True)


async def _session_cache_is_revoked(hashed_token: str) -> bool:
    """这个摘要是否已被撤销。任何故障都返回 False（= 没有标记）。

    刻意「失败即未撤销」：Redis 抖动时把所有人判成已登出，比多读一次数据库危险得多。撤销本身
    已经先落在数据库上（删行），所以这里只是在缓存层挡住迟到回填，不承担正确性。
    """
    if not settings.redis_session_cache_enabled:
        return False
    from app.services.redis_client import get_redis

    try:
        return bool(await get_redis().exists(_revoked_key(hashed_token)))
    except Exception:  # noqa: BLE001 - 缓存故障绝不阻塞认证
        logger.warning("读取会话撤销标记失败，按未撤销处理", exc_info=True)
        return False


async def _session_cache_delete(hashed_token: str) -> None:
    """撤销一个会话的缓存：**先**写撤销标记，再删缓存键。

    顺序不能反：先删键再写标记的话，中间那次迟到回填仍有机会把已删除的会话写回去（它看到键不
    存在、也没看到标记），窗口只是从 60 秒缩到几毫秒，而不是消失。任何一步失败都只告警——
    库已经是权威状态，缓存最迟随 TTL 过期。
    """
    if not settings.redis_session_cache_enabled:
        return
    await _session_cache_mark_revoked(hashed_token)
    from app.services.redis_client import get_redis

    try:
        await get_redis().delete(f"{settings.redis_key_prefix}:session:{hashed_token}")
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
