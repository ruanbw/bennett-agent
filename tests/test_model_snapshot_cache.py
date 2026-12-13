"""启用模型行快照缓存（`provider_repo.enabled_model_rows`）零基础设施用例。

假 session 只数 `execute` 次数：缓存命中就是「没再查库」的直接证据，不连真库、不比耗时。
时钟走 `provider_repo._now` 替身（与 `approval_token._now` 同惯例），TTL 推进靠拨表不 sleep；
TTL 开关走 `settings.model_snapshot_cache_seconds` 的 `monkeypatch`。
"""

import uuid
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.model_service import provider_repo, provider_sync, registry
from app.services.model_target import ModelTarget


def _fake_row(
    model_id="open-model",
    *,
    min_role="user",
    is_default=False,
    supports_vision=None,
    provider_id=None,
):
    """一行 `(模型替身, 提供商替身)`：字段按 `provider_repo` 抽快照实际读的集合给全。"""
    provider_id = provider_id or uuid.uuid4()
    provider = SimpleNamespace(
        id=provider_id,
        name="Prov",
        slug="prov",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        auth_style="bearer",
        extra_headers={"x-test": "1"},
        preset_key=None,
        enabled=True,
        created_at=None,
        updated_at=None,
    )
    model = SimpleNamespace(
        id=uuid.uuid4(),
        provider_id=provider_id,
        model_id=model_id,
        display_name=model_id,
        description=None,
        reasoning=True,
        supported_reasoning_levels=["high"],
        context_window=128_000,
        max_output_tokens=4_096,
        enabled=True,
        is_default=is_default,
        min_role=min_role,
        supports_vision=supports_vision,
        sort_order=0,
        created_at=None,
        updated_at=None,
    )
    return (model, provider)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _CountingSession:
    """只实现 `enabled_model_rows` 用到的 `execute`，并对每次查询计数。"""

    def __init__(self, rows_supplier, *, on_execute=None):
        self._rows_supplier = rows_supplier
        self._on_execute = on_execute
        self.execute_count = 0

    async def execute(self, _stmt):
        self.execute_count += 1
        if self._on_execute is not None:
            self._on_execute(self.execute_count)
        return _Result(self._rows_supplier())


class _SessionCtx:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *_exc):
        return False


@pytest.fixture(autouse=True)
def _reset_snapshot_cache():
    provider_repo.invalidate_model_snapshot_cache()
    yield
    provider_repo.invalidate_model_snapshot_cache()


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000.0}
    monkeypatch.setattr(provider_repo, "_now", lambda: state["now"])
    return state


def _patch_resolve(monkeypatch, session, *, configured_calls=None):
    """把 `resolve_chat_model` 的会话/目标组装换成替身，行来源走真实 `enabled_model_rows`。"""

    async def fake_build_target(model, provider):
        return ModelTarget(
            key=registry.make_model_key(provider.slug, model.model_id),
            upstream_model=model.model_id,
            provider_name=provider.name,
            base_url="https://api.example.com/v1",
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
        )

    async def fake_configured(_session):
        if configured_calls is not None:
            configured_calls.append(1)
        return True

    monkeypatch.setattr(registry, "async_session_maker", lambda: _SessionCtx(session))
    monkeypatch.setattr(registry, "_build_target", fake_build_target)
    monkeypatch.setattr(registry, "_configured_fallback_name", lambda _name: None)
    monkeypatch.setattr(registry, "registry_configured", fake_configured)


async def test_second_resolve_within_ttl_does_not_query_again(monkeypatch, clock):
    """两次连续对话解析只查一次库（关/开对照里的「开」：TTL 窗口内的第二次解析零查询）。"""
    session = _CountingSession(lambda: [_fake_row("open-model")])
    configured_calls: list[int] = []
    _patch_resolve(monkeypatch, session, configured_calls=configured_calls)

    first = await registry.resolve_chat_model("prov/open-model")
    second = await registry.resolve_chat_model("prov/open-model")

    assert first.target is not None and second.target is not None
    assert session.execute_count == 1
    # 行非空时短路的原语义不变：不必再查 registry 标记。
    assert configured_calls == []


async def test_enabled_rows_cache_expires_with_injected_clock(monkeypatch, clock):
    """TTL 内命中、拨过 TTL 后重查——推进的是注入的单调钟，不是真实时间。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 5.0)
    session = _CountingSession(lambda: [_fake_row("open-model")])

    await provider_repo.enabled_model_rows(session)
    clock["now"] += 4.9
    await provider_repo.enabled_model_rows(session)
    assert session.execute_count == 1

    clock["now"] += 0.2
    await provider_repo.enabled_model_rows(session)
    assert session.execute_count == 2


async def test_cache_disabled_by_settings_queries_every_time(monkeypatch):
    """`MODEL_SNAPSHOT_CACHE_SECONDS=0`：每次都查库，恢复「禁用立刻生效」旧语义。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 0)
    session = _CountingSession(lambda: [_fake_row("open-model")])

    await provider_repo.enabled_model_rows(session)
    await provider_repo.enabled_model_rows(session)

    assert session.execute_count == 2


async def test_empty_rows_are_not_cached(monkeypatch, clock):
    """决策锁定：零行不进缓存（否则要先分清未配置/全部停用，省不下二查还挡新行）。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 5.0)
    session = _CountingSession(lambda: [])

    assert await provider_repo.enabled_model_rows(session) == []
    assert await provider_repo.enabled_model_rows(session) == []
    assert session.execute_count == 2


async def test_resolve_zero_rows_rechecks_registry_configured_each_time(monkeypatch, clock):
    """零行歧义分支不在缓存覆盖内：两次解析各查一次启用行 + 一次 `registry_configured`。"""
    session = _CountingSession(lambda: [])
    configured_calls: list[int] = []
    _patch_resolve(monkeypatch, session, configured_calls=configured_calls)

    first = await registry.resolve_chat_model("prov/open-model")
    second = await registry.resolve_chat_model("prov/open-model")

    assert first.registry_managed is True and first.target is None
    assert second.registry_managed is True and second.target is None
    assert session.execute_count == 2
    assert len(configured_calls) == 2


class _CaptureSession:
    """写路径替身 session：只记 commit 次数（与 `test_admin_audit._CaptureSession` 同形状）。"""

    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


async def test_write_path_invalidates_snapshot(monkeypatch, clock):
    """走真实写路径（`delete_provider`）：成功提交后缓存失效，下一次读取重查且看到新集合。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 5.0)
    holder = {"rows": [_fake_row("old-model")]}
    session = _CountingSession(lambda: holder["rows"])

    primed = await provider_repo.enabled_model_rows(session)
    assert [model.model_id for model, _provider in primed] == ["old-model"]
    assert session.execute_count == 1

    # 库里的集合变了（替身供应商已删）：同进程下一次读必须看见它，靠的是写路径的失效。
    holder["rows"] = [_fake_row("new-model")]
    capture = _CaptureSession()
    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: _SessionCtx(capture))

    async def fake_delete(_session, _provider_id):
        return True

    async def fake_mark(_session):
        return None

    async def fake_record(*_args, **_kwargs):
        return None

    monkeypatch.setattr(provider_sync.provider_repo, "delete_provider", fake_delete)
    monkeypatch.setattr(provider_sync.provider_repo, "mark_registry_initialized", fake_mark)
    monkeypatch.setattr(provider_sync, "record_admin_audit", fake_record)

    assert await provider_sync.delete_provider(uuid.uuid4(), actor=uuid.uuid4()) is True
    assert capture.commits == 1

    after = await provider_repo.enabled_model_rows(session)
    assert [model.model_id for model, _provider in after] == ["new-model"]
    assert session.execute_count == 2


async def test_invalidate_during_fill_prevents_stale_store(monkeypatch, clock):
    """代号法：回填查询进行中发生失效时，旧结果不得落盘（本次调用仍返回自己查到的行）。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 5.0)

    def invalidate_mid_fill(count):
        if count == 1:
            provider_repo.invalidate_model_snapshot_cache()

    old_rows = [_fake_row("old-model")]
    new_rows = [_fake_row("new-model")]
    session = _CountingSession(
        lambda: old_rows if session.execute_count == 1 else new_rows,
        on_execute=invalidate_mid_fill,
    )

    first = await provider_repo.enabled_model_rows(session)
    assert [model.model_id for model, _provider in first] == ["old-model"]

    # 若旧值已落盘，这里会命中缓存返回 old-model 且 execute_count 停在 1。
    second = await provider_repo.enabled_model_rows(session)
    assert [model.model_id for model, _provider in second] == ["new-model"]
    assert session.execute_count == 2


def test_store_snapshot_rejects_stale_generation(clock):
    """纯逻辑版代号检查：失效后按旧代号落盘被拒，条目也不被读回来。"""
    model, provider = _fake_row("open-model")
    rows = ((provider_repo._provider_model_snapshot(model), provider_repo._provider_snapshot(provider)),)

    generation = provider_repo._snapshot_generation
    assert provider_repo._store_snapshot(rows, generation) is True
    assert provider_repo._read_fresh_snapshot(5.0) == rows

    provider_repo.invalidate_model_snapshot_cache()
    assert provider_repo._store_snapshot(rows, generation) is False
    assert provider_repo._read_fresh_snapshot(5.0) is None
    # 空集合永远不落盘（决策见 `provider_repo._store_snapshot`）。
    assert provider_repo._store_snapshot((), provider_repo._snapshot_generation) is False


async def test_snapshot_is_immutable_and_detached_from_source_rows(monkeypatch, clock):
    """快照冻结且深拷：源行事后被改不污染缓存，往快照上写字段直接报错。"""
    monkeypatch.setattr(settings, "model_snapshot_cache_seconds", 5.0)
    source = _fake_row("open-model")
    session = _CountingSession(lambda: [source])

    first = await provider_repo.enabled_model_rows(session)
    source[0].supported_reasoning_levels.append("low")
    source[1].extra_headers["x-test"] = "mutated"
    source[1].name = "Mutated"

    second = await provider_repo.enabled_model_rows(session)
    assert session.execute_count == 1
    assert second[0][0].supported_reasoning_levels == ("high",)
    assert dict(second[0][1].extra_headers) == {"x-test": "1"}
    assert second[0][1].name == "Prov"
    with pytest.raises(FrozenInstanceError):
        first[0][0].model_id = "hacked"  # type: ignore[misc]


async def test_role_filtering_applies_on_cached_snapshot(monkeypatch, clock):
    """角色过滤在缓存层之上逐次进行：同一份缓存快照，普通用户无权、管理员可用。"""
    shared_provider = uuid.uuid4()
    rows = [
        _fake_row("open-model", provider_id=shared_provider),
        _fake_row("team-model", min_role="admin", supports_vision=False, provider_id=shared_provider),
    ]
    session = _CountingSession(lambda: rows)
    _patch_resolve(monkeypatch, session)

    denied = await registry.resolve_chat_model("prov/team-model", role="user")
    assert denied.forbidden is True
    assert denied.target is None
    assert denied.known_ids == frozenset({"prov/open-model"})

    allowed = await registry.resolve_chat_model("prov/team-model", role="admin")
    assert allowed.forbidden is False
    assert allowed.target is not None
    assert allowed.supports_vision is False

    assert session.execute_count == 1


async def test_fetch_available_models_uses_same_snapshot(monkeypatch, clock):
    """对外清单与对话解析同源同缓存：两次取清单只查一次库，角色过滤照常逐次生效。"""
    shared_provider = uuid.uuid4()
    rows = [
        _fake_row("open-model", provider_id=shared_provider),
        _fake_row("team-model", min_role="admin", provider_id=shared_provider),
    ]
    session = _CountingSession(lambda: rows)
    _patch_resolve(monkeypatch, session)

    user_list = await registry.fetch_available_models(role="user")
    assert [item.id for item in user_list.models] == ["prov/open-model"]

    admin_list = await registry.fetch_available_models(role="admin")
    assert [item.id for item in admin_list.models] == ["prov/open-model", "prov/team-model"]
    assert session.execute_count == 1
