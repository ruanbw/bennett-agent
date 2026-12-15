"""用量账本：落库映射、best-effort 契约、月份窗口、汇总整形与两个端点。

零基础设施：不连真库。落库与汇总用假 session（捕获插入行 / 按序回放结果行），
SQL 本身（真库上的求和与分组）留给 `tests/test_db_integration.py` 的真库路径；
这里锁的是「字段映射对不对、失败吞不吞、窗口算不算对、响应形状对不对」——
这几条恰恰是假 session 能判定、且改错了没有运行期症状的部分。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, cast

import httpx
import pytest
from fastapi import HTTPException

from app import server
from app.api import admin as admin_api
from app.api import chat as chat_api
from app.api import usage as usage_api
from app.db import UsageLedger
from app.schemas.chat import ChatMessage, ChatRequest
from app.services import chat_service, usage_ledger
from app.services.auth import current_admin
from app.services.usage import TurnUsage
from app.services.usage_ledger import (
    ModelUsage,
    TokenTotals,
    UserMonthSummary,
    UserUsage,
    get_month_spend,
    month_range,
    record_turn_usage,
    summarize_admin_month,
    summarize_user_month,
)
from tests.test_admin_users import make_user
from tests.test_chat_service import (
    _FakeAgent,
    _FakeRunResult,
    _FakeStream,
    _response,
    _result_event,
    _stream_snapshot,
)
from tests.test_server import _iter_effective_routes


def _turn_usage() -> TurnUsage:
    """两步轮次：billed（2400）与 context（1400）必须分得开，映射才测得出来。"""
    return TurnUsage(context_tokens=1_400, billed_prompt_tokens=2_400, output_tokens=50, cache_read_tokens=896)


# ---------------------------------------------------------------------
# 落库（record_turn_usage）
# ---------------------------------------------------------------------
class _CaptureSession:
    """只实现 record_turn_usage 用到的 add/commit，捕获插入行。"""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.added: list[UsageLedger] = []
        self.commits = 0
        self._fail_commit = fail_commit

    def add(self, row: UsageLedger) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        if self._fail_commit:
            raise RuntimeError("db down")
        self.commits += 1


class _SessionContext:
    def __init__(self, session: _CaptureSession) -> None:
        self._session = session

    async def __aenter__(self) -> _CaptureSession:
        return self._session

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _factory_for(session: _CaptureSession):
    return lambda: _SessionContext(session)


async def test_record_turn_usage_maps_billed_prompt_and_transmits_identity():
    """字段映射：prompt_tokens 是计费口径 billed（2400）不是上下文长度（1400），
    model 是 answered_by 的路由键，user/conversation 透传；独立 session 恰好 commit 一次。
    """
    session = _CaptureSession()
    user_id = uuid.uuid4()

    await record_turn_usage(
        user_id,
        "sess_ledger-1",
        "openai/gpt-4o-mini",
        _turn_usage(),
        session_factory=_factory_for(session),
    )

    assert session.commits == 1
    assert len(session.added) == 1
    row = session.added[0]
    assert row.user_id == user_id
    assert row.conversation_id == "sess_ledger-1"
    assert row.model == "openai/gpt-4o-mini"
    assert row.prompt_tokens == 2_400  # billed，不是 context_tokens
    assert row.completion_tokens == 50
    assert row.cache_read_tokens == 896
    assert row.context_tokens == 1_400


async def test_record_turn_usage_allows_missing_conversation():
    """客户端没带 session_id 时照样落账，只是 conversation_id 为空。"""
    session = _CaptureSession()

    await record_turn_usage(uuid.uuid4(), None, "openai/gpt-4o", _turn_usage(), session_factory=_factory_for(session))

    assert len(session.added) == 1
    assert session.added[0].conversation_id is None


async def test_record_turn_usage_swallows_commit_failure():
    """best-effort 契约：commit 抛错只记日志，绝不外抛——已完成的轮次不能因此失败。"""
    session = _CaptureSession(fail_commit=True)

    # 不抛即通过；若外抛，这里直接失败。
    await record_turn_usage(
        uuid.uuid4(), "sess_x", "openai/gpt-4o", _turn_usage(), session_factory=_factory_for(session)
    )

    assert len(session.added) == 1  # 试过插入（失败点在 commit）


async def test_record_turn_usage_swallows_session_open_failure():
    """连 session 都开不出来（库不可达）同样吞掉：失败点不在 commit 也不能外抛。"""

    def boom_factory():
        raise RuntimeError("connection refused")

    await record_turn_usage(uuid.uuid4(), None, "openai/gpt-4o", _turn_usage(), session_factory=boom_factory)


async def test_record_turn_usage_without_user_skips_without_opening_session():
    """无登录身份直接跳过、连 session 都不开：没有用户可归因时不编假用户。"""

    def must_not_open():
        raise AssertionError("不应为无身份轮次开 session")

    await record_turn_usage(None, "sess_x", "openai/gpt-4o", _turn_usage(), session_factory=must_not_open)


async def test_record_turn_usage_does_not_swallow_cancellation():
    """取消是例外：客户端断开/停机时的 CancelledError 必须原样上抛，吞掉会破坏取消语义。"""
    session = _CaptureSession()
    session.commit = _cancel  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await record_turn_usage(
            uuid.uuid4(), None, "openai/gpt-4o", _turn_usage(), session_factory=_factory_for(session)
        )


async def _cancel() -> None:
    raise asyncio.CancelledError


# ---------------------------------------------------------------------
# 月份窗口（month_range）
# ---------------------------------------------------------------------
def test_month_range_spans_one_calendar_month_in_utc():
    start, end, label = month_range("2026-02")

    assert (start, end, label) == (
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        "2026-02",
    )
    # 二月只有 28 天（2026 非闰年）也靠半开区间自然成立，不靠天数计算。


def test_month_range_december_rolls_into_next_year():
    start, end, label = month_range("2026-12")

    assert start == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert end == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert label == "2026-12"


def test_month_range_defaults_to_current_month_utc():
    start, end, label = month_range(None, now=datetime(2026, 7, 19, 23, 59, tzinfo=timezone.utc))

    assert (start, end, label) == (
        datetime(2026, 7, 1, tzinfo=timezone.utc),
        datetime(2026, 8, 1, tzinfo=timezone.utc),
        "2026-07",
    )


@pytest.mark.parametrize("bad", ["2026-13", "2026-00", "2026/01", "26-01", "2026-1", "", "abcd-ef", "0000-01"])
def test_month_range_rejects_malformed_months(bad):
    with pytest.raises(ValueError, match="YYYY-MM"):
        month_range(bad)


# ---------------------------------------------------------------------
# 汇总查询整形（summarize_*，假 session 按序回放 execute 结果）
# ---------------------------------------------------------------------
class _FakeResult:
    def __init__(self, *, one=None, rows=()):  # noqa: ANN001
        self._one = one
        self._rows = list(rows)

    def one(self):  # noqa: ANN201
        return self._one

    def all(self):  # noqa: ANN201
        return list(self._rows)


class _FakeSummarySession:
    """按调用顺序回放结果行，并记录每条语句（断言条数与过滤形状用）。"""

    def __init__(self, results: list[_FakeResult]) -> None:
        self._results = list(results)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _FakeResult:
        self.statements.append(statement)
        return self._results.pop(0)


async def test_summarize_user_month_shapes_totals_and_by_model():
    user_id = uuid.uuid4()
    session = _FakeSummarySession(
        [
            _FakeResult(one=(2_400, 50, 896, 2)),
            _FakeResult(
                rows=[
                    ("openai/gpt-4o", 2_400, 50, 896, 2),
                    ("openai/gpt-4o-mini", None, None, None, 0),  # 空组整形为 0，不许 None 漏到响应
                ]
            ),
        ]
    )

    summary = await summarize_user_month(
        cast(Any, session),
        user_id,
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 1, tzinfo=timezone.utc),
    )

    assert summary.totals == TokenTotals(prompt_tokens=2_400, completion_tokens=50, cache_read_tokens=896, turns=2)
    assert summary.by_model[0] == ModelUsage(
        model="openai/gpt-4o", prompt_tokens=2_400, completion_tokens=50, cache_read_tokens=896, turns=2
    )
    assert summary.by_model[1].prompt_tokens == 0 and summary.by_model[1].turns == 0
    assert len(session.statements) == 2
    # 两条语句都要带 user_id 与窗口过滤：漏了 user_id 会把别人的用量算给本人。
    for statement in session.statements:
        sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower()
        assert "usage_ledger" in sql
        assert "user_id" in sql, sql


async def test_get_month_spend_sums_prompt_and_completion_for_the_user_in_window():
    """预算判据的查询形状：单条语句、只算本人 `[start, end)` 窗口内的 prompt+completion。

    漏 user_id 会把别人的用量算给本人（误拦）；把 cache_read（prompt 子集）加进来是双计，
    把 context_tokens（单轮快照）求和是拿快照冒充增量——三条都要锁在 SQL 文本上，
    因为假 session 回放的数值本身证明不了「SQL 算的是哪几列」。
    """
    user_id = uuid.uuid4()
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    end = datetime(2026, 3, 1, tzinfo=timezone.utc)
    session = _FakeSummarySession([_FakeResult(one=(2_450,))])

    spend = await get_month_spend(cast(Any, session), user_id, start, end)

    assert spend == 2_450
    assert len(session.statements) == 1
    statement = session.statements[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower()
    assert "usage_ledger" in sql
    assert "prompt_tokens" in sql and "completion_tokens" in sql
    assert "cache_read" not in sql, sql  # prompt 的子集，不重复计
    assert "context_tokens" not in sql, sql  # 单轮快照，不可累加
    params = statement.compile().params
    assert user_id in params.values()
    assert start in params.values() and end in params.values()


async def test_get_month_spend_returns_zero_when_month_has_no_rows():
    """空月份整形为 0：SQL 侧是 coalesce 兜 SUM 的 NULL，整形层再兜一道 None。"""
    session = _FakeSummarySession([_FakeResult(one=(None,))])

    spend = await get_month_spend(
        cast(Any, session),
        uuid.uuid4(),
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 1, tzinfo=timezone.utc),
    )

    assert spend == 0


async def test_summarize_admin_month_shapes_by_model_and_by_user():
    user_id = uuid.uuid4()
    session = _FakeSummarySession(
        [
            _FakeResult(one=(10_000, 300, 1_000, 4)),
            _FakeResult(rows=[("openai/gpt-4o", 10_000, 300, 1_000, 4)]),
            _FakeResult(rows=[(user_id, 6_000, 200, 700, 3), (uuid.uuid4(), 4_000, 100, 300, 1)]),
        ]
    )

    summary = await summarize_admin_month(
        cast(Any, session),
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 1, tzinfo=timezone.utc),
    )

    assert summary.totals == TokenTotals(prompt_tokens=10_000, completion_tokens=300, cache_read_tokens=1_000, turns=4)
    assert summary.by_model[0].model == "openai/gpt-4o"
    assert summary.by_user[0] == UserUsage(
        user_id=user_id, prompt_tokens=6_000, completion_tokens=200, cache_read_tokens=700, turns=3
    )
    assert len(session.statements) == 3


# ---------------------------------------------------------------------
# 用户端点 GET /api/usage/me：直接调用路由函数（服务层打桩）
# ---------------------------------------------------------------------
def _stub_user_summary(monkeypatch):
    calls: list[dict[str, Any]] = []

    async def fake_summarize(session, user_id, start, end):  # noqa: ANN001, ANN202
        calls.append({"user_id": user_id, "start": start, "end": end})
        return UserMonthSummary(
            totals=TokenTotals(prompt_tokens=2_400, completion_tokens=50, cache_read_tokens=896, turns=2),
            by_model=[
                ModelUsage(
                    model="openai/gpt-4o", prompt_tokens=2_400, completion_tokens=50, cache_read_tokens=896, turns=2
                )
            ],
        )

    monkeypatch.setattr(usage_api.usage_ledger, "summarize_user_month", fake_summarize)
    return calls


async def test_my_usage_returns_totals_by_model_and_month_window(monkeypatch):
    calls = _stub_user_summary(monkeypatch)
    user = make_user("user")

    response = await usage_api.my_usage(month="2026-02", user=user, session=cast(Any, object()))

    assert response.month == "2026-02"
    assert (response.prompt_tokens, response.completion_tokens, response.cache_read_tokens, response.turns) == (
        2_400,
        50,
        896,
        2,
    )
    assert response.by_model[0].model == "openai/gpt-4o"
    assert calls == [
        {
            "user_id": user.id,
            "start": datetime(2026, 2, 1, tzinfo=timezone.utc),
            "end": datetime(2026, 3, 1, tzinfo=timezone.utc),
        }
    ]


async def test_my_usage_rejects_malformed_month_before_querying(monkeypatch):
    calls = _stub_user_summary(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await usage_api.my_usage(month="2026-13", user=make_user("user"), session=cast(Any, object()))

    assert exc.value.status_code == 422
    assert calls == []


async def test_my_usage_defaults_to_current_month(monkeypatch):
    calls = _stub_user_summary(monkeypatch)

    response = await usage_api.my_usage(month=None, user=make_user("user"), session=cast(Any, object()))

    now = datetime.now(timezone.utc)
    assert response.month == f"{now.year:04d}-{now.month:02d}"
    assert calls[0]["start"] == datetime(now.year, now.month, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------
# 管理端点 GET /api/admin/usage/summary：服务打桩 + 权限依赖锁
# ---------------------------------------------------------------------
async def test_admin_usage_summary_returns_totals_by_model_and_by_user(monkeypatch):
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    calls: list[tuple[Any, Any]] = []

    async def fake_summarize(session, start, end):  # noqa: ANN001, ANN202
        calls.append((start, end))
        return usage_ledger.AdminMonthSummary(
            totals=TokenTotals(prompt_tokens=10_000, completion_tokens=300, cache_read_tokens=1_000, turns=4),
            by_model=[
                ModelUsage(
                    model="openai/gpt-4o", prompt_tokens=10_000, completion_tokens=300, cache_read_tokens=1_000, turns=4
                )
            ],
            by_user=[
                UserUsage(user_id=owner_a, prompt_tokens=6_000, completion_tokens=200, cache_read_tokens=700, turns=3),
                UserUsage(user_id=owner_b, prompt_tokens=4_000, completion_tokens=100, cache_read_tokens=300, turns=1),
            ],
        )

    monkeypatch.setattr(admin_api.usage_ledger, "summarize_admin_month", fake_summarize)

    response = await admin_api.usage_summary(month="2026-12", session=cast(Any, object()))

    assert response.month == "2026-12"
    assert response.prompt_tokens == 10_000
    assert response.by_model[0].model == "openai/gpt-4o"
    assert [item.user_id for item in response.by_user] == [owner_a, owner_b]
    assert calls == [(datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))]


async def test_admin_usage_summary_rejects_malformed_month(monkeypatch):
    async def must_not_run(*_args: Any) -> Any:
        raise AssertionError("月份非法时不应查库")

    monkeypatch.setattr(admin_api.usage_ledger, "summarize_admin_month", must_not_run)

    with pytest.raises(HTTPException) as exc:
        await admin_api.usage_summary(month="2026/02", session=cast(Any, object()))

    assert exc.value.status_code == 422


async def test_current_admin_rejects_regular_users():
    """管理端点的权限判据本身：普通用户 403、admin 放行（路由侧再由装配锁住它被挂上）。"""
    with pytest.raises(HTTPException) as exc:
        await current_admin(user=make_user("user"))
    assert exc.value.status_code == 403

    admin = make_user("admin")
    assert await current_admin(user=admin) is admin


def _dependant_calls(dependant: Any) -> list[Any]:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_dependant_calls(dep))
    return calls


def test_usage_routes_carry_their_auth_dependencies():
    """两个端点的鉴权必须真的挂在路由上：删掉依赖时直接调用路由函数的用例仍全绿，
    只有这一层能发现「 summary 对所有登录用户开放」。
    """
    calls_by_path = {
        route.path: _dependant_calls(route.dependant)
        for route in _iter_effective_routes(server.app.routes)
        if getattr(route, "path", None) in {"/api/usage/me", "/api/admin/usage/summary"}
    }

    assert current_admin in calls_by_path["/api/admin/usage/summary"]
    assert current_admin not in calls_by_path["/api/usage/me"]  # 用户端只要求登录，不要求 admin
    from app.services.auth import current_active_user

    assert current_active_user in calls_by_path["/api/usage/me"]


async def test_usage_endpoints_require_login_anonymously():
    """匿名访问两条端点必须 401：依赖在参数校验之前解析，与其它 router 同一闸门。"""
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/api/usage/me", "/api/admin/usage/summary"):
            response = await client.get(path)
            assert response.status_code == 401, f"{path} 匿名访问返回 {response.status_code}"


# ---------------------------------------------------------------------
# 接线：chat 流在用量点位落账（与计数器并列、失败不影响轮次）
# ---------------------------------------------------------------------
async def _drive_usage_stream(monkeypatch, *, user_id, session_id):
    agent = _FakeAgent(
        [
            [
                _result_event(
                    _FakeRunResult(
                        [
                            _response(input_tokens=1_000, output_tokens=20),
                            _response(input_tokens=1_400, output_tokens=30),
                        ]
                    )
                )
            ]
        ]
    )
    monkeypatch.setattr(chat_service, "build_agent", lambda *_args, **_kwargs: agent)
    produced = []
    async for event in chat_service.stream_chat_events(
        _stream_snapshot(), [ChatMessage(role="user", content="你好")], user_id=user_id, session_id=session_id
    ):
        produced.append(event)
    return produced


async def test_chat_stream_records_ledger_row_with_user_session_and_answered_model(monkeypatch):
    """轮末用量点位要落账：user/session 透传、model 是 answered_by、prompt 是 billed 之和。"""
    captured: list[dict[str, Any]] = []

    async def fake_record(user_id, conversation_id, model, usage):  # noqa: ANN001, ANN202
        captured.append({"user_id": user_id, "conversation_id": conversation_id, "model": model, "usage": usage})

    monkeypatch.setattr(chat_service, "record_turn_usage", fake_record)
    user_id = uuid.uuid4()

    produced = await _drive_usage_stream(monkeypatch, user_id=user_id, session_id="sess_ledger-9")

    assert [event.type for event in produced] == ["usage", "done"]  # SSE 用量事件形状不变
    assert len(captured) == 1
    assert captured[0]["user_id"] == user_id
    assert captured[0]["conversation_id"] == "sess_ledger-9"
    assert captured[0]["model"] == "openai/gpt-4o"
    assert captured[0]["usage"].billed_prompt_tokens == 2_400
    assert captured[0]["usage"].output_tokens == 50


async def test_retry_attempts_usage_is_summed_into_the_turn_ledger(monkeypatch):
    """重试前的尝试也完整计费：账本 prompt_tokens 是两次尝试之和，不是最终一次。"""
    from pydantic_ai.exceptions import ModelHTTPError

    from app.services.metrics import metrics

    monkeypatch.setattr(chat_service, "_retry_backoff_seconds", lambda attempt: 0.0)
    captured: list[TurnUsage] = []

    async def fake_record(_user_id, _conversation_id, _model, usage):  # noqa: ANN001, ANN202
        captured.append(usage)

    monkeypatch.setattr(chat_service, "record_turn_usage", fake_record)
    agent = _FakeAgent(
        [
            [
                _result_event(_FakeRunResult([_response(input_tokens=1_000, output_tokens=20)])),
                ModelHTTPError(status_code=503, model_name="openai/gpt-4o"),
            ],
            [_result_event(_FakeRunResult([_response(input_tokens=1_400, output_tokens=30)]))],
        ]
    )
    monkeypatch.setattr(chat_service, "build_agent", lambda *_args, **_kwargs: agent)
    before_prompt = metrics.counter_value(chat_service.CHAT_PROMPT_TOKENS_TOTAL, model="openai/gpt-4o")

    produced = []
    async for event in chat_service.stream_chat_events(
        _stream_snapshot(),
        [ChatMessage(role="user", content="你好")],
        user_id=uuid.uuid4(),
        session_id="sess_ledger-retry",
    ):
        produced.append(event)

    assert agent.attempts == 2
    assert len(captured) == 1
    assert captured[0].billed_prompt_tokens == 2_400
    assert captured[0].output_tokens == 50
    assert captured[0].context_tokens == 1_400
    # 进程内计数器与账本取同一份合并后的 usage。
    assert metrics.counter_value(chat_service.CHAT_PROMPT_TOKENS_TOTAL, model="openai/gpt-4o") == before_prompt + 2_400
    usage_event = next(event for event in produced if event.type == "usage")
    assert usage_event.context_tokens == 1_400
    assert usage_event.output_tokens == 50


async def test_retry_attempt_usage_is_recovered_from_the_stream_without_a_result_event(monkeypatch):
    """中途失败没有终态结果时，从流上已完成的 ModelResponse 取该次尝试的用量。"""
    from pydantic_ai.exceptions import ModelHTTPError

    class _StreamWithUsage(_FakeStream):
        def __init__(self, script, messages):
            super().__init__(script)
            self._messages = messages

        def new_messages(self):
            return self._messages

    class _PartialUsageAgent:
        def __init__(self):
            self.attempts = 0

        def run_stream_events(self, *_args, **_kwargs):
            self.attempts += 1
            if self.attempts == 1:
                return _StreamWithUsage(
                    [ModelHTTPError(status_code=503, model_name="openai/gpt-4o")],
                    [_response(input_tokens=1_000, output_tokens=20)],
                )
            return _FakeStream([_result_event(_FakeRunResult([_response(input_tokens=1_400, output_tokens=30)]))])

    captured: list[TurnUsage] = []

    async def fake_record(_user_id, _conversation_id, _model, usage):  # noqa: ANN001, ANN202
        captured.append(usage)

    monkeypatch.setattr(chat_service, "record_turn_usage", fake_record)
    monkeypatch.setattr(chat_service, "_retry_backoff_seconds", lambda attempt: 0.0)
    agent = _PartialUsageAgent()
    monkeypatch.setattr(chat_service, "build_agent", lambda *_args, **_kwargs: agent)

    produced = []
    async for event in chat_service.stream_chat_events(
        _stream_snapshot(),
        [ChatMessage(role="user", content="你好")],
        user_id=uuid.uuid4(),
        session_id="sess_ledger-retry-stream",
    ):
        produced.append(event)

    assert agent.attempts == 2
    assert len(captured) == 1
    assert captured[0].billed_prompt_tokens == 2_400
    assert captured[0].output_tokens == 50
    assert captured[0].context_tokens == 1_400
    assert [event.type for event in produced] == ["usage", "done"]


async def test_ledger_write_failure_does_not_fail_the_completed_turn(monkeypatch):
    """真 record_turn_usage + 开不出的 session：用量事件与 done 照常下发，轮次不失败。"""

    def boom_factory():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(usage_ledger, "async_session_maker", boom_factory)

    produced = await _drive_usage_stream(monkeypatch, user_id=uuid.uuid4(), session_id="sess_ledger-9")

    assert [event.type for event in produced] == ["usage", "done"]


# ---------------------------------------------------------------------
# 月度预算拦截（app/api/chat.py:enforce_monthly_token_budget）
# ---------------------------------------------------------------------
def _stub_budget(monkeypatch, *, budget: int, spend: int):
    """把预算拦截的三个外部点换成桩：settings 值、session 工厂、已用量查询。"""
    from app.config import settings as app_settings

    calls: dict[str, Any] = {"factory": 0, "spend_args": []}

    class _BudgetSessionContext:
        async def __aenter__(self):  # noqa: ANN204
            return object()

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

    def factory():  # noqa: ANN202
        calls["factory"] += 1
        return _BudgetSessionContext()

    async def fake_spend(_session, user_id, start, end):  # noqa: ANN001, ANN202
        calls["spend_args"].append((user_id, start, end))
        return spend

    monkeypatch.setattr(app_settings, "usage_monthly_token_budget_per_user", budget)
    monkeypatch.setattr(chat_api, "async_session_maker", factory)
    monkeypatch.setattr(chat_api, "get_month_spend", fake_spend)
    return calls


async def test_budget_zero_short_circuits_without_opening_a_session(monkeypatch):
    """预算=0 默认放行且零开销：连 session 都不开，更不查账本。"""
    calls = _stub_budget(monkeypatch, budget=0, spend=10**12)

    # 不抛即通过；计数断言证明短路在开 session 之前。
    await chat_api.enforce_monthly_token_budget(make_user("user"))

    assert calls["factory"] == 0
    assert calls["spend_args"] == []


async def test_budget_at_limit_rejects_with_429_naming_the_budget(monkeypatch):
    """已用 == 预算即拒绝（`>=`）：429 且 detail 带上限数字（预算值进错误文案）。"""
    calls = _stub_budget(monkeypatch, budget=1_000, spend=1_000)

    with pytest.raises(HTTPException) as exc:
        await chat_api.enforce_monthly_token_budget(make_user("user"))

    assert exc.value.status_code == 429
    assert "1000" in str(exc.value.detail)
    assert "已达上限" in str(exc.value.detail)
    assert calls["factory"] == 1


async def test_budget_under_limit_allows_and_queries_the_current_month(monkeypatch):
    """未达上限放行，且查询窗口是当前自然月（UTC）、对象是本人。"""
    calls = _stub_budget(monkeypatch, budget=1_000, spend=999)
    user = make_user("user")
    start, end, _label = month_range(None)

    await chat_api.enforce_monthly_token_budget(user)

    assert calls["spend_args"] == [(user.id, start, end)]


async def test_budget_superadmin_is_exempt_without_querying(monkeypatch):
    """superadmin 超限仍放行（运营需要），且在查账本之前就豁免：不为豁免者多跑一次 SQL。"""
    calls = _stub_budget(monkeypatch, budget=1_000, spend=10**9)

    await chat_api.enforce_monthly_token_budget(make_user("superadmin"))

    assert calls["factory"] == 0
    assert calls["spend_args"] == []


async def test_chat_stream_over_budget_rejects_before_resolving_the_model(monkeypatch):
    """拦截点位：超限在解析模型之前拒绝，连一次模型解析都不做。

    只断言前置拒绝与 `resolve_request_model` 未被调用——若检查被挪到开流之后，
    这条会先撞上未桩的真实解析（或至少让 resolved 非空）。
    """
    _stub_budget(monkeypatch, budget=500, spend=500)
    resolved: list[Any] = []

    async def fake_resolve(model):  # noqa: ANN001, ANN202
        resolved.append(model)
        raise AssertionError("预算拦截必须在模型解析之前")

    monkeypatch.setattr(chat_api, "resolve_request_model", fake_resolve)
    request = ChatRequest(messages=[ChatMessage(role="user", content="你好")])

    with pytest.raises(HTTPException) as exc:
        await chat_api.chat_stream(request, user=make_user("user"))

    assert exc.value.status_code == 429
    assert "500" in str(exc.value.detail)
    assert resolved == []
