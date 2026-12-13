"""step-up 再认证 grant：Redis 里「这个用户近期重新输过密码」的短期信号。

grant 的语义刻意很窄：

- 它只回答「最近是否重新认证过」，供聊天求交时决定要不要保留
  `execute` / `manage` / `dangerous` 三个高权限键（见 `app/runtime/permissions.py`）；
- 它**不**替代密码登录：不签发新 cookie、不刷新服务端会话行、不延长登录态；
- 它**不能**突破 `PERMISSION_CEILING`：求交仍在纯函数里做，grant 只是入参之一。

失效口径与审批回执的既有先例一致（`app/services/approval_token.py`）：

- 写入（`POST /api/auth/step-up`）：Redis 写不进去就抛给端点，端点回 503——
  没有落地的 grant 不能假装认证成功；
- 读取（聊天求交前）：Redis 读失败按**无 grant** 处理（fail-closed，由
  `warn_throttled("step_up", …)` 记降级），高权限键被剥掉、工具退回逐次审批，
  对话本身不报错。放行高权限的代价（被攻陷的会话用一个没落地的信号免审批）
  远大于「多问一次」的代价。

键命名跟随全仓惯例 `{redis_key_prefix}:stepup:<user_id>`（与 `:session:` /
`:ratelimit:` / `:inflight:` / `:search:` 同形），多实例与测试靠前缀隔离。
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from app.config import settings

logger = logging.getLogger(__name__)

#: grant 的值。契约固定为字符串 `"1"`：只表达「有」，内容不携带任何身份信息。
GRANT_VALUE = "1"


def step_up_key(user_id: uuid.UUID | str) -> str:
    """grant 的 Redis 键：`<redis_key_prefix>:stepup:<user_id>`。"""
    return f"{settings.redis_key_prefix}:stepup:{user_id}"


def _ttl_seconds() -> int:
    """grant 的 TTL（秒）；下限 1 是给 Redis `EX` 的硬约束，不是产品取值。"""
    return max(int(settings.auth_step_up_ttl_seconds), 1)


async def grant_step_up(user_id: uuid.UUID | str) -> None:
    """写入 grant（值 `"1"`，TTL 见 `auth_step_up_ttl_seconds`，默认 300 秒）。

    异常不在这里吞：调用方（step-up 端点）须把 Redis 不可用翻译成 503，
    静默成功会让客户端以为已再认证、聊天求交却找不到 grant。
    """
    from app.services.redis_client import get_redis

    await get_redis().set(step_up_key(user_id), GRANT_VALUE, ex=_ttl_seconds())


async def has_step_up_grant(user_id: uuid.UUID | str | None) -> bool:
    """当前用户是否持有有效 grant；无身份、未命中、Redis 故障一律 `False`（失败关闭）。

    `user_id=None` 只可能是测试或非 HTTP 调用方：没有身份就没有可归属的 grant，
    按无 grant 处理，与求交那侧「三键剥掉」对齐。
    """
    if user_id is None:
        return False
    from app.services.redis_client import get_redis, warn_throttled

    try:
        raw = await get_redis().get(step_up_key(user_id))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 与 approval_token 同口径：读不到就按无 grant 拒绝高权限
        warn_throttled(
            "step_up",
            "读取 step-up grant 失败，已按无 grant 剥掉高权限键（fail-closed）。",
        )
        return False
    # 客户端 `decode_responses=False` 时读回 `b"1"`，测试替身可能回 `"1"`/`1`/`True`：都认，
    # 其余任何值（含空与 `None`）按无 grant。写方只写 `GRANT_VALUE`，这里放宽读形不放宽写形。
    return raw in (GRANT_VALUE, GRANT_VALUE.encode(), 1, True)


__all__ = [
    "GRANT_VALUE",
    "grant_step_up",
    "has_step_up_grant",
    "step_up_key",
]
