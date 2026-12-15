"""后台 run 一期切片：状态机、事件日志、detached 执行、续看与审批分段（零基础设施）。

真库路径的唯一索引谓词在 Postgres 上才有完整保证——这里用进程内 sqlite（aiosqlite）把
`chat_run` / `sandbox_lease` / `user` 三张表真建出来跑 CAS 与唯一索引的真实语义
（sqlite 的部分索引与 PG 同形），Redis 用 conftest 的 fakeredis（List 语义一致）。
开关默认关的行为（老路径逐字不变）由既有 chat 测试套件覆盖；本文件把开关打开测新路径，
另有两条直接锁「关时端点 404」。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import chat as chat_api
from app.api import chat_runs as chat_runs_api
from app.config import settings
from app.db.models.chat_run import CHAT_RUN_ACTIVE_STATES, ChatRun
from app.db.models.sandbox import SandboxLease
from app.db.models.user import User
from app.runtime.scopes import (
    cache_scope,
    current_sandbox_scope,
    resolve_audit_identity,
    sandbox_scope,
    tool_audit_scope,
)
from app.schemas.chat import ChatMessage, ChatRequest, ReplayedToolCall
from app.schemas.events import (
    ApprovalRequiredEvent,
    ApprovalToolCall,
    ContentDelta,
    Done,
    StreamError,
)
from app.services import chat_run_service as runs
from app.services.redis_client import get_redis
from app.services.sandbox import lease as lease_repo


# ---------------------------------------------------------------------
# 基础设施：sqlite 三表 + fakeredis 清空 + 开关/数值复位
# ---------------------------------------------------------------------
@pytest.fixture()
async def db_factory(monkeypatch, tmp_path):
    """把 chat_run_service 的会话工厂指到文件 sqlite（user/chat_run/sandbox_lease 三表）。

    用文件库不用内存库：内存库 + 连接池在多会话交错事务下会出现「UPDATE 报影响了行、
    commit 后回读还是旧值」的假象（连接复用与事务边界的组合问题），文件库走真实的
    连接池 + 提交可见性，与真 PG 的会话语义一致。"""
    from sqlalchemy import text

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runs.db")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: User.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: ChatRun.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: SandboxLease.__table__.create(sync_conn))
        # 模型上的 Index 只声明了 postgresql_where，sqlite 会退化成「每用户唯一」的全量索引，
        # 终态行也占名额——按在途状态集重建部分索引，才测得出真库「终态不占名额」的语义。
        await conn.execute(text("DROP INDEX ux_chat_run_one_active_per_user"))
        active_states = ", ".join(f"'{state}'" for state in CHAT_RUN_ACTIVE_STATES)
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX ux_chat_run_one_active_per_user ON chat_run (user_id) "
                f"WHERE state IN ({active_states})"
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(runs, "async_session_maker", factory)
    await get_redis().flushdb()
    yield factory
    # 测试里漏收尾的 segment 任务统一取消，不许拖到下一个用例
    for task in list(runs._segment_tasks.values()):
        task.cancel()
    await asyncio.gather(*list(runs._segment_tasks.values()), return_exceptions=True)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _settings_baseline(monkeypatch):
    """每个用例都从干净开关出发：数值类设置钉回默认，单个用例要改的自己再 monkeypatch。"""
    monkeypatch.setattr(settings, "chat_background_runs_enabled", True)
    monkeypatch.setattr(settings, "chat_background_run_max_seconds", 3600)
    monkeypatch.setattr(settings, "chat_background_run_event_retention_seconds", 86400)
    monkeypatch.setattr(settings, "chat_background_run_max_events", 100_000)
    monkeypatch.setattr(settings, "chat_background_run_max_followers", 3)
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 900)
    monkeypatch.setattr(settings, "usage_monthly_token_budget_per_user", 0)
    yield


async def _seed_user(factory, user_id: uuid.UUID) -> None:
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                email=f"run-{user_id.hex[:8]}@example.com",
                hashed_password="x",
                is_active=True,
                is_superuser=False,
                is_verified=True,
                role="user",
            )
        )
        await session.commit()


def _user(user_id: uuid.UUID):
    return SimpleNamespace(id=user_id, role="user")


def _request(**overrides) -> ChatRequest:
    payload: dict = {
        "messages": [ChatMessage(role="user", content="帮我跑一下测试")],
        "session_id": "sess_run_test",
    }
    payload.update(overrides)
    return ChatRequest(**payload)


def _approval_request(run_id: str | None) -> ChatRequest:
    return ChatRequest(
        messages=[
            ChatMessage(role="user", content="删掉临时文件"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ReplayedToolCall(tool_call_id="c1", tool_name="sandbox_exec", args='{"command": "rm x"}')],
            ),
        ],
        session_id="sess_run_test",
        approvals={"c1": True},
        approval_token="tok",
        run_id=run_id,
    )


def _install_fake_stream(monkeypatch, make_generator):
    """把服务层的 `stream_chat_events` 换成假事件源；返回记录每次调用 kwargs 的列表。"""
    calls: list[dict] = []

    def fake_stream(snapshot, messages, **kwargs):  # noqa: ANN001, ANN202
        calls.append(kwargs)
        return make_generator(kwargs)

    monkeypatch.setattr(runs, "stream_chat_events", fake_stream)
    return calls


async def _wait_segment(run_id: str, timeout: float = 10.0) -> str:
    task = runs.segment_task_for(run_id)
    assert task is not None, "segment 任务应已登记"
    return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


async def _consume_sse_response(response) -> list[dict]:  # noqa: ANN001
    """按既有 inflight 用例的形状把 ASGI 响应跑完，回解析后的帧列表 [{id, data}]。"""
    sent: list[dict] = []

    async def send(message):  # noqa: ANN001
        sent.append(message)

    async def receive():  # noqa: ANN202
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}  # pragma: no cover

    await asyncio.wait_for(
        response({"type": "http", "path": "/api/chat", "headers": []}, receive, send),
        timeout=15,
    )
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    frames: list[dict] = []
    current: dict = {}
    for line in body.decode("utf-8").replace("\r\n", "\n").split("\n"):
        if line == "":
            if current:
                frames.append(current)
                current = {}
        elif line.startswith("id:"):
            current["id"] = line[3:].strip()
        elif line.startswith("data:"):
            current.setdefault("data", []).append(line[5:].lstrip())
    return frames


def _frame_types(frames: list[dict]) -> list[str]:
    return [json.loads(frame["data"][0])["type"] for frame in frames]


# ---------------------------------------------------------------------
# detached 执行：断开后继续、状态机、seq 连续
# ---------------------------------------------------------------------
async def test_detached_segment_continues_after_viewer_disconnects(db_factory, monkeypatch):
    """核心解耦：初始观看者中途摘掉（模拟关页断开），segment 仍跑完且事件全在日志里。

    没有 detached 任务时这里的后半段事件会随连接一起消失——这正是本批要修的语义差。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    gate = asyncio.Event()

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="第一段")
        await gate.wait()
        yield ContentDelta(delta="第二段")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    queue = runs.subscribe_run(row.run_id)
    started = await runs.start_segment(
        row.run_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_request(),
        user_id=user_id,
        from_state="queued",
        segment_no=1,
        initial_seq=0,
        deadline_at=row.deadline_at,
    )
    assert started.state == "running"

    first_seq, first_payload = await asyncio.wait_for(queue.get(), timeout=5)
    assert first_seq == 1 and json.loads(first_payload)["type"] == "content"

    # 观看者在这里「关页断开」：只摘队列，不动任务。
    runs.unsubscribe_run(row.run_id, queue)
    gate.set()

    assert await _wait_segment(row.run_id) == "completed"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "completed"
    assert snapshot.last_seq == 3
    assert snapshot.finished_at is not None

    stored = await runs.read_events_after(row.run_id, 0)
    assert [seq for seq, _ in stored] == [1, 2, 3]
    assert [json.loads(payload)["type"] for _, payload in stored] == ["content", "content", "done"]
    # TTL 已在 append 时顺带设上（活跃期到 deadline+保留期）
    assert 0 < await get_redis().ttl(runs.events_key(row.run_id)) <= 3600 + 86400


async def test_scopes_survive_into_detached_task(db_factory, monkeypatch):
    """ContextVar 在 `create_task` 时复制创建时刻的上下文——但沙箱/审计作用域的注入点在
    `stream_chat_events` 生成器内部而非请求处理器，所以 detached 任务里必须依然齐备。
    假源按真源同样的开法（cache/sandbox/tool_audit 三作用域）钉住这一点。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    seen: list = []

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        with (
            cache_scope(str(user_id)),
            sandbox_scope(user_id, "sess_run_test"),
            tool_audit_scope(user_id, "sess_run_test"),
        ):
            seen.append(resolve_audit_identity())
            seen.append(current_sandbox_scope())
            yield ContentDelta(delta="x")
            yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    await runs.start_segment(
        row.run_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_request(),
        user_id=user_id,
        from_state="queued",
        segment_no=1,
        initial_seq=0,
        deadline_at=row.deadline_at,
    )
    assert await _wait_segment(row.run_id) == "completed"
    assert seen[0] == (user_id, "sess_run_test")
    assert seen[1] is not None and seen[1].user_id == user_id and seen[1].session_id == "sess_run_test"

    # 直接锁 create_task 的复制语义本体：创建时刻有作用域，新任务里读得到
    async def read_scope():  # noqa: ANN202
        return current_sandbox_scope()

    with sandbox_scope(user_id, "sess_copy"):
        copied = await asyncio.create_task(read_scope())
    assert copied is not None and copied.session_id == "sess_copy"


async def test_segment_budget_param_uses_run_remaining_time(db_factory, monkeypatch):
    """设计 §5.2：传进 `stream_chat_events` 的预算是 run 剩余时限，不是模块常量的 600。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield Done()

    calls = _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_request(),
    )
    assert await _wait_segment(created.run_id) == "completed"
    assert calls and 3500 < calls[0]["total_budget_seconds"] <= 3600
    # 二期取消句柄透传：起 segment 时建的 token 必须传进 stream_chat_events（None 会让框架侧取消失效）
    assert calls[0].get("cancellation_token") is not None


async def test_deadline_abort_marks_timeout(db_factory, monkeypatch):
    """executor 的分片检查点到点：取消等待中的下一事件、补超时 error 事件、判 failed/timeout。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def gen() -> AsyncIterator:  # noqa: ANN202
        yield ContentDelta(delta="一半")
        await asyncio.sleep(30)
        yield Done()  # pragma: no cover - deadline 先到

    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    won = await runs._transition(row.run_id, from_state="queued", to_state="running", values={})
    assert won
    result = await asyncio.wait_for(
        runs.execute_segment(
            row.run_id,
            user_id=user_id,
            event_source=gen(),
            deadline_at=runs._now(),
            initial_seq=0,
            check_interval=0.05,
        ),
        timeout=10,
    )
    assert result == "failed"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "failed" and snapshot.error_code == "timeout"
    stored = await runs.read_events_after(row.run_id, 0)
    assert [json.loads(p)["type"] for _, p in stored] == ["content", "error"]


async def test_deadline_aborts_stream_when_events_keep_arriving(db_factory, monkeypatch):
    """事件密集期（相邻事件 < check_interval）也要记得看 deadline：旧实现只在等超时分支查，
    连续输出可以一直越过 deadline 直到 Done 落 completed。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    monkeypatch.setattr(runs, "EVENT_GUARD_CHECK_INTERVAL_SECONDS", 0.05)

    async def gen() -> AsyncIterator:  # noqa: ANN202
        for i in range(300):
            await asyncio.sleep(0.01)  # 10ms < 2s 的 check_interval：走事件分支
            yield ContentDelta(delta=str(i))

    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    assert await runs._transition(row.run_id, from_state="queued", to_state="running", values={})
    result = await asyncio.wait_for(
        runs.execute_segment(
            row.run_id,
            user_id=user_id,
            event_source=gen(),
            deadline_at=runs._now() - runs.timedelta(seconds=1),
            initial_seq=0,
            check_interval=2.0,
        ),
        timeout=5,
    )
    assert result == "failed"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "failed" and snapshot.error_code == "timeout"


async def test_event_store_failure_fails_closed(db_factory, monkeypatch):
    """Redis 写不进事件：整段中止、run 判 failed + `event_store_unavailable`（设计 §6.4）。

    不降级继续生成——降级后跨进程续看全盲，比失败更坏。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    class BrokenRedis:
        async def rpush(self, key, value):  # noqa: ANN001, ANN202
            raise ConnectionError("redis down")

        async def expire(self, key, ttl):  # noqa: ANN001, ANN202
            raise ConnectionError("redis down")

    monkeypatch.setattr(runs, "get_redis", lambda: BrokenRedis())

    async def gen() -> AsyncIterator:  # noqa: ANN202
        yield ContentDelta(delta="x")
        yield Done()

    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    await runs._transition(row.run_id, from_state="queued", to_state="running", values={})
    result = await runs.execute_segment(
        row.run_id,
        user_id=user_id,
        event_source=gen(),
        deadline_at=runs._now(),
        initial_seq=0,
    )
    assert result == "failed"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "failed"
    assert snapshot.error_code == "event_store_unavailable"


async def test_event_volume_cap_fails_run_without_truncating(db_factory, monkeypatch):
    """条数触顶不截断头部（seq=下标+1 截断即整体移位）：日志留满的那几条，run 判失败。"""
    monkeypatch.setattr(settings, "chat_background_run_max_events", 2)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="1")
        yield ContentDelta(delta="2")
        yield ContentDelta(delta="3")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "failed"
    snapshot = await runs.get_owned_run(created.run_id, user_id)
    assert snapshot.error_code == "event_log_full"
    assert await runs.events_length(created.run_id) == 2
    assert snapshot.last_seq == 2


# ---------------------------------------------------------------------
# 每用户一个在途 run（唯一索引）与归属
# ---------------------------------------------------------------------
async def test_second_active_run_rejected_by_unique_index(db_factory):
    """第一个 run 还在途时建第二个：被部分唯一索引顶回来，端点口径是 409 + 在途快照。

    sqlite 共享单连接下并发双写会串行化到同一条连接上测不出「同时」——这里顺序建两行，
    撞的是同一条索引谓词；真库并发由 PG 的索引仲裁保证（见回报的未验证声明）。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    first = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    with pytest.raises(runs.ActiveRunConflictError) as exc_info:
        await runs.create_run_row(
            user_id=user_id, conversation_id="sess_b", model_key="test/model", client_message_id=None
        )
    assert exc_info.value.active is not None
    assert exc_info.value.active.run_id == first.run_id

    # 另一个用户不受影响
    other_id = uuid.uuid4()
    await _seed_user(db_factory, other_id)
    other = await runs.create_run_row(
        user_id=other_id, conversation_id="sess_c", model_key="test/model", client_message_id=None
    )
    assert other.run_id != first.run_id


async def test_stale_waiting_run_reclaimed_on_create(db_factory, monkeypatch):
    """建新 run 前抢回过期审批行：审批回执已过期且一期没有 `paused → running` 续跑路径，
    留在 `waiting_approval` 只会永久挡住该用户，故直接判 failed/approval_expired，新 run 入队。"""
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 60)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    # 回拨到回执窗外（真实路径上 updated_at 记的就是转入 waiting 的时刻）
    async with db_factory() as session:
        from sqlalchemy import update

        await session.execute(
            update(ChatRun)
            .where(ChatRun.id == waiting.run_id)
            .values(updated_at=runs._now() - runs.timedelta(seconds=120))
        )
        await session.commit()

    created = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_new", model_key="test/model", client_message_id=None
    )
    assert created.state == "queued"

    old = await runs.get_owned_run(waiting.run_id, user_id)
    assert old.state == "failed"
    assert old.error_code == "approval_expired"
    assert old.finished_at is not None


async def test_fresh_waiting_run_still_rejects_new_run(db_factory, monkeypatch):
    """回执窗内的 waiting 行仍占在途名额：建新 run 照旧抛冲突，create 路径的清扫不抢跑。"""
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 60)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    with pytest.raises(runs.ActiveRunConflictError) as exc_info:
        await runs.create_run_row(
            user_id=user_id, conversation_id="sess_new", model_key="test/model", client_message_id=None
        )
    assert exc_info.value.active is not None
    assert exc_info.value.active.run_id == waiting.run_id

    kept = await runs.get_owned_run(waiting.run_id, user_id)
    assert kept.state == "waiting_approval"


async def test_stale_paused_run_still_failed_on_create(db_factory, monkeypatch):
    """先前的 paused 行照旧由 `_fail_stale_paused` 清扫：又过一个回执窗后建新 run 成功。"""
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 60)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    paused_id = await _seed_run_row(
        db_factory,
        user_id,
        "paused",
        updated_at=runs._now() - runs.timedelta(seconds=120),
    )

    created = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_new", model_key="test/model", client_message_id=None
    )
    assert created.state == "queued"

    old = await runs.get_owned_run(paused_id, user_id)
    assert old.state == "failed"
    assert old.error_code == "approval_expired"


async def test_owned_run_double_check_uniform_for_other_user(db_factory):
    """不属于与不存在同一口径：服务层都抛 RunNotFoundError，端点层都 404（设计 §9）。"""
    owner_id, stranger_id = uuid.uuid4(), uuid.uuid4()
    await _seed_user(db_factory, owner_id)
    row = await runs.create_run_row(
        user_id=owner_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    with pytest.raises(runs.RunNotFoundError):
        await runs.get_owned_run(row.run_id, stranger_id)
    with pytest.raises(runs.RunNotFoundError):
        await runs.get_owned_run("run_00000000000000000000000000000000", owner_id)

    with pytest.raises(HTTPException) as other_exc:
        await chat_runs_api.get_run(row.run_id, user=_user(stranger_id))
    with pytest.raises(HTTPException) as missing_exc:
        await chat_runs_api.get_run("run_00000000000000000000000000000000", user=_user(owner_id))
    assert other_exc.value.status_code == missing_exc.value.status_code == 404
    assert other_exc.value.detail == missing_exc.value.detail


# ---------------------------------------------------------------------
# 审批分段：等待态、续跑衔接、验签失败回等待、过期转 paused
# ---------------------------------------------------------------------
def _approval_event() -> ApprovalRequiredEvent:
    return ApprovalRequiredEvent(
        tool_calls=[ApprovalToolCall(tool_call_id="c1", tool_name="sandbox_exec", args='{"command": "rm x"}')],
        approval_token="tok",
    )


async def _make_waiting_run(db_factory, monkeypatch, user_id) -> runs.RunSnapshot:  # noqa: ANN001
    """第一段撞到审批：run 落 waiting_approval，事件含 usage-free 的 approval_required。"""

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield _approval_event()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "waiting_approval"
    return await runs.get_owned_run(created.run_id, user_id)


async def test_approval_segment_then_resume_continues_seq(db_factory, monkeypatch):
    """两段式在同一 run 里续跑：seq 跨 segment 连续（不重置）、segment_no +1、终态 completed。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)
    assert waiting.state == "waiting_approval"
    assert waiting.segment_no == 1
    assert waiting.last_seq == 1

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        assert kwargs["approvals"] == {"c1": True}
        yield ContentDelta(delta="已执行")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    resumed = await runs.resume_approval_segment(
        run_id=waiting.run_id,
        user_id=user_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_approval_request(waiting.run_id),
    )
    assert resumed.state == "running" and resumed.segment_no == 2
    assert await _wait_segment(waiting.run_id) == "completed"

    final = await runs.get_owned_run(waiting.run_id, user_id)
    assert final.state == "completed" and final.segment_no == 2 and final.last_seq == 3
    stored = await runs.read_events_after(waiting.run_id, 0)
    assert [json.loads(p)["type"] for _, p in stored] == ["approval_required", "content", "done"]
    tail = await runs.read_events_after(waiting.run_id, 1)
    assert [seq for seq, _ in tail] == [2, 3]


async def test_approval_verify_failure_returns_run_to_waiting(db_factory, monkeypatch):
    """回执失效：段内验签失败的 error 事件不判终态，run 回 `waiting_approval` 带 approval_expired。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield StreamError(
            message="审批信息已失效或已被使用，请重新发起这一轮对话并重新审批",
            retryable=True,
        )

    _install_fake_stream(monkeypatch, make_gen)
    await runs.resume_approval_segment(
        run_id=waiting.run_id,
        user_id=user_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_approval_request(waiting.run_id),
    )
    assert await _wait_segment(waiting.run_id) == "waiting_approval"
    snapshot = await runs.get_owned_run(waiting.run_id, user_id)
    assert snapshot.state == "waiting_approval"
    assert snapshot.error_code == "approval_expired"


async def test_resume_conflict_when_other_device_already_resumed(db_factory, monkeypatch):
    """CAS 抢一把：第一个续跑已把 run 从 waiting 变成 running 后，第二个续跑得到 409 口径的冲突。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        await asyncio.sleep(30)
        yield Done()  # pragma: no cover

    _install_fake_stream(monkeypatch, make_gen)
    await runs.resume_approval_segment(
        run_id=waiting.run_id,
        user_id=user_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_approval_request(waiting.run_id),
    )
    with pytest.raises(runs.RunStateConflictError) as exc_info:
        await runs.resume_approval_segment(
            run_id=waiting.run_id,
            user_id=user_id,
            snapshot=SimpleNamespace(key="test/model"),
            request=_approval_request(waiting.run_id),
        )
    assert exc_info.value.current.state == "running"


async def test_waiting_run_expires_to_paused_on_read(db_factory, monkeypatch):
    """机会式过期（无常驻清扫）：超过回执窗的 waiting 行在快照读时转 paused。"""
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 60)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    # 把 updated_at 回拨到过期窗外（真实路径上它记的就是转入 waiting 的时刻）
    async with db_factory() as session:
        from sqlalchemy import update

        await session.execute(
            update(ChatRun)
            .where(ChatRun.id == waiting.run_id)
            .values(updated_at=runs._now() - runs.timedelta(seconds=120))
        )
        await session.commit()

    snapshot = await runs.get_owned_run(waiting.run_id, user_id)
    assert snapshot.state == "paused"
    assert snapshot.error_code == "approval_expired"


async def test_find_resume_target_fallback_to_sole_waiting_run(db_factory, monkeypatch):
    """续跑不带 run_id（老客户端）：唯一在途且 waiting 的行就是绑定目标；带错 id 则不降级。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    found = await runs.find_resume_target(user_id, None)
    assert found is not None and found.run_id == waiting.run_id

    with pytest.raises(runs.RunNotFoundError):
        await runs.find_resume_target(user_id, "run_11111111111111111111111111111111")


# ---------------------------------------------------------------------
# 续看端点：回放 + 跟随 + 终态结束、410、连接数上限
# ---------------------------------------------------------------------
async def test_follow_replays_then_ends_at_terminal(db_factory, monkeypatch):
    """终态 run 的续看：after_seq=0 全量回放到 done 就结束；after_seq 居中只回后半段。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="a")
        yield ContentDelta(delta="b")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "completed"

    response = await chat_runs_api.follow_run_events(created.run_id, after_seq=0, user=_user(user_id))
    frames = await _consume_sse_response(response)
    assert _frame_types(frames) == ["content", "content", "done"]
    assert [frame["id"] for frame in frames] == ["1", "2", "3"]

    response2 = await chat_runs_api.follow_run_events(created.run_id, after_seq=2, user=_user(user_id))
    frames2 = await _consume_sse_response(response2)
    assert _frame_types(frames2) == ["done"]
    assert frames2[0]["id"] == "3"


async def test_follow_drains_events_written_after_the_terminal_probe(db_factory, monkeypatch):
    """终态探测之后才落进 List 的事件也要发出去。

    跟随循环先 `read_events_after` 得空批，再读快照；executor 恰在这两次 await 之间 append
    终态事件并迁移时，旧实现看到终态直接 return，客户端拿到没有 done 的流（或看不到审批卡），
    且不触发 410。这里把「读状态时补写一条事件」塞进那个窗口，断言它仍被下发。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="a")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "completed"
    last_seq = (await runs.get_owned_run(created.run_id, user_id)).last_seq
    assert last_seq == 2

    real_get = runs.get_owned_run
    calls = 0

    async def get_owned_then_append(run_id: str, owner_id: uuid.UUID):  # noqa: ANN202
        nonlocal calls
        snapshot = await real_get(run_id, owner_id)
        calls += 1
        # 第 1 次调用来自端点入口的归属校验；第 2 次才是跟随循环里那次「读到空批之后」的探测，
        # 事件必须恰好在这两次 await 之间落下才复刻出丢事件的交错。
        if calls == 2:
            event = StreamError(message="收尾补写", retryable=False)
            await get_redis().rpush(runs.events_key(run_id), event.model_dump_json())
        return snapshot

    monkeypatch.setattr(runs, "get_owned_run", get_owned_then_append)
    response = await chat_runs_api.follow_run_events(created.run_id, after_seq=last_seq, user=_user(user_id))
    frames = await _consume_sse_response(response)
    assert _frame_types(frames) == ["error"]
    assert frames[0]["id"] == str(last_seq + 1)


async def test_cancel_landing_between_approval_event_and_parking_ends_cancelled(db_factory, monkeypatch):
    """取消落在「审批事件已写、run 还没停到 waiting_approval」之间：必须落 cancelled。

    用户正是在审批卡刚出现时最容易点取消。`request_cancel` 对 running 行只写意图（活任务还在），
    若停车 CAS 不检查 `cancel_requested_at`，意图就再没人消费，run 停在等待态直到机会式过期。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="先")
        yield _approval_event()

    _install_fake_stream(monkeypatch, make_gen)

    real_park = runs._park_waiting_approval
    fired = False

    async def park_with_cancel(run_id: str, *, values):  # noqa: ANN001, ANN202
        nonlocal fired
        if not fired:
            fired = True
            # 复刻「审批事件已落日志、停车尚未发生」的窗口里用户点取消
            await runs.request_cancel(run_id, user_id)
        return await real_park(run_id, values=values)

    monkeypatch.setattr(runs, "_park_waiting_approval", park_with_cancel)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "cancelled"

    row = await runs.get_owned_run(created.run_id, user_id)
    assert row.state == "cancelled"
    assert row.error_code == "cancelled_by_user"
    assert row.cancel_requested is True
    assert row.finished_at is not None
    types = [json.loads(payload)["type"] for _, payload in await runs.read_events_after(created.run_id, 0)]
    assert types[-1] == "error"
    last = json.loads((await runs.read_events_after(created.run_id, len(types) - 1))[0][1])
    assert last["message"] == "生成已取消"


async def test_follow_live_then_resume_segment_appends(db_factory, monkeypatch):
    """活着的 run 上开续看：先回放已发生的、再等新事件；段停在审批时连接结束，
    续跑后的事件续写同一序列，再开一条续看能从游标处接着看。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    gate = asyncio.Event()

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        if kwargs.get("approvals"):
            yield ContentDelta(delta="后续")
            yield Done()
            return
        yield ContentDelta(delta="先行")
        await gate.wait()
        yield _approval_event()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    # 等第一条事件进日志，再开续看
    for _ in range(100):
        if await runs.events_length(created.run_id) >= 1:
            break
        await asyncio.sleep(0.02)

    response = await chat_runs_api.follow_run_events(created.run_id, after_seq=0, user=_user(user_id))
    consume_task = asyncio.create_task(_consume_sse_response(response))
    await asyncio.sleep(0.3)  # 给回放发生的时间：此时只能看到第一条
    gate.set()
    frames = await asyncio.wait_for(consume_task, timeout=10)
    assert _frame_types(frames) == ["content", "approval_required"]
    assert (await runs.get_owned_run(created.run_id, user_id)).state == "waiting_approval"

    # 续跑第二段后，用旧游标重连续看：只应看到新段的事件
    await runs.resume_approval_segment(
        run_id=created.run_id,
        user_id=user_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_approval_request(created.run_id),
    )
    assert await _wait_segment(created.run_id) == "completed"
    response2 = await chat_runs_api.follow_run_events(created.run_id, after_seq=2, user=_user(user_id))
    frames2 = await _consume_sse_response(response2)
    assert _frame_types(frames2) == ["content", "done"]
    assert [f["id"] for f in frames2] == ["3", "4"]


async def test_follow_after_seq_beyond_log_returns_410(db_factory, monkeypatch):
    """游标大于日志长度（保留期已过/被淘汰）回 410 + code，不静默当空流（设计 §4.2）。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "completed"

    response = await chat_runs_api.follow_run_events(created.run_id, after_seq=99, user=_user(user_id))
    assert response.status_code == 410
    assert json.loads(response.body)["code"] == "run_events_expired"

    # 日志被整个淘汰（键消失）但行上 last_seq=1：终态 + 空日志同样 410
    await get_redis().delete(runs.events_key(created.run_id))
    response2 = await chat_runs_api.follow_run_events(created.run_id, after_seq=0, user=_user(user_id))
    assert response2.status_code == 410


async def test_follow_paused_run_with_empty_event_log_returns_410(db_factory):
    """非终态（paused）run 的 List 已空但 last_seq > 0：同样 410，不能回空流 200。

    旧谓词只在终态才把「空日志 + last_seq>0」判过期；暂停/等待审批的行会被当成「还没
    有事件」返回一条空 200 流，客户端永远等不到回放。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "paused")
    async with db_factory() as session:
        from sqlalchemy import update

        await session.execute(update(ChatRun).where(ChatRun.id == run_id).values(last_seq=3))
        await session.commit()
    assert await runs.events_length(run_id) == 0

    response = await chat_runs_api.follow_run_events(run_id, after_seq=0, user=_user(user_id))
    assert response.status_code == 410
    assert json.loads(response.body)["code"] == "run_events_expired"


async def test_follow_connection_cap(db_factory, monkeypatch):
    """单 run 续看连接数上限：占满后再开一条回 429（设计 §5.1，先此口径）。"""
    monkeypatch.setattr(settings, "chat_background_run_max_followers", 2)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    assert await runs.acquire_follower(row.run_id)
    assert await runs.acquire_follower(row.run_id)
    assert not await runs.acquire_follower(row.run_id)

    with pytest.raises(HTTPException) as exc_info:
        await chat_runs_api.follow_run_events(row.run_id, after_seq=0, user=_user(user_id))
    assert exc_info.value.status_code == 429

    await runs.release_follower(row.run_id)
    assert await runs.acquire_follower(row.run_id)


def _followers_ttl_window() -> int:
    """续看计数键的总窗：与 `acquire_follower` 的实现同式（时限+保留期+余量）。"""
    return (
        int(settings.chat_background_run_max_seconds)
        + int(settings.chat_background_run_event_retention_seconds)
        + 3600
    )


async def test_follow_connection_cap_sets_total_window_ttl(db_factory):
    """首次占位就给计数键设总窗 TTL：进程中途被杀时靠它回收名额（设计 §5.1）。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    assert await runs.acquire_follower(row.run_id)
    ttl = int(await get_redis().ttl(runs._followers_key(row.run_id)))
    assert 0 < ttl <= _followers_ttl_window()


async def test_follow_connection_rejected_acquire_does_not_leak_slot(db_factory, monkeypatch):
    """超限被拒的那次必须 DECR 回原值：否则计数只增不减，release 永远还不清。"""
    monkeypatch.setattr(settings, "chat_background_run_max_followers", 2)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    key = runs._followers_key(row.run_id)
    assert await runs.acquire_follower(row.run_id)
    assert await runs.acquire_follower(row.run_id)
    assert not await runs.acquire_follower(row.run_id)
    assert int(await get_redis().get(key)) == 2


async def test_follow_connection_acquire_repairs_legacy_key_without_ttl(db_factory, monkeypatch):
    """历史泄漏的无 TTL 键（INCR 后、EXPIRE 前进程被杀）在下次占位时补总窗，即使这次被拒。"""
    monkeypatch.setattr(settings, "chat_background_run_max_followers", 2)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_a", model_key="test/model", client_message_id=None
    )
    key = runs._followers_key(row.run_id)
    # 模拟旧实现留下的键：值已到上限、没有任何 TTL
    await get_redis().set(key, "2")
    assert int(await get_redis().ttl(key)) == -1

    assert not await runs.acquire_follower(row.run_id)
    ttl = int(await get_redis().ttl(key))
    assert 0 < ttl <= _followers_ttl_window()
    assert int(await get_redis().get(key)) == 2


# ---------------------------------------------------------------------
# 响应生命周期：body iterator 一次都没启动就断开，返回前占下的资源也要归还
# ---------------------------------------------------------------------
async def _never_sleep() -> dict[str, str]:
    """让响应内部的断开监听任务一直挂着：这些用例只关心资源的归还。"""
    await asyncio.sleep(3600)
    return {"type": "http.disconnect"}  # pragma: no cover - 睡不到这里


class _ClientGone(Exception):
    """模拟客户端在响应头之前断开（uvicorn 抛 ClientDisconnect / OSError）。"""


async def _die_on_response_start(message):  # noqa: ANN001, ANN202
    if message["type"] == "http.response.start":
        raise _ClientGone


async def test_background_run_response_unsubscribes_when_body_never_starts(db_factory):
    """客户端在首个事件之前断开：观看队列也必须摘掉。

    队列在返回响应之前就订阅了；只靠 `viewer_generator` 的 finally 时它一次都不会启动，
    `_fanout` 会给这条已死连接一直填队列，直到整个 run 结束。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running")

    response, queue = chat_api._background_run_response(run_id)
    assert runs._subscribers[run_id] == {queue}

    with pytest.raises(_ClientGone):
        await response({"type": "http", "path": "/api/chat", "headers": []}, _never_sleep, _die_on_response_start)

    assert run_id not in runs._subscribers, "队列必须摘掉，而且这是该 run 唯一一条订阅"


async def test_follow_run_events_releases_follower_when_body_never_starts(db_factory, monkeypatch):
    """没有开始迭代就断开：follower 计数也要立刻还回去，不能等计数键 TTL。

    名额在返回响应之前占下（`acquire_follower`），只靠 `follow_generator` 的 finally 时
    一次都不会跑，占满上限后同一 run 的续看会一直 429。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running")
    key = runs._followers_key(run_id)

    released: list[str] = []
    real_release = runs.release_follower

    async def counting_release(rid):  # noqa: ANN001, ANN202
        released.append(rid)
        await real_release(rid)

    monkeypatch.setattr(runs, "release_follower", counting_release)

    response = await chat_runs_api.follow_run_events(run_id, after_seq=0, user=_user(user_id))
    assert int(await get_redis().get(key)) == 1

    with pytest.raises(_ClientGone):
        await response({"type": "http", "path": "/api/chat", "headers": []}, _never_sleep, _die_on_response_start)

    assert released == [run_id], "名额必须归还，而且只归还一次"
    assert await get_redis().get(key) is None


# ---------------------------------------------------------------------
# API 层：开关开时 /api/chat 走后台路径、开关关时端点 404
# ---------------------------------------------------------------------
def _install_fake_resolve(monkeypatch):
    async def fake_resolve(model, *, role="user"):  # noqa: ANN001, ANN202
        return SimpleNamespace(key="test/model", reasoning_levels=frozenset())

    # api/chat 与 api/chat_runs 各持有自己 import 的名字，两处都要换
    monkeypatch.setattr(chat_api, "resolve_request_model", fake_resolve)
    monkeypatch.setattr(chat_runs_api, "resolve_request_model", fake_resolve)


async def test_chat_stream_enabled_streams_and_marks_run(db_factory, monkeypatch):
    """开关开：`POST /api/chat` 建 run 并流式观看，响应头带 run_id，结束后行终态 completed。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    _install_fake_resolve(monkeypatch)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="你好")
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    response = await chat_api.chat_stream(_request(), user=_user(user_id))
    run_id = response.headers.get(chat_api.CHAT_RUN_ID_HEADER)
    assert run_id and run_id.startswith("run_")
    frames = await _consume_sse_response(response)
    assert _frame_types(frames) == ["content", "done"]

    snapshot = await runs.get_owned_run(run_id, user_id)
    assert snapshot.state == "completed" and snapshot.last_seq == 2


async def test_chat_stream_enabled_second_run_conflicts_while_first_active(db_factory, monkeypatch):
    """同一用户已有在途 run 时再发一轮：409（不是又开一个并发流）；
    第一段在审批处停下后，带 run_id 的续跑请求绑回同一行并跑完第二段。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    _install_fake_resolve(monkeypatch)
    gate = asyncio.Event()

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        if kwargs.get("approvals"):
            yield ContentDelta(delta="完成")
            yield Done()
            return
        await gate.wait()
        yield _approval_event()

    _install_fake_stream(monkeypatch, make_gen)
    first_response = await chat_api.chat_stream(_request(), user=_user(user_id))
    run_id = first_response.headers.get(chat_api.CHAT_RUN_ID_HEADER)
    assert run_id

    with pytest.raises(HTTPException) as exc_info:
        await chat_api.chat_stream(_request(), user=_user(user_id))
    assert exc_info.value.status_code == 409

    gate.set()
    frames = await _consume_sse_response(first_response)
    assert _frame_types(frames) == ["approval_required"]
    waiting = await runs.get_owned_run(run_id, user_id)
    assert waiting.state == "waiting_approval"

    resume_response = await chat_api.chat_stream(_approval_request(run_id), user=_user(user_id))
    assert resume_response.headers.get(chat_api.CHAT_RUN_ID_HEADER) == run_id
    frames2 = await _consume_sse_response(resume_response)
    assert _frame_types(frames2) == ["content", "done"]

    final = await runs.get_owned_run(run_id, user_id)
    assert final.state == "completed" and final.segment_no == 2 and final.last_seq == 3


async def test_chat_stream_resume_without_run_id_binds_sole_waiting(db_factory, monkeypatch):
    """老客户端不带 run_id 的审批续跑：回退绑该用户唯一的 waiting 行，行为与现行两段式同形。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    _install_fake_resolve(monkeypatch)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        if kwargs.get("approvals"):
            yield Done()
            return
        yield _approval_event()

    _install_fake_stream(monkeypatch, make_gen)
    first = await chat_api.chat_stream(_request(), user=_user(user_id))
    run_id = first.headers.get(chat_api.CHAT_RUN_ID_HEADER)
    assert await _consume_sse_response(first) is not None
    assert (await runs.get_owned_run(run_id, user_id)).state == "waiting_approval"

    resumed = await chat_api.chat_stream(_approval_request(None), user=_user(user_id))
    assert resumed.headers.get(chat_api.CHAT_RUN_ID_HEADER) == run_id
    assert _frame_types(await _consume_sse_response(resumed)) == ["done"]
    assert (await runs.get_owned_run(run_id, user_id)).state == "completed"


async def test_cancelled_start_segment_unsubscribes_viewer_queue(db_factory, monkeypatch):
    """起 segment 被取消/失败发生在响应交给 ASGI 之前：队列不能留在 `_subscribers` 里。

    此时响应对象的 `__call__` 还没被调用，响应级 releaser 兜不到；漏一次，`_fanout` 就会
    给这条没人看的队列填满整个 run 的事件。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    _install_fake_resolve(monkeypatch)

    async def cancelled_start(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise asyncio.CancelledError

    monkeypatch.setattr(runs, "start_segment", cancelled_start)

    with pytest.raises(asyncio.CancelledError):
        await chat_api._try_background_chat(_request(), user=_user(user_id))

    from sqlalchemy import select

    async with db_factory() as session:
        row = (await session.execute(select(ChatRun).where(ChatRun.user_id == user_id))).scalar_one()
    assert row.id not in runs._subscribers


async def test_cancelled_resume_segment_unsubscribes_viewer_queue(db_factory, monkeypatch):
    """同上的续跑分支：`resume_approval_segment` 抛非冲突异常时同样要先摘队列。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)
    _install_fake_resolve(monkeypatch)

    async def cancelled_resume(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise asyncio.CancelledError

    monkeypatch.setattr(runs, "resume_approval_segment", cancelled_resume)

    with pytest.raises(asyncio.CancelledError):
        await chat_api._try_background_chat(_approval_request(waiting.run_id), user=_user(user_id))

    assert waiting.run_id not in runs._subscribers


async def test_runs_endpoints_404_when_switch_off(monkeypatch):
    """开关关（默认）：runs 端点整体不存在——灰度关闭不该留半套口子。"""
    monkeypatch.setattr(settings, "chat_background_runs_enabled", False)
    user = _user(uuid.uuid4())
    with pytest.raises(HTTPException) as exc_info:
        await chat_runs_api.get_run("run_00000000000000000000000000000000", user=user)
    assert exc_info.value.status_code == 404
    with pytest.raises(HTTPException) as exc_info2:
        await chat_runs_api.create_run(_request(), user=user)
    assert exc_info2.value.status_code == 404


async def test_create_endpoint_returns_202_snapshot(db_factory, monkeypatch):
    """POST /api/chat/runs：202 + 快照（run 已 running、last_seq=0），审批形状的 body 在这里 422。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    _install_fake_resolve(monkeypatch)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await chat_runs_api.create_run(_request(), user=_user(user_id))
    assert created.state == "running"
    assert created.last_seq == 0
    assert await _wait_segment(created.run_id) == "completed"

    with pytest.raises(HTTPException) as exc_info:
        await chat_runs_api.create_run(_approval_request(created.run_id), user=_user(user_id))
    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------
# 形状：状态集、索引谓词、迁移文件（与 init.sql 的目标形状对齐）
# ---------------------------------------------------------------------
def test_chat_run_states_match_design_and_index_predicate():
    """状态集与设计 §3.2 逐字一致，部分唯一索引谓词含全部在途态——少一个都会静默放行并发。"""
    assert CHAT_RUN_ACTIVE_STATES == ("queued", "running", "waiting_approval", "paused")
    indexes = {index.name: index for index in ChatRun.__table__.indexes}
    unique_index = indexes["ux_chat_run_one_active_per_user"]
    assert unique_index.unique
    predicate = str(unique_index.dialect_options["postgresql"]["where"])
    for state in CHAT_RUN_ACTIVE_STATES:
        assert f"'{state}'" in predicate
    assert "ix_chat_run_user_created" in indexes


def test_init_sql_and_migration_define_same_chat_run_shape():
    """init.sql 目标形状与 002 迁移同形（守卫的离线替身）：表名、CHECK 与版本基线都在。"""
    from pathlib import Path

    init_sql = Path("sql/init.sql").read_text(encoding="utf-8")
    migration = Path("sql/migrations/002_chat_run.sql").read_text(encoding="utf-8")
    for text in (init_sql, migration):
        assert "CREATE TABLE IF NOT EXISTS chat_run" in text
        assert "ck_chat_run_state" in text
        assert "ux_chat_run_one_active_per_user" in text
        for state in CHAT_RUN_ACTIVE_STATES + ("completed", "failed", "cancelled"):
            assert f"'{state}'" in text
    assert "'schema_version', '4'" in init_sql


# ---------------------------------------------------------------------
# 二期：取消全链路（DB 意图 + 分片检查点生效）、CAS 定序、启动清扫、回收排除
# ---------------------------------------------------------------------
async def _seed_run_row(  # noqa: ANN001
    factory,
    user_id,
    state,
    *,
    deadline_at=None,
    updated_at=None,
    worker_id="deadhost:4242",
):
    """直接插一行指定状态的 run（绕过建行+起任务），供清扫/排除用例摆残留行。"""
    now = runs._now()
    row = ChatRun(
        id=runs.new_run_id(),
        user_id=user_id,
        conversation_id="sess_run_test",
        state=state,
        segment_no=1,
        last_seq=0,
        model="test/model",
        client_message_id=None,
        deadline_at=deadline_at or (now + runs.timedelta(hours=1)),
        worker_id=worker_id,
        created_at=now,
        updated_at=updated_at or now,
    )
    async with factory() as session:
        session.add(row)
        await session.commit()
    return row.id


async def _wait_for_events(run_id: str, count: int) -> None:
    for _ in range(250):
        if await runs.events_length(run_id) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"事件未在期限内落到 {count} 条")


# ---------------------------------------------------------------------
# 收尾迁移重试：DB 抖动不再把行永久留在 running
# ---------------------------------------------------------------------
async def _start_running_row(db_factory, user_id):  # noqa: ANN001, ANN202
    """建一行并 CAS 到 running（绕过 executor），供终态迁移失败注入用例使用。"""
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    assert await runs._transition(row.run_id, from_state="queued", to_state="running", values={})
    return row


async def _completed_source() -> AsyncIterator:  # noqa: ANN202
    yield ContentDelta(delta="x")
    yield Done()


async def test_final_transition_retries_connection_error_then_completes(db_factory, monkeypatch):
    """收尾第一次迁移抛连接错误、第二次成功：run 落 completed，尝试次数不超过常量。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await _start_running_row(db_factory, user_id)
    real_transition = runs._transition
    calls: list[tuple[str, str]] = []

    async def flaky_transition(run_id, *, from_state, to_state, values=None):  # noqa: ANN001, ANN202
        calls.append((from_state, to_state))
        if len(calls) == 1:
            raise ConnectionError("db connection lost")
        return await real_transition(run_id, from_state=from_state, to_state=to_state, values=values)

    monkeypatch.setattr(runs, "_transition", flaky_transition)

    result = await runs.execute_segment(
        row.run_id,
        user_id=user_id,
        event_source=_completed_source(),
        deadline_at=runs._now() + runs.timedelta(hours=1),
    )
    assert result == "completed"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "completed" and snapshot.error_code is None
    assert calls == [("running", "completed"), ("running", "completed")]
    assert len(calls) <= runs.FINAL_TRANSITION_MAX_ATTEMPTS


async def test_final_transition_exhausts_retries_logs_and_keeps_running(db_factory, monkeypatch, caplog):
    """收尾迁移持续抛错：按常量次数重试后放弃，记含 run_id 与目标状态的 error，行仍 running。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await _start_running_row(db_factory, user_id)
    calls: list[str] = []

    async def always_failing_transition(run_id, *, from_state, to_state, values=None):  # noqa: ANN001, ANN202
        calls.append(to_state)
        raise ConnectionError("db connection lost")

    monkeypatch.setattr(runs, "_transition", always_failing_transition)

    with caplog.at_level(logging.WARNING, logger="app.services.chat_run_service"):
        result = await runs.execute_segment(
            row.run_id,
            user_id=user_id,
            event_source=_completed_source(),
            deadline_at=runs._now() + runs.timedelta(hours=1),
        )
    # executor 仍按本段结局返回；行因迁移失败保持 running，等取消自救/启动清扫。
    assert result == "completed"
    assert len(calls) == runs.FINAL_TRANSITION_MAX_ATTEMPTS
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "running"
    retry_warnings = [
        record for record in caplog.records if record.levelno == logging.WARNING and "终态迁移" in record.getMessage()
    ]
    assert len(retry_warnings) == runs.FINAL_TRANSITION_MAX_ATTEMPTS - 1
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert any(row.run_id in message and "completed" in message and "重试耗尽" in message for message in errors)


async def test_final_transition_cas_loser_is_not_retried(db_factory, monkeypatch):
    """CAS 输给别的迁移（返回 False）：不重试，赢家落下的终态原样保留。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    row = await _start_running_row(db_factory, user_id)
    real_transition = runs._transition
    calls: list[str] = []

    async def losing_transition(run_id, *, from_state, to_state, values=None):  # noqa: ANN001, ANN202
        calls.append(to_state)
        # 模拟另一个写者先赢：行已被推到 cancelled，本 executor 的 completed CAS 自然输。
        assert await real_transition(
            run_id,
            from_state="running",
            to_state="cancelled",
            values={"error_code": "cancelled_by_user", "finished_at": runs._now()},
        )
        return False

    monkeypatch.setattr(runs, "_transition", losing_transition)

    result = await runs.execute_segment(
        row.run_id,
        user_id=user_id,
        event_source=_completed_source(),
        deadline_at=runs._now() + runs.timedelta(hours=1),
    )
    assert result == "completed"
    assert calls == ["completed"]
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "cancelled"
    assert snapshot.error_code == "cancelled_by_user"


async def test_cancel_running_without_live_task_after_grace_lands_cancelled(db_factory):
    """无活任务且超过取消宽限：request_cancel 直接 CAS 到 cancelled 并补取消终态事件。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(
        db_factory,
        user_id,
        "running",
        updated_at=runs._now() - runs.timedelta(seconds=runs.UNOWNED_RUN_CANCEL_GRACE_SECONDS + 5),
    )

    cancelled = await runs.request_cancel(run_id, user_id)
    assert cancelled.state == "cancelled"
    assert cancelled.error_code == "cancelled_by_user"
    assert cancelled.cancel_requested is True
    assert cancelled.finished_at is not None
    stored = await runs.read_events_after(run_id, 0)
    assert len(stored) == 1
    payload = json.loads(stored[0][1])
    assert payload["type"] == "error"
    assert payload["message"] == "生成已取消"
    assert payload["retryable"] is False


async def test_cancel_running_without_live_task_live_worker_only_records_intent(db_factory):
    """无本地活任务但 worker 存活键还在（别的实例仍在跑）：只写取消意图，不替它落终态。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    live_worker = "livehost:3333"
    await get_redis().set(runs.worker_key(live_worker), "1", ex=runs.WORKER_KEY_TTL_SECONDS)
    run_id = await _seed_run_row(
        db_factory,
        user_id,
        "running",
        worker_id=live_worker,
        updated_at=runs._now() - runs.timedelta(seconds=runs.UNOWNED_RUN_CANCEL_GRACE_SECONDS - 5),
    )

    accepted = await runs.request_cancel(run_id, user_id)
    assert accepted.state == "running"
    assert accepted.cancel_requested is True
    assert accepted.error_code is None
    assert await runs.events_length(run_id) == 0


async def test_cancel_running_without_live_task_dead_worker_finalizes_within_grace(db_factory):
    """同 host 重启后的第一次取消：行刚更新还在宽限内，但 worker 存活键已不在 → 当场 cancelled。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running", worker_id="deadhost:4242")
    assert await get_redis().exists(runs.worker_key("deadhost:4242")) == 0

    cancelled = await runs.request_cancel(run_id, user_id)
    assert cancelled.state == "cancelled"
    assert cancelled.error_code == "cancelled_by_user"
    assert cancelled.cancel_requested is True
    assert cancelled.finished_at is not None
    assert await runs.events_length(run_id) == 1


async def test_cancel_running_with_live_task_keeps_intent_even_when_stale(db_factory, monkeypatch):
    """有活任务时行为不变：即使 updated_at 已过宽限，也只能记意图，等 executor 自己收尾。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    gate = asyncio.Event()

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="跑到一半")
        await gate.wait()  # 模拟分片之间没有事件的长工具执行
        yield Done()  # pragma: no cover - 取消先到

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    await _wait_for_events(created.run_id, 1)

    from sqlalchemy import update

    async with db_factory() as session:
        await session.execute(
            update(ChatRun)
            .where(ChatRun.id == created.run_id)
            .values(updated_at=runs._now() - runs.timedelta(seconds=runs.UNOWNED_RUN_CANCEL_GRACE_SECONDS + 5))
        )
        await session.commit()

    accepted = await runs.request_cancel(created.run_id, user_id)
    assert accepted.state == "running" and accepted.cancel_requested is True

    gate.set()
    assert await _wait_segment(created.run_id) == "cancelled"


async def test_cancel_running_accepted_then_executor_lands_cancelled(db_factory, monkeypatch):
    """running 时取消：端点先回「已受理」（running + cancel_requested），executor 在分片检查点
    中止当前 segment（不靠新轮询循环）、落 cancelled 终态并补取消终态事件；事件日志不删。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    gate = asyncio.Event()

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield ContentDelta(delta="跑到一半")
        await gate.wait()  # 模拟最长 300s 那类工具执行：分片之间没有事件
        yield Done()  # pragma: no cover - 取消先到

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    await _wait_for_events(created.run_id, 1)

    accepted = await chat_runs_api.cancel_run(created.run_id, user=_user(user_id))
    assert accepted.state == "running" and accepted.cancel_requested is True

    assert await _wait_segment(created.run_id) == "cancelled"
    final = await runs.get_owned_run(created.run_id, user_id)
    assert final.state == "cancelled"
    assert final.error_code == "cancelled_by_user"
    assert final.cancel_requested_at is not None and final.finished_at is not None

    stored = await runs.read_events_after(created.run_id, 0)
    assert [json.loads(p)["type"] for _, p in stored] == ["content", "error"]
    assert json.loads(stored[-1][1])["message"] == "生成已取消"


async def test_cancel_in_db_aborts_stream_while_events_keep_arriving(db_factory, monkeypatch):
    """事件密集期也要按节流查 DB 的 cancel_requested_at 权威列。

    `_write_cancel_hint` 失败（提示键不存在）时，旧实现只在 `asyncio.wait` 超时分支查 DB；
    事件每 10ms 来一条、永远走事件分支，已受理的取消最后被 Done 覆盖成 completed。现在事件
    路径节流查 DB，须落 cancelled 并补取消终态事件。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    monkeypatch.setattr(runs, "EVENT_GUARD_CHECK_INTERVAL_SECONDS", 0.05)

    async def gen() -> AsyncIterator:  # noqa: ANN202
        for i in range(300):
            await asyncio.sleep(0.01)  # 10ms < 2s 的 check_interval：走事件分支
            yield ContentDelta(delta=str(i))
        yield Done()  # pragma: no cover - 取消先到

    async def lost_cancel_hint(run_id, deadline_at, *, now):  # noqa: ANN001, ANN202
        return None

    monkeypatch.setattr(runs, "_write_cancel_hint", lost_cancel_hint)
    row = await runs.create_run_row(
        user_id=user_id, conversation_id="sess_run_test", model_key="test/model", client_message_id=None
    )
    assert await runs._transition(row.run_id, from_state="queued", to_state="running", values={})
    task = asyncio.create_task(
        runs.execute_segment(
            row.run_id,
            user_id=user_id,
            event_source=gen(),
            deadline_at=runs._now() + runs.timedelta(hours=1),
            initial_seq=0,
            check_interval=2.0,
        )
    )
    await _wait_for_events(row.run_id, 1)
    accepted = await runs.request_cancel(row.run_id, user_id)
    assert accepted.state == "running" and accepted.cancel_requested is True
    assert await get_redis().exists(runs.cancel_key(row.run_id)) == 0  # 提示键写失败

    assert await asyncio.wait_for(task, timeout=5) == "cancelled"
    snapshot = await runs.get_owned_run(row.run_id, user_id)
    assert snapshot.state == "cancelled"
    assert snapshot.error_code == "cancelled_by_user"
    stored = await runs.read_events_after(row.run_id, 0)
    assert json.loads(stored[-1][1])["message"] == "生成已取消"


async def test_cancel_waiting_approval_direct_terminal_and_idempotent(db_factory, monkeypatch):
    """waiting 时取消：无 segment 在跑，直接落 cancelled 终态；连点两次 + 服务层再调都幂等回快照。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)

    cancelled = await chat_runs_api.cancel_run(waiting.run_id, user=_user(user_id))
    assert cancelled.state == "cancelled"
    assert cancelled.error_code == "cancelled_by_user"
    assert cancelled.finished_at is not None

    again = await chat_runs_api.cancel_run(waiting.run_id, user=_user(user_id))
    assert again.state == "cancelled"
    via_service = await runs.request_cancel(waiting.run_id, user_id)
    assert via_service.state == "cancelled"


async def test_cancel_terminal_run_returns_current_state(db_factory, monkeypatch):
    """已终态取消幂等：completed 行 cancel 后仍是 completed，不改判、不报错（停止键连点不炸）。"""
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        yield Done()

    _install_fake_stream(monkeypatch, make_gen)
    created = await runs.create_and_start_segment(
        user_id=user_id, snapshot=SimpleNamespace(key="test/model"), request=_request()
    )
    assert await _wait_segment(created.run_id) == "completed"

    result = await chat_runs_api.cancel_run(created.run_id, user=_user(user_id))
    assert result.state == "completed" and result.error_code is None


async def test_cancel_ownership_uniform_404_and_switch_off_404(db_factory, monkeypatch):
    """归属双查统一口径（同续看端点）：别人的 run 与不存在的 run 同样 404、同样文案；
    灰度开关关时取消端点整体不存在（404 先于归属判定）。"""
    owner_id, stranger_id = uuid.uuid4(), uuid.uuid4()
    await _seed_user(db_factory, owner_id)
    await _seed_user(db_factory, stranger_id)
    run_id = await _seed_run_row(db_factory, owner_id, "running")

    with pytest.raises(runs.RunNotFoundError):
        await runs.request_cancel(run_id, stranger_id)
    with pytest.raises(HTTPException) as other_exc:
        await chat_runs_api.cancel_run(run_id, user=_user(stranger_id))
    with pytest.raises(HTTPException) as missing_exc:
        await chat_runs_api.cancel_run("run_00000000000000000000000000000000", user=_user(owner_id))
    assert other_exc.value.status_code == missing_exc.value.status_code == 404
    assert other_exc.value.detail == missing_exc.value.detail

    monkeypatch.setattr(settings, "chat_background_runs_enabled", False)
    with pytest.raises(HTTPException) as off_exc:
        await chat_runs_api.cancel_run(run_id, user=_user(owner_id))
    assert off_exc.value.status_code == 404


async def test_cancel_vs_approval_cas_winner_decides(db_factory, monkeypatch):
    """CAS 定序而非先到特判：

    - cancel 先落终态后，续跑抢不到 `waiting_approval → running`，得 RunStateConflictError
      （端点口径 409，附状态 cancelled）；
    - 续跑先抢到（行已 running）后，cancel 只能记意图，executor 分片点收尾成 cancelled。
    """
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    waiting = await _make_waiting_run(db_factory, monkeypatch, user_id)
    await runs.request_cancel(waiting.run_id, user_id)
    with pytest.raises(runs.RunStateConflictError) as exc_info:
        await runs.resume_approval_segment(
            run_id=waiting.run_id,
            user_id=user_id,
            snapshot=SimpleNamespace(key="test/model"),
            request=_approval_request(waiting.run_id),
        )
    assert exc_info.value.current.state == "cancelled"

    # 反向：续跑先赢，cancel 后到只记意图并最终收尾 cancelled。
    user2_id = uuid.uuid4()
    await _seed_user(db_factory, user2_id)
    waiting2 = await _make_waiting_run(db_factory, monkeypatch, user2_id)

    async def make_gen(kwargs) -> AsyncIterator:  # noqa: ANN001
        await asyncio.sleep(30)
        yield Done()  # pragma: no cover - 取消先到

    _install_fake_stream(monkeypatch, make_gen)
    resumed = await runs.resume_approval_segment(
        run_id=waiting2.run_id,
        user_id=user2_id,
        snapshot=SimpleNamespace(key="test/model"),
        request=_approval_request(waiting2.run_id),
    )
    assert resumed.state == "running"
    accepted = await runs.request_cancel(waiting2.run_id, user2_id)
    assert accepted.state == "running" and accepted.cancel_requested_at is not None
    assert await _wait_segment(waiting2.run_id) == "cancelled"


async def test_startup_sweep_fails_orphans_and_respects_paused_window(db_factory, monkeypatch):
    """启动清扫：worker_id 存在但存活键已消失的 queued/running/waiting 判 failed/worker_restarted；
    paused 只按既有机会式口径处理（过回执窗判 failed/approval_expired、窗内不碰）；终态不碰；幂等。"""
    monkeypatch.setattr(settings, "approval_token_ttl_seconds", 60)
    now = runs._now()
    seeded: dict[str, str] = {}
    for label, state, updated_at in [
        ("queued", "queued", None),
        ("running", "running", None),
        ("waiting", "waiting_approval", None),
        ("paused_fresh", "paused", None),
        ("paused_stale", "paused", now - runs.timedelta(seconds=120)),
        ("completed", "completed", None),
    ]:
        uid = uuid.uuid4()
        await _seed_user(db_factory, uid)
        seeded[label] = await _seed_run_row(db_factory, uid, state, updated_at=updated_at)
        if label == "completed":
            # completed 行补 finished_at 语义位由 update 单独写，不影响「清扫不碰终态」断言
            async with db_factory() as session:
                from sqlalchemy import update as sa_update

                await session.execute(sa_update(ChatRun).where(ChatRun.id == seeded[label]).values(finished_at=now))
                await session.commit()

    swept = await runs.sweep_orphaned_runs_on_startup()
    assert swept == 4

    async with db_factory() as session:
        from sqlalchemy import select as sa_select

        rows = {row.id: row for row in (await session.execute(sa_select(ChatRun))).scalars().all()}

    assert rows[seeded["queued"]].state == "failed"
    assert rows[seeded["queued"]].error_code == "worker_restarted"
    assert rows[seeded["running"]].state == rows[seeded["waiting"]].state == "failed"
    assert rows[seeded["running"]].error_code == rows[seeded["waiting"]].error_code == "worker_restarted"
    assert rows[seeded["paused_fresh"]].state == "paused"
    assert rows[seeded["paused_stale"]].state == "failed"
    assert rows[seeded["paused_stale"]].error_code == "approval_expired"
    assert rows[seeded["completed"]].state == "completed"
    # 判死的补了终态事件（paused 不补：无活跃观看者）
    assert await runs.events_length(seeded["running"]) == 1
    assert await runs.events_length(seeded["paused_stale"]) == 0
    # 幂等：再扫一轮不重复计数
    assert await runs.sweep_orphaned_runs_on_startup() == 0


async def test_startup_sweep_skips_run_of_live_worker(db_factory):
    """别的 worker 的 running 行 + 存活键还在：多实例下这是活任务，绝不能判 failed。"""
    live_worker = "livehost:1111"
    await get_redis().set(runs.worker_key(live_worker), "1", ex=runs.WORKER_KEY_TTL_SECONDS)
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running", worker_id=live_worker)

    assert await runs.sweep_orphaned_runs_on_startup() == 0
    current = await runs.get_owned_run(run_id, user_id)
    assert current.state == "running"
    assert current.error_code is None


async def test_startup_sweep_fails_run_of_dead_worker(db_factory):
    """别的 worker 的 running 行 + 存活键已过期：进程已死，判 failed 并补终态事件。"""
    dead_worker = "deadhost:2222"
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running", worker_id=dead_worker)
    assert await get_redis().exists(runs.worker_key(dead_worker)) == 0

    assert await runs.sweep_orphaned_runs_on_startup() == 1
    current = await runs.get_owned_run(run_id, user_id)
    assert current.state == "failed"
    assert current.error_code == "worker_restarted"
    assert await runs.events_length(run_id) == 1


async def test_startup_sweep_grace_window_for_rows_without_worker_id(db_factory):
    """worker_id 为空的老行：宽限内不碰（可能刚建 queued 行），超过 2×键 TTL 才判 failed。"""
    moment = runs._now()
    fresh_user, stale_user = uuid.uuid4(), uuid.uuid4()
    await _seed_user(db_factory, fresh_user)
    await _seed_user(db_factory, stale_user)
    fresh_id = await _seed_run_row(
        db_factory,
        fresh_user,
        "running",
        worker_id="",
        updated_at=moment - runs.timedelta(seconds=1),
    )
    stale_id = await _seed_run_row(
        db_factory,
        stale_user,
        "running",
        worker_id=None,
        updated_at=moment - runs.timedelta(seconds=runs.ORPHAN_RUN_GRACE_SECONDS + 1),
    )

    assert await runs.sweep_orphaned_runs_on_startup(now=moment) == 1
    assert (await runs.get_owned_run(fresh_id, fresh_user)).state == "running"
    stale = await runs.get_owned_run(stale_id, stale_user)
    assert stale.state == "failed"
    assert stale.error_code == "worker_restarted"
    assert await runs.events_length(stale_id) == 1


async def test_startup_sweep_does_not_exempt_current_worker_id_without_liveness_key(db_factory):
    """worker id 不再有「等于本进程」的豁免：存活键才是唯一判据。

    旧实现用 `worker_id == current_worker_id()` 跳过本 worker 的行——Docker compose 同 host
    同 PID 的重启里新旧 id 相同，这一跳就把上一进程留下的 running 行放生。现在 id 带每进程
    nonce，同 id 但存活键不在的行照常判 failed（启动清扫时本进程还没有 segment 任务）。
    """
    own_worker = runs.current_worker_id()
    assert await get_redis().exists(runs.worker_key(own_worker)) == 0
    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running", worker_id=own_worker)

    assert await runs.sweep_orphaned_runs_on_startup() == 1
    snapshot = await runs.get_owned_run(run_id, user_id)
    assert snapshot.state == "failed"
    assert snapshot.error_code == "worker_restarted"


async def test_same_host_same_pid_restart_orphan_is_swept_after_worker_key_ttl(db_factory, monkeypatch):
    """同 host 同 PID 重启（Docker compose）：新 worker id 带 nonce 不与旧 id 相撞；
    旧心跳键还在时首次启动清扫扫不到，TTL 过后的延迟补扫要把它判 failed。"""
    monkeypatch.setattr(runs.socket, "gethostname", lambda: "samehost")
    monkeypatch.setattr(runs.os, "getpid", lambda: 1)
    monkeypatch.setattr(runs, "_WORKER_ID", None)
    old_worker = runs.current_worker_id()

    user_id = uuid.uuid4()
    await _seed_user(db_factory, user_id)
    run_id = await _seed_run_row(db_factory, user_id, "running", worker_id=old_worker)
    # 模拟「刚崩」：旧进程的心跳键还没到期
    await get_redis().set(runs.worker_key(old_worker), "1", ex=runs.WORKER_KEY_TTL_SECONDS)

    # 重启后的新进程：同 host 同 PID，但 nonce 让它拿到不同的 worker id
    monkeypatch.setattr(runs, "_WORKER_ID", None)
    new_worker = runs.current_worker_id()
    assert new_worker != old_worker

    # 启动那一刻旧键还在：首次启动清扫看不到它
    assert await runs.sweep_orphaned_runs_on_startup() == 0
    assert (await runs.get_owned_run(run_id, user_id)).state == "running"

    # TTL 过后键过期，延迟补扫再来看：这条 same-host/same-pid 重启孤儿行终于判 failed
    await get_redis().delete(runs.worker_key(old_worker))
    await runs.run_delayed_orphan_sweep(asyncio.Event(), delay_seconds=0)
    snapshot = await runs.get_owned_run(run_id, user_id)
    assert snapshot.state == "failed"
    assert snapshot.error_code == "worker_restarted"
    assert await runs.events_length(run_id) == 1


async def test_worker_heartbeat_writes_liveness_key_and_stops(db_factory):
    """心跳任务立即写键（值=过期时刻、TTL=3×间隔），stop 置位后不等满间隔就退出。"""
    stop = asyncio.Event()
    task = asyncio.create_task(runs.run_worker_heartbeat(stop, interval_seconds=0.05))
    try:
        key = runs.worker_key(runs.current_worker_id())
        for _ in range(200):
            if await get_redis().exists(key):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("心跳未在期限内写出 worker 存活键")
        ttl = int(await get_redis().ttl(key))
        assert 0 < ttl <= runs.WORKER_KEY_TTL_SECONDS
        raw = await get_redis().get(key)
        assert isinstance(raw, bytes) and int(raw) > 0
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    assert task.done() and not task.cancelled()


async def test_startup_sweep_wrapper_failure_does_not_block_startup(monkeypatch):
    """清扫本身失败只记日志：lifespan 的包装函数吞错返回，不把服务拦在启动之外。"""
    from app import server as server_module

    async def _boom() -> int:
        raise RuntimeError("database is down")

    monkeypatch.setattr(runs, "sweep_orphaned_runs_on_startup", _boom)
    assert await server_module._sweep_orphaned_chat_runs_on_startup() is None


async def _seed_lease(factory, user_id, lease_id: str, *, now):  # noqa: ANN001
    async with factory() as session:
        session.add(
            SandboxLease(
                id=lease_id,
                user_id=user_id,
                session_id="sess_run_test",
                provider="fake",
                provider_ref="ref-1",
                template="tpl",
                template_version="v1",
                state="ready",
                created_at=now - runs.timedelta(hours=5),
                last_activity=now - runs.timedelta(hours=5),
                hard_expires_at=now - runs.timedelta(minutes=1),
            )
        )
        await session.commit()


async def test_find_destroyable_excludes_lease_of_active_run(db_factory, monkeypatch):
    """回收排除行为（真 SQL 走 sqlite）：在途 run 且 deadline 未过时，其租约连硬 TTL 到期候选
    都不进候选集（只是不让 reaper 先拆，provider 侧硬顶时钟不受影响——见 lease.py 双时钟注释）；
    deadline 已过、或灰度开关关时，同一租约照常进候选集。"""
    now = runs._now()
    # sqlite 回读的 datetime 是 naive，find_destroyable 末尾的 Python 侧比较要求与 now 同 naive
    # （真 PG 的 TIMESTAMPTZ 回来是 aware，生产路径不走这里的 naive 分支）。
    naive_now = now.replace(tzinfo=None)

    async def candidates_for(user_case: str) -> list[str]:  # noqa: ANN202
        uid = uuid.uuid4()
        await _seed_user(db_factory, uid)
        await _seed_lease(db_factory, uid, f"sbx_{user_case}", now=now)
        if user_case != "norun":
            deadline = now - runs.timedelta(minutes=1) if user_case == "past" else now + runs.timedelta(hours=1)
            await _seed_run_row(db_factory, uid, "running", deadline_at=deadline)
        async with db_factory() as session:
            found = await lease_repo.find_destroyable(session, now=naive_now)
        return [c.lease.id for c in found]

    assert "sbx_active" not in await candidates_for("active")
    assert "sbx_past" in await candidates_for("past")
    assert "sbx_norun" in await candidates_for("norun")

    monkeypatch.setattr(settings, "chat_background_runs_enabled", False)
    # 开关关：同一形状（在途 run + deadline 未过）的租约必须在候选里（条件整体不进查询）
    uid = uuid.uuid4()
    await _seed_user(db_factory, uid)
    await _seed_lease(db_factory, uid, "sbx_off", now=now)
    await _seed_run_row(db_factory, uid, "running", deadline_at=now + runs.timedelta(hours=1))
    async with db_factory() as session:
        found_off = await lease_repo.find_destroyable(session, now=naive_now)
    assert "sbx_off" in [c.lease.id for c in found_off]
