"""回收循环与租约口径的行为锁。

这一层锁三件「读代码能看懂、改错也照样跑」的事：

1. **硬上限不被软时钟否决**——`hard_ttl` 到期的候选必须无条件销毁。心跳只证明「客户端还在看」，
   而 provider 侧 `timeout=hard_ttl` 到点已经把机器杀了；用心跳续命会让租约永远停在 `ready`。
2. **单台失败只影响那一台**——导出链路抛的不是 `SandboxError`（httpx 超时、SDK 内部异常），
   漏接就会整轮中止，还会让那台机器连销毁都没走到。
3. **`destroy_failed` 占容量、进封禁清单**——它的定义是「provider 说没销毁成功」，机器一定还在跑。

零基础设施：`async_session_maker` 换成一个只当「事务边界」的空会话，Redis 与 provider 都是替身。
真实的 `find_destroyable` 需要 Postgres，不在这里验；这里验的是回收器**怎么用**它的结果。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.config.settings import (
    SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS,
    SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS,
    Settings,
)
from app.db import SandboxCommand, SandboxLease
from app.services.sandbox import artifacts, lease_service, reaper
from app.services.sandbox import lease as lease_repo
from app.services.sandbox.base import (
    MAX_EXEC_TIMEOUT_S,
    ExecResult,
    SandboxCapacityError,
    SandboxError,
    SandboxFileList,
    SandboxHandle,
    SandboxSpec,
)
from app.services.sandbox.lease import (
    DESTROY_ERROR,
    DESTROY_HARD_TTL,
    DESTROY_IDLE,
    DESTROY_USER_BANNED,
    DESTROY_VANISHED,
    LIVE_STATES,
    OPEN_STATES,
    STATE_DESTROY_FAILED,
    STATE_DESTROYED,
    STATE_DESTROYING,
    STATE_PROVISIONING,
    STATE_READY,
    DestroyCandidate,
    LeaseView,
    list_active_for_user,
)


class _NullSession:
    """回收器只把它当「事务边界」用：本文件把所有 SQL 级依赖都换成了替身。"""

    async def __aenter__(self) -> _NullSession:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _Rows:
    """`AsyncScalarResult` 的最小替身：只需要可迭代。"""

    def __init__(self, rows: list[SandboxLease]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)


class _Result:
    """`session.execute(...).first()` 的最小替身。"""

    def __init__(self, row: object | None) -> None:
        self._row = row

    def first(self) -> object | None:
        return self._row


class _RecordingSession:
    """记录语句、按序吐出预设结果。用来验「哪条 SQL 带上了哪些状态」，不连数据库。"""

    def __init__(
        self,
        *,
        counts: list[int | None] | None = None,
        rows: list[SandboxLease] | None = None,
        #: `session.scalar(select(SandboxLease))` 这类「取一行」的调用（`get_active_lease` 等）用它。
        scalar_rows: list[SandboxLease | None] | None = None,
        #: `session.execute(update(...).returning(...))` 的结果（`mark_destroying` 的 claim 快照）。
        execute_rows: list[object | None] | None = None,
    ) -> None:
        self._counts = list(counts or [])
        self._rows = list(rows or [])
        self._scalar_rows = list(scalar_rows or [])
        self._execute_rows = list(execute_rows or [])
        self.statements: list[object] = []
        #: 写路径的提交次数：状态迁移必须立刻对其他 worker / 回收循环可见。
        self.commits = 0

    async def scalar(self, statement: object) -> object:
        self.statements.append(statement)
        if self._scalar_rows:
            return self._scalar_rows.pop(0)
        return self._counts.pop(0) if self._counts else 0

    async def scalars(self, statement: object) -> _Rows:
        self.statements.append(statement)
        return _Rows(self._rows)

    async def execute(self, statement: object) -> _Result:
        self.statements.append(statement)
        return _Result(self._execute_rows.pop(0) if self._execute_rows else None)

    async def commit(self) -> None:
        """只当「事务边界」用：本文件不连数据库，条件 UPDATE 改到了没有由 `counts` 预设。"""
        self.commits += 1


def _sql(statement: object) -> str:
    """把语句编译成带字面量的 SQL：断言看的是「WHERE 里到底列了哪些状态」。"""
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]


def _lease(lease_id: str, *, ref: str | None = "fake-1") -> LeaseView:
    return LeaseView(
        id=lease_id,
        user_id=uuid.uuid4(),
        session_id=f"sess_{uuid.uuid4().hex}",
        provider="fake",
        provider_ref=ref,
        state=STATE_READY,
        artifact_uri=None,
        hard_expires_at=datetime.now(timezone.utc),
    )


def _candidate(lease_id: str, *, reason: str, ref: str | None = "fake-1", state: str = STATE_READY) -> DestroyCandidate:
    return DestroyCandidate(lease=replace(_lease(lease_id, ref=ref), state=state), reason=reason)


def _claim_row(lease_id: str, *, provider_ref: str | None = "fake-1", artifact_uri: str | None = None) -> SandboxLease:
    """`mark_destroying` 的 RETURNING 行列：字段与 SandboxLease 同名，`_view` 直接读。"""
    return SandboxLease(
        id=lease_id,
        user_id=uuid.uuid4(),
        session_id="sess_claim",
        provider="fake",
        provider_ref=provider_ref,
        template="tpl",
        template_version="1",
        state=STATE_DESTROYING,
        artifact_uri=artifact_uri,
        hard_expires_at=datetime.now(timezone.utc),
    )


class _SessionMaker:
    """把 `async_session_maker()` 换成一个固定会话：`lease_service` 自己开会话，用例只关心语句。"""

    def __init__(self, session: _RecordingSession) -> None:
        self._session = session

    def __call__(self) -> _SessionMaker:
        return self

    async def __aenter__(self) -> _RecordingSession:
        return self._session

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


@pytest.fixture
async def lease_db(monkeypatch, tmp_path):
    """文件 sqlite 上的真 `sandbox_lease` 表：状态迁移的 SQL 语义（RETURNING / coalesce）在这里验。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/sandbox_lease.db")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: SandboxLease.__table__.create(sync_conn))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(lease_service, "async_session_maker", factory)
    monkeypatch.setattr(reaper, "async_session_maker", factory)
    yield factory
    await engine.dispose()


class FakeProvider:
    """只实现回收器真正用到的两个动作；`SandboxProvider` 的其余方法留空实现。"""

    name = "fake"

    def __init__(self) -> None:
        self.destroyed: list[str] = []
        self.destroy_error: BaseException | None = None
        #: 按 ref 注入失败：批量销毁的隔离用例要让「第一台失败、第二台成功」同时成立。
        self.destroy_errors: dict[str, BaseException] = {}
        self.destroy_delay = 0.0

    async def create(self, spec: SandboxSpec) -> SandboxHandle:  # pragma: no cover - 回收不建机
        raise AssertionError("回收不该建机")

    async def exec(self, ref: str, command: str, *, timeout_s: int = 120, workdir: str | None = None, owner_tag=None):  # noqa: ANN001, ANN201, ARG002
        return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1)

    async def put_file(self, ref: str, path: str, data: bytes, *, owner_tag=None) -> None:  # noqa: ANN001, ARG002
        return None

    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag=None) -> bytes:  # noqa: ANN001, ARG002
        return b""

    async def list_files(self, ref: str, workdir: str, *, owner_tag=None):  # noqa: ANN001, ANN201, ARG002
        return SandboxFileList()

    async def destroy(self, ref: str, *, owner_tag=None) -> None:  # noqa: ANN001, ARG002
        if self.destroy_delay:
            await asyncio.sleep(self.destroy_delay)
        error = self.destroy_errors.get(ref, self.destroy_error)
        if error is not None:
            raise error
        self.destroyed.append(ref)

    async def is_alive(self, ref: str) -> bool:  # pragma: no cover - 回收不核对存活
        return True


@dataclass
class ReapHarness:
    """一轮回收的全部替身与记录。行为按需注入，避免每个用例各写一份 monkeypatch。"""

    candidates: list[DestroyCandidate] = field(default_factory=list)
    heartbeats: set[str] = field(default_factory=set)
    export_raises: dict[str, BaseException] = field(default_factory=dict)
    mark_destroying_raises: set[str] = field(default_factory=set)
    provider: FakeProvider = field(default_factory=FakeProvider)
    #: `mark_destroyed` 落下的 (lease_id, reason, artifact_uri)
    destroyed: list[tuple[str, str, str | None]] = field(default_factory=list)
    #: `mark_destroy_failed` 落下的 (lease_id, error)
    failed_marks: list[tuple[str, str]] = field(default_factory=list)
    #: `set_artifact_uri` 落下的 (lease_id, artifact_uri)
    artifacts: list[tuple[str, str]] = field(default_factory=list)
    #: 导出结果：lease_id -> artifact_uri / None
    export_results: dict[str, str | None] = field(default_factory=dict)
    marked_destroying: list[str] = field(default_factory=list)
    #: 抢占会失败的租约：模拟「扫描之后它又被 touch 过」（条件 UPDATE 复查活动时间没过）。
    claim_lost: set[str] = field(default_factory=set)
    #: 每次抢占传下去的 `idle_before`（None = 没传，即不复查活动时间）。
    claim_idle_before: dict[str, datetime | None] = field(default_factory=dict)

    async def find_destroyable(self, session, *, now=None, idle_seconds=None):  # noqa: ANN001, ANN201, ARG002
        return self.candidates

    async def find_stale_provisioning(self, session, *, older_than):  # noqa: ANN001, ANN201, ARG002
        return []

    async def heartbeat_alive(self, redis, lease_id: str) -> bool:  # noqa: ANN001, ARG002
        return lease_id in self.heartbeats

    async def mark_destroying(self, session, lease_id: str, *, now=None, idle_before=None) -> LeaseView | None:  # noqa: ANN001, ANN201, ARG002
        if lease_id in self.mark_destroying_raises:
            raise RuntimeError("database is down")
        self.claim_idle_before[lease_id] = idle_before
        if lease_id in self.claim_lost:
            return None
        self.marked_destroying.append(lease_id)
        for candidate in self.candidates:
            if candidate.lease.id == lease_id:
                return replace(candidate.lease, state=STATE_DESTROYING)
        return None

    async def mark_destroyed(self, session, lease_id: str, *, reason: str, artifact_uri=None) -> None:  # noqa: ANN001, ARG002
        self.destroyed.append((lease_id, reason, artifact_uri))

    async def mark_destroy_failed(self, session, lease_id: str, *, error: str, reason: str = "error") -> None:  # noqa: ANN001, ARG002
        self.failed_marks.append((lease_id, error))

    async def set_artifact_uri(self, session, lease_id: str, artifact_uri: str) -> None:  # noqa: ANN001, ARG002
        self.artifacts.append((lease_id, artifact_uri))

    async def export_workspace(self, provider, lease: LeaseView, *, workdir: str) -> str | None:  # noqa: ANN001, ARG002
        error = self.export_raises.get(lease.id)
        if error is not None:
            raise error
        return self.export_results.get(lease.id)


@pytest.fixture
def reap(monkeypatch) -> ReapHarness:
    """把回收器依赖的 DB / Redis / provider / 导出链路全部换成替身。"""
    harness = ReapHarness()
    monkeypatch.setattr(reaper, "async_session_maker", _NullSession)
    monkeypatch.setattr(reaper, "get_redis", lambda: object())
    monkeypatch.setattr(reaper, "find_destroyable", harness.find_destroyable)
    monkeypatch.setattr(reaper, "find_stale_provisioning", harness.find_stale_provisioning)
    monkeypatch.setattr(reaper, "heartbeat_alive", harness.heartbeat_alive)
    monkeypatch.setattr(reaper, "mark_destroying", harness.mark_destroying)
    monkeypatch.setattr(reaper, "mark_destroyed", harness.mark_destroyed)
    monkeypatch.setattr(reaper, "mark_destroy_failed", harness.mark_destroy_failed)
    monkeypatch.setattr(reaper, "set_artifact_uri", harness.set_artifact_uri)
    monkeypatch.setattr(reaper, "export_workspace", harness.export_workspace)
    return harness


# ---------------------------------------------------------------------
# ① 硬上限到期：心跳不能否决
# ---------------------------------------------------------------------
async def test_hard_ttl_lease_is_destroyed_even_when_heartbeat_is_alive(reap: ReapHarness):
    """开着标签页的用户也会到硬上限。

    provider 侧 `timeout=hard_ttl` 到点已经把机器杀掉，此时心跳仍然活着；用心跳否决就留下一条
    `ready` 且 `provider_ref` 指向不存在机器的租约，所有沙箱工具永久失败且提示「请重试」。
    """
    reap.candidates = [_candidate("sbx_expired", reason=DESTROY_HARD_TTL)]
    reap.heartbeats = {"sbx_expired"}

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.skipped_heartbeat == 0
    assert summary.destroyed == 1
    # 原因必须原样传到终态：界面据此说「到硬上限了」，而不是含糊的「坏了」。
    assert reap.destroyed == [("sbx_expired", DESTROY_HARD_TTL, None)]
    assert reap.provider.destroyed == ["fake-1"]


async def test_idle_lease_with_live_heartbeat_is_skipped(reap: ReapHarness):
    """硬上限之前心跳仍然是一票否决：用户还开着页面，机器不该被回收。"""
    reap.candidates = [_candidate("sbx_idle", reason=DESTROY_IDLE)]
    reap.heartbeats = {"sbx_idle"}

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.skipped_heartbeat == 1
    assert summary.destroyed == 0
    assert reap.marked_destroying == []
    assert reap.provider.destroyed == []


# ---------------------------------------------------------------------
# 1b. 陈旧快照：扫描之后被 touch 过的机器不能被拆
# ---------------------------------------------------------------------
async def test_activity_after_the_scan_wins_the_race(reap: ReapHarness):
    """候选是几轮 SQL 之前的快照，而排在前面的候选可能要拆几分钟（导出产物 + provider 销毁）。

    这期间用户重新开始用（touch + 一条长命令）完全正常。条件 UPDATE 不复查活动时间，就会照旧
    把正在跑的机器抽走。`idle_before` 就是把「本轮扫描的空闲阈值」一起带进那条 UPDATE。
    """
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    reap.candidates = [_candidate("sbx_busy", reason=DESTROY_IDLE)]
    # 抢占失败 = 条件 UPDATE 里那条「活动时间仍然早于阈值」没过。
    reap.claim_lost = {"sbx_busy"}

    summary = await reaper.reap_once(now=now, provider=reap.provider)

    assert summary.destroyed == 0
    assert summary.skipped_stale_snapshot == 1
    assert reap.destroyed == [], "抢占失败就不能再往下导出 + 销毁"
    assert reap.provider.destroyed == []
    assert reap.claim_idle_before["sbx_busy"] == now - timedelta(seconds=settings.sandbox_idle_seconds)


async def test_hard_ttl_and_destroy_failed_claims_do_not_recheck_activity(reap: ReapHarness):
    """硬上限与 `destroy_failed` 不复查活动时间。

    硬上限由硬时钟兜底：对活动时间网开一面就等于「一次 touch 就能无限续命」，而 provider 侧
    `timeout=hard_ttl` 已经把机器杀了。`destroy_failed` 则是「机器已经坏了，越早重试越好」，
    用空闲阈值拖住它只会让这台拆不掉的机器留得更久。
    """
    reap.candidates = [
        _candidate("sbx_expired", reason=DESTROY_HARD_TTL),
        _candidate("sbx_stuck", reason=DESTROY_ERROR, state=STATE_DESTROY_FAILED),
    ]

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.destroyed == 2
    assert reap.claim_idle_before == {"sbx_expired": None, "sbx_stuck": None}


async def test_mark_destroying_rechecks_activity_only_when_asked():
    """`idle_before` 是可选的活动时间谓词：传了才复查，不传保持「用户当场要求销毁」的原语义。"""
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session = _RecordingSession(execute_rows=[None])

    claimed = await lease_repo.mark_destroying(
        cast(Any, session), "sbx_busy", now=moment, idle_before=moment - timedelta(seconds=600)
    )

    assert claimed is None, "条件 UPDATE 没匹配到行就是没抢到"
    sql = _sql(session.statements[0])
    assert "last_activity" in sql, "必须复查活动时间（coalesce 到 created_at）"
    assert "created_at" in sql
    assert "'destroying'" in sql, "状态条件不能被活动时间谓词替换掉"


async def test_mark_destroying_keeps_the_old_semantics_without_idle_before():
    """reset 等调用方不传 `idle_before`：那是用户当场要求的销毁，活动时间是新的才正常。"""
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session = _RecordingSession(execute_rows=[_claim_row("sbx_now")])

    claimed = await lease_repo.mark_destroying(cast(Any, session), "sbx_now", now=moment)
    assert "last_activity" not in _sql(session.statements[0])
    assert claimed is not None and claimed.id == "sbx_now"


# ---------------------------------------------------------------------
# 1c. provisioning 窗口的销毁逃逸：销毁请求必须能抢进 destroying，建机方不得 claim 成 ready
# ---------------------------------------------------------------------
async def test_mark_destroying_accepts_provisioning():
    """封禁/重置在建机窗口到来时，`mark_destroying` 必须认 provisioning（迁到 destroying）。

    只认 ready/paused 时，销毁方抢不到便静默跳过，建机方随后 claim 成 ready，机器逃逸到空闲回收。
    """
    session = _RecordingSession(execute_rows=[_claim_row("sbx_building")])

    claimed = await lease_repo.mark_destroying(cast(Any, session), "sbx_building")
    assert claimed is not None
    assert f"'{STATE_PROVISIONING}'" in _sql(session.statements[0])


async def test_mark_destroying_returns_the_provider_ref_written_after_the_snapshot(lease_db):
    """候选快照还是 provisioning（provider_ref=NULL）时建机方先 claim 成 ready，销毁权照样要拿到 ref。

    旧实现 `mark_destroying` 只返回 bool：调用方手里的 LeaseView 仍是读候选时的旧快照，
    `provider_ref` 为 None -> 跳过 `provider.destroy` -> `mark_destroyed`，机器 R 泄漏。
    条件 UPDATE 自己命中的那一行才有新 ref（RETURNING），返回的快照必须来自它。
    """
    from sqlalchemy import update

    user_id = uuid.uuid4()
    async with lease_db() as session:
        session.add(
            SandboxLease(
                id="sbx_race",
                user_id=user_id,
                session_id="sess_race",
                provider="fake",
                provider_ref=None,
                template="tpl",
                template_version="1",
                state=STATE_PROVISIONING,
                hard_expires_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    async with lease_db() as session:
        snapshot = await lease_repo.get_resettable_lease(session, user_id=user_id)
        assert snapshot is not None and snapshot.state == STATE_PROVISIONING and snapshot.provider_ref is None
        # 建机方抢在这条 mark_destroying 之前提交了 provisioning -> ready + provider_ref=r1。
        await session.execute(
            update(SandboxLease).where(SandboxLease.id == "sbx_race").values(state=STATE_READY, provider_ref="r1")
        )
        await session.commit()

        claimed = await lease_repo.mark_destroying(session, "sbx_race")

    assert claimed is not None
    assert claimed.provider_ref == "r1", "必须返回条件 UPDATE 刚命中的那一行，而不是上一份快照"
    assert claimed.state == STATE_DESTROYING


async def test_claim_for_reset_returns_the_fresh_claim_snapshot_after_the_provisioning_race(lease_db, monkeypatch):
    """reset 的整条读候选 -> mark_destroying 链路必须把 RETURNING 的 provider_ref 交给调用方。"""
    from sqlalchemy import update

    user_id = uuid.uuid4()
    async with lease_db() as session:
        session.add(
            SandboxLease(
                id="sbx_race_reset",
                user_id=user_id,
                session_id="sess_race",
                provider="fake",
                provider_ref=None,
                template="tpl",
                template_version="1",
                state=STATE_PROVISIONING,
                hard_expires_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    real_get = lease_repo.get_resettable_lease

    async def snapshot_then_builder_wins(session, *, user_id, now=None):  # noqa: ANN001, ANN202
        snapshot = await real_get(session, user_id=user_id, now=now)
        assert snapshot is not None and snapshot.provider_ref is None
        await session.execute(
            update(SandboxLease).where(SandboxLease.id == snapshot.id).values(state=STATE_READY, provider_ref="r1")
        )
        await session.commit()
        return snapshot

    monkeypatch.setattr(lease_repo, "get_resettable_lease", snapshot_then_builder_wins)

    lease, won = await lease_service.claim_for_reset(user_id=user_id)

    assert won is True
    assert lease is not None and lease.provider_ref == "r1"


async def test_destroy_many_destroys_the_provider_ref_from_the_fresh_claim(lease_db, monkeypatch):
    """封禁路径拿 list_active_for_user 的旧快照（provisioning、无 ref）读候选，builder 随后写 ref；
    抢到销毁权后必须对 RETURNING 快照里的 r1 调 `provider.destroy`，而不是因为旧快照为 None 跳过。"""
    from sqlalchemy import update

    user_id = uuid.uuid4()
    async with lease_db() as session:
        session.add(
            SandboxLease(
                id="sbx_race_ban",
                user_id=user_id,
                session_id="sess_race",
                provider="fake",
                provider_ref=None,
                template="tpl",
                template_version="1",
                state=STATE_PROVISIONING,
                hard_expires_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()
    async with lease_db() as session:
        snapshots = await list_active_for_user(session, user_id=user_id)
    assert len(snapshots) == 1 and snapshots[0].provider_ref is None

    async with lease_db() as session:
        await session.execute(
            update(SandboxLease).where(SandboxLease.id == "sbx_race_ban").values(state=STATE_READY, provider_ref="r1")
        )
        await session.commit()

    provider = FakeProvider()

    async def fake_export(backend, lease, *, workdir):  # noqa: ANN001, ANN202, ARG001
        return None

    monkeypatch.setattr(reaper, "export_workspace", fake_export)
    destroyed = await reaper._destroy_many(snapshots, reason=DESTROY_USER_BANNED, provider=provider)  # noqa: SLF001

    assert destroyed == 1
    assert provider.destroyed == ["r1"], "必须真的对刚写进租约的 provider_ref 调 destroy"


class _NestedTx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _ProvisioningSession:
    """`ensure_lease` 的最小有状态替身：按语句字面 SQL 复刻条件 UPDATE 的 claim 语义。

    只覆盖本文件这组用例走到的会话方法；建机期间的并发动作由假 `create` 直接改 `row` 模拟
    （销毁方抢成 destroying / 删号级联删行），与真实并发的落点一致。
    """

    def __init__(self) -> None:
        self.row: SandboxLease | None = None
        self.statements: list[object] = []
        self.commits = 0

    def begin_nested(self) -> _NestedTx:
        return _NestedTx()

    def add(self, row: SandboxLease) -> None:
        self.row = row

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, statement: object) -> None:
        self.statements.append(statement)
        return None

    async def scalar(self, statement: object) -> object:
        self.statements.append(statement)
        sql = _sql(statement)
        if sql.startswith("UPDATE"):
            # provisioning -> ready 的 claim：状态已离开 provisioning 就改不到行（返回 None）。
            if self.row is not None and self.row.state == STATE_PROVISIONING:
                matched = re.search(r"provider_ref='([^']*)'", sql)
                self.row.state = STATE_READY
                self.row.provider_ref = matched.group(1) if matched else None
                return self.row.id
            return None
        if "count" in sql:
            return 0
        if self.row is not None and self.row.state in LIVE_STATES:
            return self.row
        return None


async def test_builder_destroys_its_handle_when_destroy_claimed_the_lease_during_provisioning():
    """封禁路径在建机窗口抢成 destroying 后，建机方不得 claim 成 ready，必须销毁自己刚建出的句柄。

    异常语义不变：仍按既有契约抛 `SandboxError`（工具层译成统一失败文案），只是抛之前机器已销毁、
    不再是「需要人工回收」。
    """
    session = _ProvisioningSession()
    provider = FakeProvider()

    async def create(spec: SandboxSpec) -> SandboxHandle:
        assert session.row is not None
        session.row.state = STATE_DESTROYING  # 模拟 `mark_destroying` 在建机窗口抢到销毁权
        return SandboxHandle(ref="fake-1", ready_ms=1)

    async def destroy(ref: str) -> None:
        await provider.destroy(ref)

    with pytest.raises(SandboxError):
        await lease_repo.ensure_lease(
            cast(Any, session), user_id=uuid.uuid4(), session_id="sess_x", create=create, destroy=destroy
        )

    assert provider.destroyed == ["fake-1"], "刚建出的句柄必须由建机方销毁"
    assert session.row is not None
    assert session.row.state == STATE_DESTROYING, "不得 claim 成 ready"
    assert session.row.provider_ref is None


async def test_builder_destroys_its_handle_when_the_lease_row_vanishes_during_provisioning():
    """删号级联删掉租约行时，建机方同样销毁自建句柄（同一条 claim 失败路径），不留无主机器。"""
    session = _ProvisioningSession()
    provider = FakeProvider()

    async def create(spec: SandboxSpec) -> SandboxHandle:
        session.row = None  # 模拟用户行被删后租约行级联消失
        return SandboxHandle(ref="fake-1", ready_ms=1)

    async def destroy(ref: str) -> None:
        await provider.destroy(ref)

    with pytest.raises(SandboxError):
        await lease_repo.ensure_lease(
            cast(Any, session), user_id=uuid.uuid4(), session_id="sess_x", create=create, destroy=destroy
        )

    assert provider.destroyed == ["fake-1"]


async def test_normal_provisioning_still_claims_ready_without_a_destroy_request():
    """回归：没有销毁请求时 provisioning -> ready 且 provider_ref 回填，行为逐字不变。"""
    session = _ProvisioningSession()
    provider = FakeProvider()

    async def create(spec: SandboxSpec) -> SandboxHandle:
        return SandboxHandle(ref="fake-1", ready_ms=1)

    async def destroy(ref: str) -> None:
        await provider.destroy(ref)

    lease, created = await lease_repo.ensure_lease(
        cast(Any, session), user_id=uuid.uuid4(), session_id="sess_x", create=create, destroy=destroy
    )

    assert created is True
    assert lease.state == STATE_READY
    assert lease.provider_ref == "fake-1"
    assert provider.destroyed == []
    assert session.row is not None
    assert session.row.state == STATE_READY
    assert session.row.provider_ref == "fake-1"


# ---------------------------------------------------------------------
# 1d. 卡在 destroying 的中间态：有 ref 就重试销毁，没 ref 只能告警终结
# ---------------------------------------------------------------------
async def test_stalled_destroying_is_retried_and_finalized(reap: ReapHarness):
    """`mark_destroying` 迁出的 `destroying` 由回收循环终结：超过时限后重抢，有 ref 就再销毁一次。

    `provider.destroy` 的契约是幂等（`base.py`），所以重试真的再调一次是安全的：上一轮可能死在
    「机器已拆、终态还没落库」，也可能死在导出/销毁中途。心跳不能否决这次重试——这行已经离开
    可复用状态却仍占容量位，上一次销毁者崩在 `mark_destroyed` 之前时客户端很可能一直开着页面。
    """
    reap.candidates = [_candidate("sbx_stalled", reason=DESTROY_IDLE, state=STATE_DESTROYING)]
    reap.heartbeats = {"sbx_stalled"}

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.skipped_heartbeat == 0, "destroying 已经不能在用了，心跳不该拖住重试"
    assert summary.destroyed == 1
    assert reap.provider.destroyed == ["fake-1"], "契约保证幂等，重试必须真的再销毁一次"
    assert reap.destroyed == [("sbx_stalled", DESTROY_IDLE, None)], "成功后必须落终态，否则永久占容量位"
    assert reap.claim_idle_before["sbx_stalled"] is None, "机器早已在拆，活动时间不参与这次重抢"


async def test_stalled_destroying_without_ref_is_terminated_with_an_error_log(reap: ReapHarness, caplog):
    """没有 `provider_ref` 的卡死 `destroying` 无法恢复句柄：必须 error 告警后终结，不能无限滞留。

    两种来路只有一种还能自愈：建机方已经接管（它会销毁自建句柄，行随即终结/级联删除）；
    建机方在拿到 ref 之前崩了，则没有任何句柄可用——继续留在 `destroying` 只会永久占住该用户
    唯一的容量位（`get_active_lease` 不认它、reset 也只能重抢同一行）。
    """
    reap.candidates = [_candidate("sbx_no_ref", reason=DESTROY_IDLE, ref=None, state=STATE_DESTROYING)]

    with caplog.at_level("ERROR", logger="app.services.sandbox.reaper"):
        summary = await reaper.reap_once(provider=reap.provider)

    assert summary.stalled_without_ref == 1
    assert summary.destroyed == 0, "没有句柄就没有「已销毁」这回事，计数要诚实"
    assert reap.destroyed == [("sbx_no_ref", DESTROY_IDLE, None)], "必须终结，否则永久滞留在中间态"
    assert reap.provider.destroyed == [], "没有句柄，不能猜着去拆"
    assert any("没有 provider_ref" in record.getMessage() for record in caplog.records), "要留下可查的 error"


# ---------------------------------------------------------------------
# ② 单台失败只影响那一台
# ---------------------------------------------------------------------
async def test_export_failure_still_destroys_the_machine(reap: ReapHarness):
    """导出链路抛的不是 `SandboxError`（httpx 超时、SDK 内部异常）。

    产物是尽力而为，机器必须回收：漏接会让这台机器连 `destroy` 都没走到，停在 `destroying`
    里等 15 分钟重抢，期间一直占着该用户唯一的容量位。
    """
    reap.candidates = [_candidate("sbx_a", reason=DESTROY_IDLE)]
    reap.export_raises["sbx_a"] = RuntimeError("httpx.ReadTimeout")

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.failed == 0
    assert reap.destroyed == [("sbx_a", DESTROY_IDLE, None)]
    assert reap.provider.destroyed == ["fake-1"]
    assert reap.failed_marks == [], "机器已经拆掉了，不该落成 destroy_failed"


async def test_one_machine_failure_does_not_abort_the_round(reap: ReapHarness):
    """第一台抛未预期异常时，第二轮候选不能被一起放弃。"""
    reap.candidates = [
        _candidate("sbx_bad", reason=DESTROY_IDLE, ref="fake-1"),
        _candidate("sbx_good", reason=DESTROY_IDLE, ref="fake-2"),
    ]
    reap.mark_destroying_raises = {"sbx_bad"}

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.failed == 1
    assert summary.destroyed == 1
    assert [row[0] for row in reap.destroyed] == ["sbx_good"]
    assert reap.provider.destroyed == ["fake-2"]


async def test_force_destroy_isolates_one_machine_failure(reap: ReapHarness, caplog):
    """封禁/删号的批量销毁：第一台抛未预期异常，第二台仍必须被拆。

    `_destroy_lease` 只把 `SandboxError` / 超时翻译成 `destroy_failed`；httpx 超时这类非契约异常
    会穿到 `_destroy_many`。不在这里逐台隔离，一封禁止求会让剩下几台机器继续跑，而调用方只拿到
    一个 500。第一台不落终态（也不落 `destroy_failed`），留 warning 等下一轮按 `destroying` 重抢。
    """
    leases = [_lease("sbx_bad", ref="fake-1"), _lease("sbx_good", ref="fake-2")]
    reap.candidates = [DestroyCandidate(lease=lease, reason=DESTROY_USER_BANNED) for lease in leases]
    reap.provider.destroy_errors["fake-1"] = RuntimeError("httpx.ReadTimeout")

    with caplog.at_level("WARNING", logger="app.services.sandbox.reaper"):
        destroyed = await reaper._destroy_many(  # noqa: SLF001 - 隔离行为本身就是要锁的契约
            leases, reason=DESTROY_USER_BANNED, provider=reap.provider
        )

    assert destroyed == 1
    assert reap.provider.destroyed == ["fake-2"], "一台失败不能放过剩下的机器"
    assert reap.destroyed == [("sbx_good", DESTROY_USER_BANNED, None)], "失败的那台不能假装已终结"
    assert reap.failed_marks == [], "未预期异常只在本轮跳过；落 destroy_failed 是 provider 明确失败时的路径"
    assert any("sbx_bad" in record.getMessage() for record in caplog.records), "失败那台要留 warning"


# ---------------------------------------------------------------------
# ③ `destroy_failed` 占容量、进封禁清单
# ---------------------------------------------------------------------
async def test_capacity_counts_destroy_failed_machines():
    """容量口径必须覆盖「provider 没确认释放」的状态。

    漏掉 `destroy_failed` 的后果是：reset 失败一次 → 下一次 exec 立刻再建一台 → 同一用户两台机器，
    全局上限同时失效（节点池被打爆）。
    """
    assert STATE_DESTROY_FAILED in OPEN_STATES
    assert STATE_DESTROY_FAILED not in LIVE_STATES, "LIVE_STATES 喂部分唯一索引，不能让该用户开不出新机器"

    session = _RecordingSession(counts=[0, 0])
    # 替身只实现真正用到的那几个会话方法（模块 docstring 的「零基础设施」约定），
    # 所以这里显式断言成 `AsyncSession`，而不是让类型检查把每个用例都标红。
    await lease_repo._reject_if_at_capacity(cast(Any, session), uuid.uuid4())  # noqa: SLF001 - 容量判定本身就是要锁的行为

    assert len(session.statements) == 2, "每用户一次 + 全站一次"
    for statement in session.statements:
        assert "'destroy_failed'" in _sql(statement)


async def test_per_user_capacity_still_rejects_over_the_limit():
    """口径加上 `destroy_failed` 之后，超限仍然是直接拒绝而不是静默放行。"""
    session = _RecordingSession(counts=[settings.sandbox_max_per_user, 0])

    with pytest.raises(SandboxCapacityError):
        await lease_repo._reject_if_at_capacity(cast(Any, session), uuid.uuid4())  # noqa: SLF001


async def test_ban_list_includes_destroy_failed_machines():
    """封禁时要拆的清单同样走 `OPEN_STATES`：漏掉 `destroy_failed` 的那台机器会继续跑。"""
    user_id = uuid.uuid4()
    row = SandboxLease(
        id="sbx_left_behind",
        user_id=user_id,
        session_id="sess_x",
        provider="fake",
        provider_ref="fake-1",
        template="tpl",
        template_version="1",
        state=STATE_DESTROY_FAILED,
        hard_expires_at=datetime.now(timezone.utc),
    )
    session = _RecordingSession(rows=[row])

    leases = await list_active_for_user(cast(Any, session), user_id=user_id)

    assert [lease.id for lease in leases] == ["sbx_left_behind"]
    assert "'destroy_failed'" in _sql(session.statements[0])


def _destroy_failed_row(user_id: uuid.UUID, *, lease_id: str = "sbx_stuck") -> SandboxLease:
    return SandboxLease(
        id=lease_id,
        user_id=user_id,
        session_id="sess_x",
        provider="fake",
        provider_ref="fake-1",
        template="tpl",
        template_version="1",
        state=STATE_DESTROY_FAILED,
        hard_expires_at=datetime.now(timezone.utc),
    )


async def test_destroy_failed_is_retried_even_when_the_heartbeat_is_alive(reap: ReapHarness):
    """`destroy_failed` 不看心跳：它已经坏了，应当尽快重试。

    心跳只证明「客户端还在看」，而 `get_active_lease` 不认 `destroy_failed`——用户开不出新环境。
    用心跳拖住重试，等于让一台拆不掉的机器一直占着该用户唯一的容量位，直到用户关掉页面为止。
    """
    reap.candidates = [_candidate("sbx_stuck", reason=DESTROY_ERROR, state=STATE_DESTROY_FAILED)]
    reap.heartbeats = {"sbx_stuck"}

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.skipped_heartbeat == 0
    assert summary.destroyed == 1
    assert reap.provider.destroyed == ["fake-1"]


async def test_reset_can_claim_a_destroy_failed_lease(monkeypatch):
    """reset 必须能选中 `destroy_failed`（以及卡住的 `destroying`）：它不在 LIVE_STATES 里，
    但机器一定还在跑。只看 LIVE_STATES 会让 reset 回「无需重置」，用户既删不掉也建不出新的。
    """
    user_id = uuid.uuid4()
    session = _RecordingSession(
        scalar_rows=[_destroy_failed_row(user_id)],
        execute_rows=[_claim_row("sbx_stuck")],
    )
    monkeypatch.setattr(lease_service, "async_session_maker", _SessionMaker(session))

    lease, won = await lease_service.claim_for_reset(user_id=user_id)

    assert lease is not None
    assert lease.id == "sbx_stuck"
    assert won is True
    candidates_sql = _sql(session.statements[0])
    assert "'destroy_failed'" in candidates_sql
    # 卡住的 `destroying` 也属于「机器可能还在」，同样要能被重新抢进销毁流程。
    assert "'destroying'" in candidates_sql
    # 抢到之后就是那条把状态改成 destroying 的 UPDATE。
    assert "'destroying'" in _sql(session.statements[1])


async def test_capacity_message_says_the_last_destroy_failed():
    """只因 `destroy_failed` 占满容量时，文案必须说清「正在重试销毁」。

    笼统的「资源已满」暗示「等别人用完就好」，而这里的占用者不会自己消失（`get_active_lease`
    不认 `destroy_failed`，回收循环又要等心跳过期）。用户照着那句话只能反复重试一个永远不会
    成功的请求。
    """
    session = _RecordingSession(counts=[settings.sandbox_max_per_user, 1])

    with pytest.raises(SandboxCapacityError) as excinfo:
        await lease_repo._reject_if_at_capacity(cast(Any, session), uuid.uuid4())  # noqa: SLF001

    message = str(excinfo.value)
    assert message == lease_repo.CAPACITY_DESTROY_RETRYING_MESSAGE
    assert "资源已满" not in message
    assert "重置" in message, "文案要给出用户真正能做的动作"
    # 多出来的那一次查询就是为了区分——它只在已经判定超限之后才发。
    assert "'destroy_failed'" in _sql(session.statements[1])


async def test_capacity_message_stays_generic_when_nothing_is_stuck():
    """容量真的被「另一台正常机器」占满时，仍然说原来那句：别把所有超限都归因成销毁失败。"""
    session = _RecordingSession(counts=[settings.sandbox_max_per_user, 0])

    with pytest.raises(SandboxCapacityError) as excinfo:
        await lease_repo._reject_if_at_capacity(cast(Any, session), uuid.uuid4())  # noqa: SLF001

    assert "每个用户最多同时保留" in str(excinfo.value)
    assert "资源已满" not in str(excinfo.value)


# ---------------------------------------------------------------------
# 3b. 机器被外部删掉：租约落成 destroyed（不占容量、不再被复用）
# ---------------------------------------------------------------------
async def test_mark_vanished_terminates_a_live_lease():
    """provider 说机器不存在时，租约必须当场终结，而且只能终结**活动**的那几种状态。

    `destroying` / `destroy_failed` 各有自己的重试路径（`mark_destroying` 允许重抢、回收循环会把
    它们放进候选），在这里顺手改掉它们会打断那条路径。
    """
    session = _RecordingSession(counts=[1])

    changed = await lease_repo.mark_vanished(cast(Any, session), "sbx_gone")  # noqa: SLF001

    assert changed is True
    assert session.commits == 1, "状态迁移必须立刻提交，否则下一次 exec 还读到 ready 的旧行"
    sql = _sql(session.statements[0])
    for state in LIVE_STATES:
        assert f"'{state}'" in sql
    assert "'destroyed'" in sql
    # 原因单独记 `vanished`：运维才分得清「机器自己没了」与「我们拆掉了」。
    assert f"'{DESTROY_VANISHED}'" in sql
    assert "destroyed_at" in sql


async def test_mark_vanished_reports_when_another_actor_already_moved_the_lease():
    """条件 UPDATE 没改到行（回收循环已经先动手）就返回 False，不假装自己改了。"""
    session = _RecordingSession(counts=[None])

    assert await lease_repo.mark_vanished(cast(Any, session), "sbx_gone") is False  # noqa: SLF001


def test_vanished_lease_frees_both_the_unique_slot_and_the_capacity_slot():
    """终态必须是 `destroyed`：它既不在 `LIVE_STATES`（不再被 `get_active_lease` 复用），
    也不在 `OPEN_STATES`（不占该用户唯一的容量位）。

    落 `destroy_failed` 的话（`OPEN_STATES` 里），`sandbox_max_per_user` 默认 1 会让下一次 exec
    拿到「资源已满」，用户照样重建不出机器——正是要修的那个死循环。
    """
    assert STATE_DESTROYED not in LIVE_STATES
    assert STATE_DESTROYED not in OPEN_STATES
    assert STATE_DESTROY_FAILED in OPEN_STATES


# ---------------------------------------------------------------------
# 3c. 命令历史只读查询：归属只能靠联表，分页与总数共用同一用户条件
# ---------------------------------------------------------------------
async def test_list_commands_for_user_joins_on_lease_owner_and_paginates():
    """`sandbox_command` 没有 `user_id` 列：只过滤命令表会把别人的审计行一起返回。

    因此列表页与总数都必须联表 `sandbox_lease.user_id == 当前用户`，按
    `created_at DESC, id DESC` 倒序，并把 limit/offset 真正写进 SQL。
    """
    user_id = uuid.uuid4()
    created = datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)
    row = SandboxCommand(
        id=42,
        lease_id="sbx_mine",
        seq=3,
        command="ls -la",
        exit_code=1,
        duration_ms=1234,
        output_bytes=99,
        output_head="total 0",
        truncated=True,
        created_at=created,
    )
    session = _RecordingSession(counts=[7], rows=[row])  # type: ignore[arg-type]

    commands, total = await lease_repo.list_commands_for_user(cast(Any, session), user_id=user_id, limit=2, offset=5)

    assert total == 7
    assert len(commands) == 1
    entry = commands[0]
    assert (entry.seq, entry.command, entry.exit_code) == (3, "ls -la", 1)
    assert (entry.duration_ms, entry.output_bytes, entry.output_head) == (1234, 99, "total 0")
    assert entry.truncated is True
    assert entry.created_at == created

    count_sql, page_sql = (_sql(statement) for statement in session.statements[:2])
    for sql in (count_sql, page_sql):
        assert "sandbox_lease" in sql, "归属条件必须联表到租约，不能假设命令表带 user_id"
        assert "user_id" in sql
        assert str(user_id) in sql
    assert "sandbox_command.lease_id = sandbox_lease.id" in page_sql
    assert "created_at DESC" in page_sql
    assert "sandbox_command.id DESC" in page_sql
    assert "LIMIT 2" in page_sql
    assert "OFFSET 5" in page_sql


# ---------------------------------------------------------------------
# 4. 回收权租约：两个启动点（main.py 与 lifespan）不会各扫一遍
# ---------------------------------------------------------------------
class _LeaseRedis:
    """只实现租约用到的三个命令；语义按 Redis（`SET NX EX` / `GET` / `EXPIRE`）。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.values


class _BrokenRedis:
    async def set(self, *args: object, **kwargs: object) -> bool:
        raise ConnectionError("redis down")


async def test_reaper_lease_is_exclusive_and_renewable(monkeypatch):
    """同一时刻只有一个进程回收；持有者续期后仍然是它。"""
    redis = _LeaseRedis()
    monkeypatch.setattr(reaper, "get_redis", lambda: redis)

    assert await reaper._acquire_reaper_lease("a") is True
    assert await reaper._acquire_reaper_lease("b") is False, "第二个进程不该同时回收"
    assert await reaper._acquire_reaper_lease("a") is True

    assert redis.values[f"{settings.redis_key_prefix}:{reaper.REAPER_LEASE_KEY_SUFFIX}"] == "a"


class _BytesRedis(_LeaseRedis):
    """真 Redis 的形状：`decode_responses=False`，GET 返回 bytes。"""

    async def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        return None if value is None else value.encode()


async def test_reaper_lease_renews_when_redis_returns_bytes(monkeypatch):
    """续期比较必须解 bytes：否则持有者每轮都认不出自己，回收周期变成 TTL 的 3 倍。"""
    redis = _BytesRedis()
    monkeypatch.setattr(reaper, "get_redis", lambda: redis)

    assert await reaper._acquire_reaper_lease("a") is True
    assert await reaper._acquire_reaper_lease("a") is True


async def test_reaper_still_runs_when_redis_is_down(monkeypatch):
    """Redis 不可用时宁可重复扫，也不能停手：停手等于机器永远占着配额。"""
    monkeypatch.setattr(reaper, "get_redis", lambda: _BrokenRedis())

    assert await reaper._acquire_reaper_lease("a") is True


# ---------------------------------------------------------------------
# 5. 产物导出：清单先落盘，归档超预算时它就是产物
# ---------------------------------------------------------------------
class _ArtifactProvider:
    """只回答导出链路的四条命令；`get_file` 按契约在超过 `max_bytes` 时抛 `SandboxError`。"""

    name = "fake"

    def __init__(self, *, workspace_bytes: int, archive_bytes: int, read_error: bool = False) -> None:
        self.workspace_bytes = workspace_bytes
        self.archive_bytes = archive_bytes
        self.read_error = read_error
        self.get_file_calls = 0
        self.archive_paths: list[str] = []
        self.removed_paths: list[str] = []

    async def exec(self, ref: str, command: str, *, timeout_s: int = 120, workdir=None, owner_tag=None):  # noqa: ANN001, ANN201, ARG002
        if command.startswith("du -sb"):
            return ExecResult(exit_code=0, stdout=f"{self.workspace_bytes}\n", stderr="", duration_ms=1)
        if command.startswith("find"):
            return ExecResult(exit_code=0, stdout="12\tnotes.txt\n", stderr="", duration_ms=1)
        if command.startswith("tar czf "):
            self.archive_paths.append(command.split("tar czf ", 1)[1].split(" -C ", 1)[0])
            return ExecResult(exit_code=0, stdout=f"{self.archive_bytes}\n", stderr="", duration_ms=1)
        if command.startswith("rm -f "):
            self.removed_paths.append(command.split("rm -f ", 1)[1].strip())
            return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1)
        raise AssertionError(f"未预期的命令：{command}")

    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag=None) -> bytes:  # noqa: ANN001, ARG002
        self.get_file_calls += 1
        if self.read_error or self.archive_bytes > max_bytes:
            raise SandboxError("文件过大或读取失败")
        return b"x" * self.archive_bytes


class _RecordingArtifactStore:
    """只记上传顺序与内容：导出链路的取舍就体现在「哪个键先落盘、失败后还剩什么」。"""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.payloads: dict[str, bytes] = {}

    async def put_file(self, key: str, path: str, content_type: str) -> None:  # noqa: ARG002
        self.keys.append(key)
        self.payloads[key] = Path(path).read_bytes()


def _names(keys: list[str]) -> list[str]:
    return [key.rsplit("/", 1)[-1] for key in keys]


async def test_export_writes_the_manifest_before_the_archive(monkeypatch):
    """清单先落盘：归档读不回来时它就是这次导出的产物，不能跟大文件一起被放弃。"""
    store = _RecordingArtifactStore()
    provider = _ArtifactProvider(workspace_bytes=500, archive_bytes=100)
    monkeypatch.setattr(artifacts, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "sandbox_artifact_max_bytes", 1000)

    key = await artifacts.export_workspace(provider, _lease("sbx_export"), workdir="/w")

    assert _names(store.keys) == ["manifest.txt", "workspace.tar.gz"]
    assert key is not None and key.endswith("workspace.tar.gz")
    assert b"notes.txt" in store.payloads[store.keys[0]]


async def test_export_falls_back_to_the_manifest_when_the_archive_exceeds_the_budget(monkeypatch):
    """归档超出读回预算时不能返回 None：清单已经写了，它就是唯一能交给用户的东西。"""
    store = _RecordingArtifactStore()
    provider = _ArtifactProvider(workspace_bytes=500, archive_bytes=2000)
    monkeypatch.setattr(artifacts, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "sandbox_artifact_max_bytes", 1000)

    key = await artifacts.export_workspace(provider, _lease("sbx_export"), workdir="/w")

    assert provider.get_file_calls == 0, "超预算的归档不该再读进内存"
    assert _names(store.keys) == ["manifest.txt"]
    assert key is not None and key.endswith("manifest.txt")


async def test_export_keeps_the_manifest_when_the_archive_cannot_be_read(monkeypatch):
    """归档读失败（SDK 异常 / 机器刚好被回收）同样退回清单，而不是让整次导出变成「没有产物」。"""
    store = _RecordingArtifactStore()
    provider = _ArtifactProvider(workspace_bytes=500, archive_bytes=100, read_error=True)
    monkeypatch.setattr(artifacts, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "sandbox_artifact_max_bytes", 1000)

    key = await artifacts.export_workspace(provider, _lease("sbx_export"), workdir="/w")

    assert provider.get_file_calls == 1
    assert _names(store.keys) == ["manifest.txt"]
    assert key is not None and key.endswith("manifest.txt")


async def test_workspace_over_the_limit_exports_only_the_manifest(monkeypatch):
    """体积量超限时只导清单，且清单头要说清「为什么只有清单」。"""
    store = _RecordingArtifactStore()
    provider = _ArtifactProvider(workspace_bytes=5000, archive_bytes=100)
    monkeypatch.setattr(artifacts, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "sandbox_artifact_max_bytes", 1000)

    key = await artifacts.export_workspace(provider, _lease("sbx_export"), workdir="/w")

    assert _names(store.keys) == ["manifest.txt"]
    assert key is not None and key.endswith("manifest.txt")
    assert "超过导出上限" in store.payloads[store.keys[0]].decode()


class _OverlappingArtifactProvider(_ArtifactProvider):
    """两个导出都到 tar 这一步之后才放行：确保两次导出的归档生命周期真的重叠。"""

    def __init__(self) -> None:
        super().__init__(workspace_bytes=500, archive_bytes=100)
        self._arrived = 0
        self._both_at_tar = asyncio.Event()

    async def exec(self, ref: str, command: str, *, timeout_s: int = 120, workdir=None, owner_tag=None):  # noqa: ANN001, ANN201, ARG002
        if command.startswith("tar czf "):
            self._arrived += 1
            if self._arrived == 2:
                self._both_at_tar.set()
            await asyncio.wait_for(self._both_at_tar.wait(), timeout=5)
        return await super().exec(ref, command, timeout_s=timeout_s, workdir=workdir, owner_tag=owner_tag)


async def test_concurrent_exports_use_distinct_archive_paths(monkeypatch):
    """同一个租约上的两次并发导出必须各用各的归档路径，并在读回后把临时文件删掉。

    导出是幂等的、没有锁：`export-now` 连点两次，或它与回收导出重叠时会真的并发。
    共用一个固定 `/tmp/bennett-workspace.tar.gz` 会让两个 tar 流交错，后写的覆盖先写的，
    随后 get_file 读回坏档仍上传成功（200）。路径必须带每次调用的 uuid。
    """
    store = _RecordingArtifactStore()
    provider = _OverlappingArtifactProvider()
    lease = _lease("sbx_export")
    monkeypatch.setattr(artifacts, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "sandbox_artifact_max_bytes", 1000)

    first, second = await asyncio.gather(
        artifacts.export_workspace(provider, lease, workdir="/w"),
        artifacts.export_workspace(provider, lease, workdir="/w"),
    )

    assert first is not None and second is not None
    assert len(provider.archive_paths) == 2
    assert provider.archive_paths[0] != provider.archive_paths[1], "并发导出共用归档路径会互相写坏"
    assert set(provider.removed_paths) == set(provider.archive_paths), "每次导出的临时归档都要在读回后清理"


# ---------------------------------------------------------------------
# 6. 空闲阈值必须盖过单条命令的上限
# ---------------------------------------------------------------------
def test_sandbox_idle_floor_covers_the_longest_command():
    """`last_activity` 只在命令结束时刷新：阈值比命令上限短时，跑着的命令会被回收循环拆掉机器。"""
    floor = SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS + SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS

    with pytest.raises(ValidationError, match="SANDBOX_IDLE_SECONDS"):
        Settings(sandbox_idle_seconds=floor - 1, _env_file=None)
    assert Settings(sandbox_idle_seconds=floor, _env_file=None).sandbox_idle_seconds == floor


def test_sandbox_idle_floor_constants_match_their_sources():
    """settings 里的复写值必须与 provider 契约、回收间隔一致（settings 反向 import 会成环）。"""
    assert SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS == MAX_EXEC_TIMEOUT_S
    assert SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS == reaper.REAP_INTERVAL_SECONDS


# ---------------------------------------------------------------------
# 7. 产物键先落库、销毁/导出有客户端总预算
# ---------------------------------------------------------------------
async def test_artifact_uri_is_persisted_before_destroy_failure(reap: ReapHarness):
    """导出成功但 destroy 报错：键必须先落库，否则重试会把它写成 None。"""
    reap.candidates = [_candidate("sbx_art", reason=DESTROY_IDLE)]
    reap.export_results["sbx_art"] = "artifacts/u/x.tar.gz"
    reap.provider.destroy_error = SandboxError("destroy failed")

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.failed == 1
    assert reap.artifacts == [("sbx_art", "artifacts/u/x.tar.gz")]


async def test_persisted_artifact_survives_a_retry_after_the_machine_is_gone(reap: ReapHarness):
    """重试时机器已不存在、导出返回 None，终态仍要沿用上一轮落库的键。"""
    lease = replace(_lease("sbx_art2"), artifact_uri="artifacts/u/x.tar.gz")
    reap.candidates = [DestroyCandidate(lease=lease, reason=DESTROY_ERROR)]

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.destroyed == 1
    assert reap.destroyed == [("sbx_art2", DESTROY_ERROR, "artifacts/u/x.tar.gz")]


async def test_finish_reset_preserves_an_existing_artifact_key(lease_db):
    """reset 收尾调用 `mark_destroyed(artifact_uri=None)` 不能把已导出的键抹掉。

    `export-now` 在活租约上落了键，随后 reset（或 destroy_failed 带键的重试）走到这里：
    旧实现无条件 `artifact_uri=None` 覆盖，桶里还有文件却再也签不出下载链接。
    """
    user_id = uuid.uuid4()
    async with lease_db() as session:
        session.add(
            SandboxLease(
                id="sbx_keep_art",
                user_id=user_id,
                session_id="sess_keep",
                provider="fake",
                provider_ref="fake-1",
                template="tpl",
                template_version="1",
                state=STATE_DESTROYING,
                artifact_uri="artifacts/u/kept.tar.gz",
                hard_expires_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    await lease_service.finish_reset("sbx_keep_art")

    async with lease_db() as session:
        row = await session.get(SandboxLease, "sbx_keep_art")
    assert row is not None
    assert row.state == STATE_DESTROYED
    assert row.artifact_uri == "artifacts/u/kept.tar.gz"


async def test_destroy_timeout_marks_failed_and_the_loop_continues(reap: ReapHarness, monkeypatch):
    """卡死的 exec/destroy 不能把整轮回收拖住：超时落 destroy_failed，下一台继续。"""
    monkeypatch.setattr(reaper, "REAP_OPERATION_TIMEOUT_SECONDS", 0.01)
    reap.candidates = [
        _candidate("sbx_slow_a", reason=DESTROY_IDLE),
        _candidate("sbx_slow_b", reason=DESTROY_IDLE),
    ]
    reap.provider.destroy_delay = 0.05

    summary = await reaper.reap_once(provider=reap.provider)

    assert summary.failed == 2
    assert [error for _lease_id, error in reap.failed_marks] == ["销毁超时", "销毁超时"]


async def test_find_destroyable_excludes_runs_in_flight_when_enabled(monkeypatch):
    """二期 §5.3 形状锁（开关开）：候选查询带 NOT EXISTS 子查询，谓词 = 在途状态集（与部分唯一
    索引逐字对齐）+ `deadline_at > now`。排除在查询层而非 reaper 循环逐条过滤——关在这里、
    任何候选原因（idle/hard_ttl/destroying 重试）都进不了候选集，reaper 不需要再判一遍。"""
    monkeypatch.setattr(settings, "chat_background_runs_enabled", True)
    session = _RecordingSession()

    await lease_repo.find_destroyable(session)  # type: ignore[arg-type]

    sql = _sql(session.statements[-1])
    # SQLAlchemy 把 ~exists() 编成 `NOT (EXISTS (...))`，语义即 NOT EXISTS 子查询；
    # 断言归一化后的形状（NOT + EXISTS + chat_run 同现），别被括号拼写绊住。
    assert "NOT (EXISTS" in sql
    assert "chat_run" in sql
    for state in ("queued", "running", "waiting_approval", "paused"):
        assert f"'{state}'" in sql
    assert "deadline_at" in sql


async def test_find_destroyable_query_unchanged_when_switch_off(monkeypatch):
    """开关关：排除条件整体不进查询，候选 SQL 与灰度前同形（无 chat_run、无 NOT EXISTS）——
    灰度回滚只关开关即可，回收路径没有半套新语义残留。"""
    monkeypatch.setattr(settings, "chat_background_runs_enabled", False)
    session = _RecordingSession()

    await lease_repo.find_destroyable(session)  # type: ignore[arg-type]

    sql = _sql(session.statements[-1])
    assert "chat_run" not in sql
    assert "EXISTS" not in sql
