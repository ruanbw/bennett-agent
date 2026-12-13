"""step-up 再认证：端点、grant 存储、权限求交与聊天入口接线的行为锁。

覆盖面对应固定契约：

1. 端点 `POST /api/auth/step-up`：密码对 → 204 且 Redis 有 grant（键带前缀、值 `1`、
   TTL 不超过配置）；密码错 → 401 `LOGIN_BAD_CREDENTIALS`（与登录失败同口径）
   且无 grant；Redis 写失败 → 503「再认证暂不可用」；未登录被 `current_active_user` 拒；
2. 求交：无 grant 时 `execute` / `manage` / `dangerous` 被剥、其余键保留；
   有 grant 且 ceiling 含三键 → 保留；有 grant 但 ceiling 不含 → 仍被 ceiling 剥；
3. Redis 读失败 → fail-closed（`has_step_up_grant` 返回 False、求交剥三键）；
4. 端到端入口：直调 `stream_chat_events`，断言最终进 `AgentRunDeps` 的权限集；
5. 限流：step-up 与改密共用 `enforce_change_password_rate_limit` 同一个桶。

Redis 走 conftest 注入的 fakeredis（进程内 FakeServer），不连真实 Redis——
未验证项：真实 Redis 的网络抖动/超时形态、生产 `decode_responses=False` 下的
字节值以外的行为。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config import settings
from app.runtime.permissions import resolve_granted_permissions
from app.schemas.user import StepUpRequest
from app.services.step_up import grant_step_up, has_step_up_grant, step_up_key

FULL_CEILING = "read,write,execute,network,external,manage,dangerous"


class _FakePasswordHelper:
    def __init__(self, valid: bool) -> None:
        self._valid = valid

    def verify_and_update(self, plain_password: str, hashed_password: str):
        return self._valid, None


class _FakeUserManager:
    def __init__(self, *, valid: bool = True) -> None:
        self.password_helper = _FakePasswordHelper(valid)


def _fake_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="stepup@example.com",
        hashed_password="$2b$12$fakehash",
    )


async def _redis():
    from app.services.redis_client import get_redis

    return get_redis()


# ---------------------------------------------------------------------
# 纯函数求交：grant 是布尔入参，ceiling 仍是硬顶
# ---------------------------------------------------------------------
def test_no_grant_strips_elevated_keys_but_keeps_the_rest(monkeypatch):
    monkeypatch.setattr(settings, "permission_ceiling", FULL_CEILING)

    granted = resolve_granted_permissions(["read", "write", "execute", "network", "external", "manage", "dangerous"])

    assert granted == {"read", "write", "network", "external"}


def test_no_grant_is_the_default_for_direct_callers(monkeypatch):
    """忘了传 grant 的直接调用必须失败关闭，而不是静默保留高权限键。"""
    monkeypatch.setattr(settings, "permission_ceiling", FULL_CEILING)

    assert resolve_granted_permissions(["execute"]) == frozenset()
    assert resolve_granted_permissions(["execute"], has_step_up_grant=False) == frozenset()


def test_with_grant_and_ceiling_elevated_keys_are_kept(monkeypatch):
    monkeypatch.setattr(settings, "permission_ceiling", FULL_CEILING)

    granted = resolve_granted_permissions(
        ["read", "execute", "manage", "dangerous"],
        has_step_up_grant=True,
    )

    assert granted == {"read", "execute", "manage", "dangerous"}


def test_grant_does_not_break_the_ceiling(monkeypatch):
    """grant 不能越上限：ceiling 没有的键，即便持有 grant 也被剥。"""
    monkeypatch.setattr(settings, "permission_ceiling", "read,network,external")

    granted = resolve_granted_permissions(
        ["read", "execute", "manage", "dangerous", "external"],
        has_step_up_grant=True,
    )

    assert granted == {"read", "external"}


def test_non_elevated_keys_do_not_need_a_grant(monkeypatch):
    monkeypatch.setattr(settings, "permission_ceiling", FULL_CEILING)

    granted = resolve_granted_permissions(["write", "external", "network"])

    assert granted == {"write", "external", "network"}


# ---------------------------------------------------------------------
# grant 存储：键格式、值、TTL 与失败关闭读
# ---------------------------------------------------------------------
async def test_grant_roundtrip_and_key_shape():
    user_id = uuid.uuid4()
    redis = await _redis()

    assert step_up_key(user_id) == f"{settings.redis_key_prefix}:stepup:{user_id}"
    assert await has_step_up_grant(user_id) is False

    await grant_step_up(user_id)

    assert await has_step_up_grant(user_id) is True
    raw = await redis.get(step_up_key(user_id))
    assert raw in (b"1", "1")
    ttl = await redis.ttl(step_up_key(user_id))
    assert 0 < ttl <= settings.auth_step_up_ttl_seconds


async def test_has_grant_is_false_without_user_id():
    assert await has_step_up_grant(None) is False


class _BrokenRedis:
    """Redis 故障替身：任何命令都抛错，模拟连接不可用。"""

    async def get(self, *_args, **_kwargs):
        raise RuntimeError("redis down")

    async def set(self, *_args, **_kwargs):
        raise RuntimeError("redis down")


def test_step_up_ttl_default_is_300_seconds():
    from app.config.settings import Settings

    assert Settings(_env_file=None).auth_step_up_ttl_seconds == 300


# ---------------------------------------------------------------------
# 端点：密码校验、grant 落地、401/503 口径、未登录、限流桶
# ---------------------------------------------------------------------
async def test_step_up_success_returns_204_and_writes_grant():
    from app.api.auth import step_up

    user = _fake_user()
    redis = await _redis()

    response = await step_up(StepUpRequest(password="correct-password"), None, user, _FakeUserManager())

    assert response.status_code == 204
    assert await redis.get(step_up_key(user.id)) in (b"1", "1")
    ttl = await redis.ttl(step_up_key(user.id))
    assert 0 < ttl <= settings.auth_step_up_ttl_seconds


async def test_step_up_wrong_password_is_401_login_caliber_and_no_grant():
    from app.api.auth import step_up

    user = _fake_user()
    redis = await _redis()

    with pytest.raises(HTTPException) as excinfo:
        await step_up(
            StepUpRequest(password="wrong-password"),
            None,
            user,
            _FakeUserManager(valid=False),
        )

    assert excinfo.value.status_code == 401
    # 与登录失败同一口径（框架的 LOGIN_BAD_CREDENTIALS），不另造可枚举文案
    assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"
    assert await redis.get(step_up_key(user.id)) is None


async def test_step_up_redis_write_failure_is_503(monkeypatch):
    from app.api.auth import step_up
    from app.services import redis_client

    user = _fake_user()
    monkeypatch.setattr(redis_client, "_client", _BrokenRedis())

    with pytest.raises(HTTPException) as excinfo:
        await step_up(StepUpRequest(password="correct-password"), None, user, _FakeUserManager())

    assert excinfo.value.status_code == 503
    assert "再认证暂不可用" in excinfo.value.detail


async def test_step_up_route_requires_login_and_uses_change_password_limiter():
    """未登录被拒与限流复用都锁在路由依赖上（直调处理函数会绕过依赖，故按 dependant 查）。"""
    from app.api.auth import enforce_change_password_rate_limit, router

    route = next(r for r in router.routes if getattr(r, "path", None) == "/api/auth/step-up")

    dependency_names: set[str] = set()

    def _walk(dependant) -> None:
        for dependency in dependant.dependencies:
            dependency_names.add(dependency.call.__name__)
            _walk(dependency)

    _walk(route.dependant)
    assert "current_active_user" in dependency_names
    assert "enforce_change_password_rate_limit" in dependency_names
    # 路由级依赖本身就是改密限流函数（不是同名复制品）：同一函数 = 同一个计数桶。
    assert any(dep.dependency is enforce_change_password_rate_limit for dep in route.dependencies)


async def test_unauthenticated_step_up_is_rejected_by_current_active_user():
    from app.services.auth import current_active_user

    request = SimpleNamespace(cookies={})
    with pytest.raises(HTTPException) as excinfo:
        await current_active_user(request)  # type: ignore[arg-type]

    assert excinfo.value.status_code == 401


async def test_step_up_shares_the_change_password_rate_limit_bucket(monkeypatch):
    """step-up 的限流依赖就是改密限流函数本身：同账号同桶计数，轮换端点也绕不过去。

    路径校验在两个端点是同一份当前密码，分开计数等于把爆破配额翻倍；
    这里锁住的是「step-up 走的那个 enforce 与改密走的是同一个桶」。
    """
    from app.api.auth import enforce_change_password_rate_limit, reset_change_password_limiter

    monkeypatch.setattr(settings, "change_password_rate_limit_per_minute", 2)
    reset_change_password_limiter()
    user = _fake_user()

    try:
        await enforce_change_password_rate_limit(user)  # type: ignore[arg-type]
        await enforce_change_password_rate_limit(user)  # type: ignore[arg-type]
        with pytest.raises(HTTPException) as excinfo:
            await enforce_change_password_rate_limit(user)  # type: ignore[arg-type]
        assert excinfo.value.status_code == 429
    finally:
        reset_change_password_limiter()


async def test_step_up_failure_log_has_email_hash_not_password(caplog):
    import logging

    from app.api.auth import step_up

    user = _fake_user()
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException):
        await step_up(
            StepUpRequest(password="super-secret-wrong"),
            None,
            user,
            _FakeUserManager(valid=False),
        )

    assert "email_hash=" in caplog.text
    assert "super-secret-wrong" not in caplog.text
    assert "stepup@example.com" not in caplog.text


# ---------------------------------------------------------------------
# 端到端入口：stream_chat_events 每轮开始查 grant 再求交
# ---------------------------------------------------------------------
class _FakeStream:
    def __init__(self, script):
        self._script = list(script)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return False

    async def __aiter__(self):
        for item in self._script:
            yield item


class _FakeRunResult:
    def __init__(self, new_messages):
        self._new = list(new_messages)

    def new_messages(self):
        return list(self._new)

    def all_messages(self):
        return list(self._new)


def _fake_response():
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.usage import RequestUsage

    return ModelResponse(
        parts=[TextPart(content="答")],
        usage=RequestUsage(input_tokens=10, output_tokens=5),
    )


async def _drive_stream_capturing_deps(monkeypatch, *, user_id, permissions, ceiling):
    from pydantic_ai.run import AgentRunResultEvent

    from app.runtime.permissions import reset_ceiling_cache
    from app.schemas.chat import ChatMessage
    from app.services import chat_service
    from app.services.model_service import ChatModelSnapshot
    from app.services.model_target import ModelTarget

    monkeypatch.setattr(settings, "permission_ceiling", ceiling)
    reset_ceiling_cache()

    captured: dict[str, object] = {}

    class _CapturingAgent:
        def run_stream_events(self, *_args, **kwargs):
            captured.update(kwargs)
            result_event = AgentRunResultEvent(result=_FakeRunResult([_fake_response()]))
            return _FakeStream([result_event])

    monkeypatch.setattr(chat_service, "build_agent", lambda *_a, **_k: _CapturingAgent())

    async def _noop_record_turn_usage(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_service, "record_turn_usage", _noop_record_turn_usage)

    snapshot = ChatModelSnapshot(
        key="openai/gpt-4o",
        target=ModelTarget(
            key="openai/gpt-4o",
            upstream_model="gpt-4o",
            provider_name="openai",
            base_url="https://api.example.com/v1",
        ),
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=None,
        registry_managed=False,
    )

    async for _event in chat_service.stream_chat_events(
        snapshot,
        [ChatMessage(role="user", content="你好")],
        user_id=user_id,
        permissions=permissions,
    ):
        pass

    return captured["deps"]  # type: ignore[index]


async def test_stream_entry_without_grant_strips_elevated_keys(monkeypatch):
    from app.runtime.permissions import AgentRunDeps

    user_id = uuid.uuid4()  # 未布 grant
    deps = await _drive_stream_capturing_deps(
        monkeypatch,
        user_id=user_id,
        permissions=["read", "write", "execute", "manage", "dangerous"],
        ceiling=FULL_CEILING,
    )

    assert isinstance(deps, AgentRunDeps)
    assert deps.permissions == frozenset({"read", "write"})


async def test_stream_entry_with_grant_keeps_elevated_keys_within_ceiling(monkeypatch):
    user_id = uuid.uuid4()
    await grant_step_up(user_id)

    deps = await _drive_stream_capturing_deps(
        monkeypatch,
        user_id=user_id,
        permissions=["read", "execute", "manage", "dangerous"],
        ceiling=FULL_CEILING,
    )

    assert deps.permissions == frozenset({"read", "execute", "manage", "dangerous"})


async def test_stream_entry_grant_cannot_break_ceiling(monkeypatch):
    user_id = uuid.uuid4()
    await grant_step_up(user_id)

    deps = await _drive_stream_capturing_deps(
        monkeypatch,
        user_id=user_id,
        permissions=["read", "execute", "manage"],
        ceiling="read,network",
    )

    assert deps.permissions == frozenset({"read"})


async def test_stream_entry_redis_read_failure_fail_closed(monkeypatch):
    from app.services import redis_client

    user_id = uuid.uuid4()
    await grant_step_up(user_id)
    monkeypatch.setattr(redis_client, "_client", _BrokenRedis())

    deps = await _drive_stream_capturing_deps(
        monkeypatch,
        user_id=user_id,
        permissions=["read", "execute", "manage", "dangerous"],
        ceiling=FULL_CEILING,
    )

    assert deps.permissions == frozenset({"read"})
    assert await has_step_up_grant(user_id) is False
