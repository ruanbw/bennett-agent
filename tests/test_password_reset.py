"""重置密码消费端点（`POST /api/auth/reset-password`）的规则锁（直接调用路由函数，不起 HTTP 服务）。

走真实 `UserManager` + 假用户库：调用的是框架 `BaseUserManager.reset_password` 本体
（验 JWT / 指纹 / 停用 / 强度），替身只补 `get` / `update` 与会话撤销两处副作用，
这样「密码哈希已换」「旧令牌失效」断言的是真实框架路径而不是替身自证。

锁住的规则：

1. 成功消费 → 204、新密码哈希落库（可登录）、该用户全部会话被撤销（端点层显式调
   `delete_user_access_tokens`——框架走 `_update` 不触发 `on_after_update`）；
2. 令牌用后即废（指纹绑定旧哈希，密码一变自动失效）；
3. 令牌无效 / 过期 / 指向不存在的用户 / 账号已封禁 → 统一 400 `RESET_PASSWORD_BAD_TOKEN`，
   响应不可区分（不泄露账号存在性与封禁状态）；
4. 新密码强度不合规 → 400 `RESET_PASSWORD_INVALID_PASSWORD: <reason>`，且令牌未被消费，
   改正强度后可用同一令牌重试；
5. 路由挂 IP 认证限流桶（`enforce_auth_rate_limit`）。
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from fastapi import HTTPException

from app.api import auth as auth_api
from app.api.auth import reset_password as reset_password_endpoint
from app.db import User
from app.schemas.user import PasswordResetRequest
from app.services.auth import UserManager

_OLD_PASSWORD = "old-correct-password"
_NEW_PASSWORD = "new-correct-password"
_BAD_TOKEN_DETAIL = "RESET_PASSWORD_BAD_TOKEN"


class _FakeUserDb:
    """真实 manager 的替身后端：`reset_password` 只用到 get（按 id 取）与 update（写哈希）。"""

    def __init__(self, user: User | None) -> None:
        self.user = user
        self.updates: list[dict[str, Any]] = []

    async def get(self, user_id: uuid.UUID) -> User | None:
        if self.user is not None and self.user.id == user_id:
            return self.user
        return None

    async def update(self, user: User, update_dict: dict[str, Any]) -> User:
        self.updates.append(dict(update_dict))
        for field, value in update_dict.items():
            setattr(user, field, value)
        return user


@pytest.fixture()
def revoked_sessions(monkeypatch):
    """会话撤销换成记录桩：单测不连库，且要断言「成功调、失败不调」。"""
    calls: list[uuid.UUID] = []

    async def fake_delete_user_access_tokens(user_id: uuid.UUID) -> int:
        calls.append(user_id)
        return 2

    monkeypatch.setattr(auth_api, "delete_user_access_tokens", fake_delete_user_access_tokens)
    return calls


def _manager(db: _FakeUserDb) -> UserManager:
    return UserManager(cast(Any, db))


def _make_user(manager: UserManager, *, active: bool = True) -> User:
    user = User(email=f"reset-{uuid.uuid4().hex[:6]}@example.com", hashed_password="x")
    user.id = uuid.uuid4()
    user.role = "user"
    user.is_active = active
    user.is_superuser = False
    user.is_verified = True
    user.hashed_password = manager.password_helper.hash(_OLD_PASSWORD)
    return user


async def _issue_token(manager: UserManager, user: User) -> str:
    """与管理员签发端同一接法：临时接住 `on_after_forgot_password` 钩子取框架令牌。"""
    captured: list[str] = []

    async def _capture(_user: User, token: str, _request: Any = None) -> None:
        captured.append(token)

    manager.on_after_forgot_password = _capture  # type: ignore[method-assign]
    await manager.forgot_password(user, request=None)
    assert captured
    return captured[0]


async def _consume(manager: UserManager, token: str, password: str = _NEW_PASSWORD) -> Any:
    return await reset_password_endpoint(
        PasswordResetRequest(token=token, password=password),
        cast(Any, None),
        manager,
    )


async def test_reset_password_success_changes_hash_and_revokes_sessions(revoked_sessions):
    """成功消费：204、新哈希可登录（verify 新密码通过、旧密码不再通过）、全部会话被撤销。"""
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user
    old_hash = user.hashed_password

    token = await _issue_token(manager, user)
    response = await _consume(manager, token)

    assert response.status_code == 204
    assert user.hashed_password != old_hash
    assert "hashed_password" in db.updates[-1]
    assert _NEW_PASSWORD not in repr(db.updates[-1])  # 落库的是哈希，不是明文
    verified_new, _ = manager.password_helper.verify_and_update(_NEW_PASSWORD, user.hashed_password)
    verified_old, _ = manager.password_helper.verify_and_update(_OLD_PASSWORD, user.hashed_password)
    assert verified_new is True
    assert verified_old is False
    # 框架走 _update 不触发 on_after_update：会话全失效这一步必须由端点显式做
    assert revoked_sessions == [user.id]
    # 重置不改变角色 / 封禁状态
    assert user.role == "user" and user.is_active is True


async def test_reset_token_is_single_use(revoked_sessions):
    """用后即废：指纹绑定签发时的旧哈希，密码变了旧令牌自动失效，走统一 400。"""
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user

    token = await _issue_token(manager, user)
    await _consume(manager, token)

    with pytest.raises(HTTPException) as exc:
        await _consume(manager, token, password="another-new-password")
    assert exc.value.status_code == 400
    assert exc.value.detail == _BAD_TOKEN_DETAIL
    # 第二次被拒：不重复撤销会话、不重复写哈希
    assert revoked_sessions == [user.id]
    assert len(db.updates) == 1


async def test_invalid_token_is_unified_400_and_writes_nothing(revoked_sessions):
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user
    old_hash = user.hashed_password

    with pytest.raises(HTTPException) as exc:
        await _consume(manager, "not-a-jwt-at-all")

    assert exc.value.status_code == 400
    assert exc.value.detail == _BAD_TOKEN_DETAIL
    assert user.hashed_password == old_hash
    assert db.updates == []
    assert revoked_sessions == []


async def test_expired_token_gets_the_same_unified_400(revoked_sessions):
    """过期令牌与无效令牌响应完全一致（同一机器码），不给「这个令牌曾经有效」的信号。"""
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user

    manager.reset_password_token_lifetime_seconds = -10  # 签发即过期（框架默认 3600）
    try:
        token = await _issue_token(manager, user)
    finally:
        manager.reset_password_token_lifetime_seconds = 3600

    with pytest.raises(HTTPException) as exc:
        await _consume(manager, token)

    assert exc.value.status_code == 400
    assert exc.value.detail == _BAD_TOKEN_DETAIL
    assert db.updates == []
    assert revoked_sessions == []


async def test_token_for_missing_user_gets_the_same_unified_400(revoked_sessions):
    """令牌指向的用户不存在（框架 `get` 抛 `UserNotExists`）：同样统一 400，不泄露存在性。"""
    issuing_manager = _manager(_FakeUserDb(None))
    ghost = _make_user(issuing_manager)
    token = await _issue_token(issuing_manager, ghost)

    empty_db = _FakeUserDb(None)
    with pytest.raises(HTTPException) as exc:
        await _consume(_manager(empty_db), token)

    assert exc.value.status_code == 400
    assert exc.value.detail == _BAD_TOKEN_DETAIL
    assert revoked_sessions == []


async def test_banned_user_cannot_consume_token(revoked_sessions):
    """签发后被封禁：持有令牌也不能借重置复活登录。框架 `UserInactive` 在端点层
    与无效令牌同映射 400（封禁状态同样不进响应）；密码不变、会话不撤销。"""
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user
    token = await _issue_token(manager, user)
    old_hash = user.hashed_password

    user.is_active = False  # 签发后封禁
    with pytest.raises(HTTPException) as exc:
        await _consume(manager, token)

    assert exc.value.status_code == 400
    assert exc.value.detail == _BAD_TOKEN_DETAIL
    assert user.hashed_password == old_hash
    assert db.updates == []
    assert revoked_sessions == []


async def test_weak_new_password_is_400_with_reason_and_token_survives(revoked_sessions):
    """强度不合规回带原因的 400（与注册同形状），且令牌未被消费——改正后可原地重试。
    强度口径与注册共用 `validate_password`（至少 12 位），不在端点另发明规则。"""
    db = _FakeUserDb(None)
    manager = _manager(db)
    user = _make_user(manager)
    db.user = user
    token = await _issue_token(manager, user)
    old_hash = user.hashed_password

    with pytest.raises(HTTPException) as exc:
        await _consume(manager, token, password="short")
    assert exc.value.status_code == 400
    assert exc.value.detail == "RESET_PASSWORD_INVALID_PASSWORD: 密码至少需要 12 个字符"
    assert user.hashed_password == old_hash
    assert revoked_sessions == []

    # 同一令牌重试成功（框架在写库前校验强度，失败不消费指纹）
    response = await _consume(manager, token)
    assert response.status_code == 204
    assert revoked_sessions == [user.id]


def test_reset_password_route_carries_auth_ip_rate_limit():
    """限流桶挂在路由依赖上（直调函数绕过依赖，靠这一层锁）：同一认证 IP 桶，
    依赖按路径末段自成分桶`reset-password`。"""
    from app import server
    from app.api.rate_limit import enforce_auth_rate_limit
    from tests.test_server import _iter_effective_routes

    (route,) = [
        r
        for r in _iter_effective_routes(server.app.routes)
        if getattr(r, "path", None) == "/api/auth/reset-password" and "POST" in (getattr(r, "methods", None) or set())
    ]
    assert any(dep.dependency is enforce_auth_rate_limit for dep in route.dependencies)
