"""同步唤醒的 Redis 实现（`app/services/sync_notifier.RedisNotifier`）。

Redis 走 conftest 注入的 fakeredis（`get_redis()` 返回它）：模拟「另一个进程」就是直接
往同一假 Redis 的频道 publish 一条。fakeredis 2.40 的 pubsub `listen()` 迭代可用
（`get_message()` 不可靠，所以实现里也只用 `listen()`）。
"""

from __future__ import annotations

import asyncio
import time
import uuid

from app.config import settings
from app.services import sync_notifier
from app.services.redis_client import get_redis


async def _wait_elapsed(subscription, budget: float = 1.0) -> float:  # noqa: ANN001
    started = time.monotonic()
    await subscription.wait(budget)
    return time.monotonic() - started


async def test_local_notify_still_wakes_a_redis_notifier_waiter():
    """本进程 notify 照旧立刻唤醒（既有 InMemory 语义在 Redis 实现上不回归）。"""
    notifier = sync_notifier.RedisNotifier(client=get_redis())
    user_id = uuid.uuid4()
    try:
        async with notifier.subscribe(user_id) as subscription:
            notifier.notify(user_id)
            assert await _wait_elapsed(subscription) < 0.5
    finally:
        await notifier.aclose()


async def test_remote_publish_wakes_the_local_waiter():
    """模拟另一进程 publish → 本地 subscribe 的 wait 被唤醒。"""
    notifier = sync_notifier.RedisNotifier(client=get_redis())
    user_id = uuid.uuid4()
    try:
        async with notifier.subscribe(user_id) as subscription:
            await get_redis().publish(
                sync_notifier.sync_change_channel(),
                str(user_id).encode(),
            )
            assert await _wait_elapsed(subscription) < 0.5
    finally:
        await notifier.aclose()


async def test_other_users_message_does_not_wake_this_waiter():
    """别的 user_id 的消息不唤醒本用户等待者；随后本用户的消息照常唤醒。"""
    notifier = sync_notifier.RedisNotifier(client=get_redis())
    user_id = uuid.uuid4()
    other_id = uuid.uuid4()
    try:
        async with notifier.subscribe(user_id) as subscription:
            await get_redis().publish(
                sync_notifier.sync_change_channel(),
                str(other_id).encode(),
            )
            # 等一小段：转发完别人的消息也应只是超时返回，不得提前。
            assert await _wait_elapsed(subscription, budget=0.3) >= 0.25

            await get_redis().publish(
                sync_notifier.sync_change_channel(),
                str(user_id).encode(),
            )
            assert await _wait_elapsed(subscription) < 0.5
    finally:
        await notifier.aclose()


async def test_notify_publishes_the_user_id_on_the_prefixed_channel():
    """notify 的 payload 形状：频道带 redis_key_prefix，payload 是 user_id 字符串的字节。"""
    redis = get_redis()
    channel = sync_notifier.sync_change_channel()
    assert channel == f"{settings.redis_key_prefix}:sync_changes"

    notifier = sync_notifier.RedisNotifier(client=redis)
    user_id = uuid.uuid4()
    pubsub = redis.pubsub(ignore_subscribe_messages=True)
    await pubsub.subscribe(channel)
    try:

        async def _next_message():
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    return message
            raise AssertionError("pubsub 结束了但没有消息")  # pragma: no cover - listen 不会空转结束

        receive_task = asyncio.create_task(_next_message())
        notifier.notify(user_id)
        message = await asyncio.wait_for(receive_task, timeout=2.0)

        assert message["channel"] in (channel, channel.encode())
        assert message["data"] == str(user_id).encode()
    finally:
        await pubsub.aclose()
        await notifier.aclose()


class _BrokenRedis:
    """publish 与 pubsub 都失败的替身：模拟 Redis 连不上。"""

    def pubsub(self, **_kwargs):  # noqa: ANN003, ANN201
        raise RuntimeError("redis down")

    async def publish(self, *_args, **_kwargs):  # noqa: ANN002, ANN003, ANN201
        raise RuntimeError("redis down")


async def test_redis_failure_degrades_to_local_wake_without_raising():
    """Redis 失败：notify 不抛错、subscribe 照常交出可用的本地订阅并降级到进程内。"""
    notifier = sync_notifier.RedisNotifier(client=_BrokenRedis())
    user_id = uuid.uuid4()
    try:
        notifier.notify(user_id)  # 不抛错（发布任务在后台失败，只降级）
        await asyncio.sleep(0.05)  # 让后台发布任务跑完并完成降级判定
        assert notifier._degraded is True  # noqa: SLF001

        async with notifier.subscribe(user_id) as subscription:
            notifier.notify(user_id)
            assert await _wait_elapsed(subscription) < 0.5
    finally:
        await notifier.aclose()


async def test_get_notifier_defaults_to_redis_notifier():
    """默认单例是 Redis 实现；构造本身不联网，测试注入/清空仍可用。"""
    sync_notifier.set_notifier_for_tests(None)
    notifier = sync_notifier.get_notifier()
    try:
        assert isinstance(notifier, sync_notifier.RedisNotifier)
    finally:
        if isinstance(notifier, sync_notifier.RedisNotifier):
            await notifier.aclose()
        sync_notifier.set_notifier_for_tests(None)
