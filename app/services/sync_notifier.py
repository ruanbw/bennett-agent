"""长轮询唤醒端口：把「这个用户有新版本了」的信号从写入方传给正在挂起的 pull。

两个实现：

- `InMemoryNotifier`：单进程实现。唤醒表在进程内存里，`uvicorn --workers 2` 以上部署时
  A 进程的写入唤不醒 B 进程的等待方，它只会静默等到 long_poll 超时。
- `RedisNotifier`：本地信号语义与 `InMemoryNotifier` 完全一致，外加 Redis pub/sub 转发：
  任意进程 `notify` 都往同一频道发布 user_id，每个进程用一个常驻转发任务把收到的消息
  路由回本地等待者。代价是多一次 Redis 往返，收益是多 worker 下唤醒不再静默失效。

`get_notifier()` 默认构造 `RedisNotifier`（惰性：构造时不联网，首次 `subscribe` 或带事件
循环的 `notify` 时才碰 Redis）。Redis 连不上或发布/订阅失败时，该实例**失败即降级**：置
降级标志、记一条节流告警并计入 `redis_unavailable_total{reason="sync_notifier"}`，之后只走
本地唤醒、不再逐次试连（每次试连都要付连接/套接字超时）。不把全局单例换成新的
`InMemoryNotifier`：在飞的订阅持有旧实例的信号表，换实例会把它们孤儿化；留在原实例里降级
在行为上等价（只剩本地唤醒），且没有孤儿窗口。恢复靠进程重启，或 `reset_notifier()` 后重新
构造。订阅要在**查版本号之前**完成，否则查完与挂起之间的写入会丢唤醒——两个实现都满足。

`notify()` 必须在事务提交之后调用：提交前唤醒会让等待方读到旧版本号，白等一轮。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol
from weakref import WeakValueDictionary

from app.config import settings

logger = logging.getLogger(__name__)


class ChangeSubscription(Protocol):
    """一次挂起。只能由 `ChangeNotifier.subscribe()` 产出。"""

    async def wait(self, timeout: float) -> None:
        """挂起到有变更或超时。超时是长轮询的正常出口，不抛异常。"""


class ChangeNotifier(Protocol):
    """唤醒能力的最小接口：调用方只认它，不认具体实现。"""

    def notify(self, user_id: uuid.UUID) -> None:
        """通知该用户有新版本。必须在事务提交之后调用。"""

    def subscribe(self, user_id: uuid.UUID) -> contextlib.AbstractAsyncContextManager[ChangeSubscription]:
        """注册等待方，进入上下文时即就绪。

        调用方必须在**查版本号之前**进入这个上下文：反过来的话，落在「查完」与「开始等」
        之间的写入会丢唤醒，等待方只能白等到超时。
        """
        ...


class InMemoryNotifier:
    """单进程实现：每用户一个自增世代号 + 一组等待方各自的事件。

    **不能用「每用户一个共享 `asyncio.Event`」**：`subscribe` 进入时必须先 `clear()`（否则
    上一个等待方留下的 set 状态会立刻返回），而 `clear()` 作用于所有人——A 已订阅、尚未
    `wait()` 时 B 进来 clear 一下，就把这期间到达的 `notify` 吐掉了，A 只能白等到超时。
    改成每个等待方一个独立事件后，谁的唤醒也吐不掉谁的。

    世代号（`generation`）是协议的一部分：唤醒信号是「世代变过了」而不只是「事件被 set」，
    所以将来谁把事件换成需要 clear 的实现，也不会重新引入上面那个吞唤醒的 bug。

    `WeakValueDictionary`：没有请求在等的时候条目会被回收，不会因为历史用户数量增长而泄漏内存。
    `asyncio.Event` 绑定创建时的 event loop，跨 loop 复用会抛「bound to a different event loop」，
    所以换 loop（测试、进程重启）要整个换掉实例，而不是只清表。
    """

    def __init__(self) -> None:
        self._signals: WeakValueDictionary[uuid.UUID, _UserSignals] = WeakValueDictionary()

    def notify(self, user_id: uuid.UUID) -> None:
        signals = self._signals.get(user_id)
        if signals is None:
            # 没人在等：什么都不用做，下一个订阅方会先自己查一遍版本号。
            return
        signals.generation += 1
        for event in signals.waiters:
            event.set()

    @contextlib.asynccontextmanager
    async def subscribe(self, user_id: uuid.UUID) -> AsyncIterator[ChangeSubscription]:
        # 不 clear 任何东西：新等待方拿到的是自己的事件，而基线世代号让「已订阅读、尚未
        # wait 之间到达的唤醒」也能立刻返回。
        signals = self._signals.get(user_id)
        if signals is None:
            signals = _UserSignals()
            self._signals[user_id] = signals
        event = asyncio.Event()
        signals.waiters.append(event)
        try:
            yield _GenerationSubscription(signals, event, signals.generation)
        finally:
            with contextlib.suppress(ValueError):
                signals.waiters.remove(event)


def sync_change_channel() -> str:
    """同步唤醒的 Redis 频道：跟随全仓键命名 `<redis_key_prefix>:sync_changes`。

    频道本身不带用户维度（一条常驻订阅服务本进程所有用户），payload 是 user_id 的字符串
    形式，转发任务按 payload 路由到本地等待者。
    """
    return f"{settings.redis_key_prefix}:sync_changes"


class RedisNotifier(InMemoryNotifier):
    """Redis pub/sub 实现：在进程内信号之上补上跨进程转发。

    本地语义全部继承自 `InMemoryNotifier`（每等待方独立事件 + generation 基线）。本类只加三件事：

    - `notify` 先本地唤醒，再（有事件循环时）把 user_id 发布到 Redis 频道；发布在后台任务里
      做——`notify` 是同步协议，写路径已经提交，发布失败只告警并降级，不抛回调用方，最坏
      退回等长轮询超时，与单进程实现的历史行为一致，只是这次有日志和指标。
    - `subscribe` 进入时惰性启动转发任务：进程级一条订阅常驻到实例关闭，不按订阅方数量建连。
      先建本地信号、再订阅 Redis、最后才交出订阅对象，保证远程消息落在「查版本号之前」也能
      被 generation 基线接住（延迟到达的转发只会让 `wait` 看到基线已变而立即返回）。
    - 本地 `notify` 发布的消息会被自己的转发任务再收回来执行一次本地唤醒。重复一次无害：
      generation 只增、事件的 `set` 幂等，等待方看到的仍是「基线变过了」。

    生命周期：转发任务不用引用计数回收——第一个 `subscribe` 拉起后常驻，直到 `aclose()`
    （`close_notifier()` 在 server lifespan 关闭路径、关 Redis 连接池之前调用它）或进程退出。
    """

    def __init__(self, client: Any | None = None) -> None:  # noqa: ANN401 - 注入点：真 client 与测试替身同接口
        super().__init__()
        self._client = client
        self._degraded = False
        self._closed = False
        self._pubsub: Any | None = None  # noqa: ANN401
        self._forward_task: asyncio.Task | None = None
        self._ensure_lock: asyncio.Lock | None = None
        self._publish_tasks: set[asyncio.Task] = set()

    def _redis(self) -> Any:  # noqa: ANN401
        if self._client is not None:
            return self._client
        from app.services.redis_client import get_redis

        return get_redis()

    def _mark_degraded(self, message: str) -> None:
        """Redis 路径失败即降级：置标志（后续 notify/subscribe 不再试连）并节流告警。"""
        self._degraded = True
        from app.services.redis_client import warn_throttled

        warn_throttled("sync_notifier", message)

    def notify(self, user_id: uuid.UUID) -> None:
        # 本地唤醒照旧且在前：同进程等待方不等 Redis 往返。
        super().notify(user_id)
        if self._degraded or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 同步协议无处 await：没有事件循环就发不了。只告警不抛——唤醒只是提示，
            # 等待方最坏等到长轮询超时（查版本号那一步仍能看到已提交的新版本）。
            self._mark_degraded(
                "同步唤醒无运行中的事件循环，跳过 Redis 发布并降级为进程内唤醒；"
                "多 worker 下跨进程唤醒将失效，只等长轮询超时。"
            )
            return
        task = loop.create_task(self._publish(user_id))
        # 强引用：create_task 返回的任务若没人持引用，事件循环只持弱引用，随时可能被回收。
        self._publish_tasks.add(task)
        task.add_done_callback(self._publish_tasks.discard)

    async def _publish(self, user_id: uuid.UUID) -> None:
        try:
            await self._redis().publish(sync_change_channel(), str(user_id))
        except Exception:  # noqa: BLE001 - 写路径已提交，发布失败只降级不抛
            self._mark_degraded(
                "同步唤醒 Redis 发布失败，已降级为进程内唤醒；"
                "多 worker 下跨进程唤醒将失效，只等长轮询超时。"
            )

    @contextlib.asynccontextmanager
    async def subscribe(self, user_id: uuid.UUID) -> AsyncIterator[ChangeSubscription]:
        # 先让本地信号存在（远程消息在此期间到达会被 generation 接住），再订阅 Redis，
        # 最后才交出订阅对象：调用方随后查版本号，落在窗口里的写入不会丢唤醒。
        async with super().subscribe(user_id) as subscription:
            await self._ensure_forwarding()
            yield subscription

    async def _ensure_forwarding(self) -> bool:
        """确保转发任务在跑；失败即降级并返回 False（订阅本身照常可用，走本地唤醒）。"""
        if self._degraded or self._closed:
            return False
        if self._forward_task is not None and not self._forward_task.done():
            return True
        if self._ensure_lock is None:
            self._ensure_lock = asyncio.Lock()
        async with self._ensure_lock:
            # 等锁期间可能已有另一个 subscribe 把任务拉起来了。
            if self._forward_task is not None and not self._forward_task.done():
                return True
            try:
                pubsub = self._redis().pubsub(ignore_subscribe_messages=True)
                await pubsub.subscribe(sync_change_channel())
            except Exception:  # noqa: BLE001 - 连不上 Redis 时降级，pull 不能因为唤醒通道挂掉而 500
                self._mark_degraded(
                    "同步唤醒 Redis 订阅失败，已降级为进程内唤醒；"
                    "多 worker 下跨进程唤醒将失效，只等长轮询超时。"
                )
                return False
            self._pubsub = pubsub
            self._forward_task = asyncio.create_task(self._forward(pubsub), name="sync-notifier-forward")
            return True

    async def _forward(self, pubsub: Any) -> None:  # noqa: ANN401
        try:
            async for message in pubsub.listen():
                if not isinstance(message, dict) or message.get("type") != "message":
                    continue
                raw = message.get("data")
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                try:
                    user_id = uuid.UUID(str(raw))
                except (TypeError, ValueError):
                    # 频道被别的发布方写了非 uuid 的东西：跳过这条，不影响其他消息。
                    continue
                InMemoryNotifier.notify(self, user_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 转发断在半路与发布失败同处置：降级，只等超时
            self._mark_degraded(
                "同步唤醒 Redis 转发中断，已降级为进程内唤醒；"
                "多 worker 下跨进程唤醒将失效，只等长轮询超时。"
            )
        finally:
            with contextlib.suppress(Exception):  # noqa: BLE001 - 收尾失败不遮蔽取消/降级
                await pubsub.aclose()

    async def aclose(self) -> None:
        """停转发任务并取消在飞的发布（进程关闭路径用）。调用后实例只剩本地唤醒。"""
        self._closed = True
        task, self._forward_task = self._forward_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._publish_tasks:
            pending = list(self._publish_tasks)
            for pending_task in pending:
                pending_task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


@dataclass
class _UserSignals:
    """一个用户当前的唤醒状态。`waiters` 里每个元素只被一个订阅方持有。"""

    #: 每次 `notify` +1。订阅时记基线，`wait` 先比它——比事件更可靠地表达「期间已经被
    #: 唤醒过了」（事件被谁 clear 掉也不影响这个判断）。
    generation: int = 0
    waiters: list[asyncio.Event] = field(default_factory=list)


class _GenerationSubscription:
    def __init__(self, signals: _UserSignals, event: asyncio.Event, baseline: int) -> None:
        self._signals = signals
        self._event = event
        self._baseline = baseline

    async def wait(self, timeout: float) -> None:
        if self._signals.generation != self._baseline:
            # 订阅之后、开始等之前已经被唤醒过：立即返回，不要白等一个长轮询周期。
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout=timeout)


_NOTIFIER: ChangeNotifier | None = None


def get_notifier() -> ChangeNotifier:
    """取当前 notifier（首次调用时构造默认实现，即 `RedisNotifier`）。

    选择逻辑：默认 Redis 实现，因为部署里 Redis 本就与限流/会话缓存共用一个单例，
    多 worker 时它就是唤醒不静默失效的唯一路径。构造不联网（连接由 `redis_client`
    单例惰性提供，订阅/发布时才建），所以单进程、无 Redis 的测试与脚本导入本模块不付
    任何连接代价；真连不上时实例内部降级为进程内唤醒并告警（见模块头），后续
    `get_notifier()` 返回的仍是这同一个已降级的实例——在飞订阅的信号表在它身上，
    换成新 `InMemoryNotifier` 反而会孤儿化它们。
    """
    global _NOTIFIER
    if _NOTIFIER is None:
        _NOTIFIER = RedisNotifier()
    return _NOTIFIER


async def close_notifier() -> None:
    """进程关闭路径用：停掉当前 notifier 的转发任务并清空单例（下次取会重新构造）。"""
    global _NOTIFIER
    notifier, _NOTIFIER = _NOTIFIER, None
    if isinstance(notifier, RedisNotifier):
        await notifier.aclose()


def set_notifier_for_tests(notifier: ChangeNotifier | None) -> None:
    """覆盖/清空 notifier。只给测试用：`Event` 绑定创建它的 loop，用例之间必须换新实例。"""
    global _NOTIFIER
    _NOTIFIER = notifier


__all__ = [
    "ChangeNotifier",
    "ChangeSubscription",
    "InMemoryNotifier",
    "RedisNotifier",
    "close_notifier",
    "get_notifier",
    "set_notifier_for_tests",
    "sync_change_channel",
]
