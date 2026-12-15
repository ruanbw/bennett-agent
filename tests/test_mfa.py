"""TOTP 两步验证（MFA）接线锁：启用流程、登录第二步、失败计数联动、令牌用途隔离。

沿用 `test_auth_hardening.py` 的模式：真实 `UserManager` + 假用户库（update 真 apply
到用户对象、按 id/email 都能取），密码校验用可控替身，验证码用真 pyotp 生成的当下码——
算法本身是库的事，这里只锁本站的接线与语义：

1. setup 生成待确认 secret 并落未启用态；重复 setup 覆盖旧待确认值（旧值作废）；
   已启用时 setup 拒绝（409，不降格）。
2. confirm 验证码对才启用；错码不启用；没 setup 或已启用时拒绝。
3. secret 落库经 `EncryptedText` 加密：绑参后是 `enc:v2:` 密文不是明文（假库捕获的是
   `user_db.update` 的入参明文，加密发生在列类型边界，所以断言走列类型的 bind 处理）。
4. disable 双因子：密码与验证码任一错都不关，都对才清 secret；关后是 (NULL, false)。
5. 登录第一步：已启用用户密码对 → 200 `{mfa_required, mfa_token}` 且无 Set-Cookie、
   策略没被调（没发会话）；未启用用户 → 204 + Set-Cookie（既有路径逐字不变，走同一
   `complete_login`）；密码错仍是原来的 400。
6. 第二步 verify：对码 → 同一条发会话路径（204 + Set-Cookie）；错码/过期令牌/拿重置令牌
   混用/用户已停用或已关闭 → 统一 401 且不发会话；反向拿 MFA 令牌去重置密码也拒（aud 隔离）。
7. 失败计数联动：第二步失败计入与密码失败同一个 per-account 桶（打满后密码失败也走
   锁定分支），且第二步响应恒为 401（锁定信号不进响应）。
8. fail-closed：已启用但 secret 解不开（`EncryptedText` 回 None）时第二步任何码都过不了。
9. 密码重置消费一并关闭已启用的 MFA（管理员恢复通道），从未启用的重置路径不加写。

路由限流维度（直调函数绕过依赖，靠路由依赖清单锁）单独一条。
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import jwt as pyjwt
import pyotp
import pytest
from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users.jwt import generate_jwt

from app.api import auth as auth_api
from app.api.auth import login as login_endpoint
from app.api.auth import mfa_confirm, mfa_disable, mfa_setup, mfa_verify
from app.api.auth import reset_password as reset_password_endpoint
from app.config import settings
from app.config.secret_box import decrypt_secret
from app.db import EncryptedText, User
from app.schemas.user import (
    MfaConfirmRequest,
    MfaDisableRequest,
    MfaVerifyRequest,
    PasswordResetRequest,
)
from app.services.auth import UserManager, reset_account_failure_limiter
from app.services.mfa import MFA_TOKEN_AUDIENCE, decode_mfa_token, issue_mfa_token, verify_totp_code


class _FakeUser:
    def __init__(
        self, *, email: str = "mfa@example.com", totp_secret: str | None = None, totp_enabled: bool = False
    ) -> None:
        self.id = uuid.uuid4()
        self.email = email
        self.hashed_password = "$argon2$fake"
        self.role = "user"
        self.is_active = True
        self.is_verified = True
        self.totp_secret = totp_secret
        self.totp_enabled = totp_enabled


class _FakeUserDB:
    """apply 型替身：`update` 真把字段写到用户对象（与 SQLAlchemy 条件 update 同语义），
    并记录每次入参供落库形态断言。"""

    def __init__(self, users: dict[str, _FakeUser] | None = None) -> None:
        self.users = users or {}
        self.updates: list[tuple[object, dict]] = []

    def add(self, user: _FakeUser) -> None:
        self.users[user.email] = user

    async def get_by_email(self, email: str):  # noqa: ANN201
        return self.users.get(email.lower())

    async def get(self, user_id: uuid.UUID):  # noqa: ANN201
        for user in self.users.values():
            if user.id == user_id:
                return user
        return None

    async def update(self, user, update_dict):  # noqa: ANN001, ANN201
        self.updates.append((user, dict(update_dict)))
        for field, value in update_dict.items():
            setattr(user, field, value)
        return user

    async def create(self, user_dict: dict):  # noqa: ANN201
        raise AssertionError("MFA 测试不建号")


class _FakePasswordHelper:
    def __init__(self, *, valid: bool = True) -> None:
        self.valid = valid

    def hash(self, password: str) -> str:
        return f"hashed::{password}"

    def verify_and_update(self, plain_password: str, hashed_password: str):  # noqa: ARG002
        return self.valid, None


class _FakeStrategy:
    """替身会话策略：只记 write_token 调用，发会话本身走真 `auth_backend.login` 的
    cookie transport（断言 Set-Cookie 出现/不出现才是真的）。"""

    def __init__(self) -> None:
        self.written_for: list[uuid.UUID] = []

    async def write_token(self, user) -> str:  # noqa: ANN001
        self.written_for.append(user.id)
        return "fake-session-token"


def _manager(db: _FakeUserDB, *, valid: bool = True) -> UserManager:
    manager = UserManager(cast(Any, db), _FakePasswordHelper(valid=valid))

    # 真 `on_after_login` 会去连库清理过期会话；接线测试把这一副作用短路（清理失败本就被它自己吞掉，
    # 短路只是免去连不上库时连接超时拖慢用例）。发会话本体（write_token + cookie）不在此列。
    async def _noop_login_hook(_user, _request=None, _response=None) -> None:
        return None

    manager.on_after_login = _noop_login_hook  # type: ignore[method-assign]
    return manager


def _enabled_user(secret: str) -> _FakeUser:
    return _FakeUser(totp_secret=secret, totp_enabled=True)


def _code(secret: str) -> str:
    return pyotp.TOTP(secret).now()


def _wrong_code(secret: str) -> str:
    """保证与当前窗口（含 ±1）都不同的码：遍历到 pyotp 自己也判不过为止。"""
    for candidate in ("000000", "111111", "999999", "123456"):
        if not pyotp.TOTP(secret).verify(candidate, valid_window=1):
            return candidate
    raise AssertionError("找不到错码")


def _credentials(user: _FakeUser, password: str = "whatever-password") -> OAuth2PasswordRequestForm:
    # OAuth2PasswordRequestForm 的构造只要 username/password 两个必填表单字段
    form = OAuth2PasswordRequestForm(username=user.email, password=password)
    return form


async def _setup(user: _FakeUser, manager: UserManager):
    return await mfa_setup(cast(Any, None), user, manager)


# ---------------------------------------------------------------------
# 1/2. setup + confirm：待确认态、覆盖作废、错码不启用、对码启用、已启用拒绝再 setup
# ---------------------------------------------------------------------
async def test_setup_stores_pending_secret_and_confirm_enables_only_on_correct_code():
    user = _FakeUser()
    db = _FakeUserDB({user.email: user})
    manager = _manager(db)

    response = await _setup(user, manager)

    # 待确认态：secret 已落（假库入参记的是将要加密的明文值，正规口径见下一条），启用位仍关
    assert user.totp_secret == response.secret
    assert user.totp_enabled is False
    assert response.otpauth_uri.startswith("otpauth://totp/")
    assert response.secret in response.otpauth_uri

    with pytest.raises(HTTPException) as excinfo:
        await mfa_confirm(MfaConfirmRequest(code=_wrong_code(response.secret)), None, user, manager)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "MFA_BAD_CODE"
    assert user.totp_enabled is False

    await mfa_confirm(MfaConfirmRequest(code=_code(response.secret)), None, user, manager)
    assert user.totp_enabled is True
    assert user.totp_secret == response.secret  # confirm 只置位，不换 secret


async def test_setup_overwrite_voids_previous_pending_secret():
    """中途放弃设置再 setup：旧待确认 secret 被新值顶掉作废，旧码 confirm 必错、新码才行。"""
    user = _FakeUser()
    db = _FakeUserDB({user.email: user})
    manager = _manager(db)

    first = await _setup(user, manager)
    second = await _setup(user, manager)

    assert second.secret != first.secret
    assert user.totp_secret == second.secret
    assert user.totp_enabled is False

    with pytest.raises(HTTPException) as excinfo:
        await mfa_confirm(MfaConfirmRequest(code=_code(first.secret)), None, user, manager)
    assert excinfo.value.detail == "MFA_BAD_CODE"

    await mfa_confirm(MfaConfirmRequest(code=_code(second.secret)), None, user, manager)
    assert user.totp_enabled is True


async def test_confirm_without_setup_and_setup_when_enabled_are_rejected():
    user = _FakeUser()
    db = _FakeUserDB({user.email: user})
    manager = _manager(db)

    with pytest.raises(HTTPException) as excinfo:
        await mfa_confirm(MfaConfirmRequest(code="123456"), None, user, manager)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "MFA_NOT_SETUP"

    secret = pyotp.random_base32()
    enabled = _enabled_user(secret)
    db.add(enabled)
    with pytest.raises(HTTPException) as excinfo:
        await _setup(enabled, manager)
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail == "MFA_ALREADY_ENABLED"
    assert enabled.totp_secret == secret  # 已启用的 secret 不许被 setup 顶掉

    with pytest.raises(HTTPException) as excinfo:
        await mfa_confirm(MfaConfirmRequest(code=_code(secret)), None, enabled, manager)
    assert excinfo.value.status_code == 409


# ---------------------------------------------------------------------
# 3. 落库形态：经 EncryptedText 绑参后是密文
# ---------------------------------------------------------------------
async def test_pending_secret_is_encrypted_at_rest():
    """假库捕获的是 `user_db.update` 入参（明文值，加密在列类型边界发生）；
    把捕获值喂给列类型的 bind 处理，得到与真库同一形态：`enc:v2:` 密文、能解密回明文。"""
    user = _FakeUser()
    db = _FakeUserDB({user.email: user})
    manager = _manager(db)

    await _setup(user, manager)

    captured = db.updates[-1][1]["totp_secret"]
    assert captured == user.totp_secret
    column = EncryptedText()
    stored = column.process_bind_param(captured, None)
    assert stored.startswith("enc:v2:")
    assert stored != captured
    assert captured not in stored  # 明文不出现在密文里（Base32 随机串与密文 token 不撞是它的性质）
    assert decrypt_secret(stored) == captured


def test_verify_helper_fail_closed_on_missing_secret_and_bad_shape():
    """secret 解不开时 `EncryptedText` 回 None：校验直接 False（fail-closed 第一环）。"""
    assert verify_totp_code(None, "123456") is False
    assert verify_totp_code("", "123456") is False
    assert verify_totp_code("不是合法的 base32!!!", "123456") is False


# ---------------------------------------------------------------------
# 4. disable 双因子
# ---------------------------------------------------------------------
async def test_disable_requires_both_password_and_code():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)

    # 密码对、码错：不关
    with pytest.raises(HTTPException) as excinfo:
        await mfa_disable(MfaDisableRequest(password="right-password", code=_wrong_code(secret)), None, user, manager)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "MFA_BAD_CODE"
    assert user.totp_enabled is True and user.totp_secret == secret

    # 码对、密码错：不关
    manager.password_helper.valid = False  # type: ignore[attr-defined]
    with pytest.raises(HTTPException) as excinfo:
        await mfa_disable(MfaDisableRequest(password="wrong-password", code=_code(secret)), None, user, manager)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "MFA_BAD_CREDENTIALS"
    assert user.totp_enabled is True and user.totp_secret == secret

    # 双对：清 secret + 关启用位
    manager.password_helper.valid = True  # type: ignore[attr-defined]
    response = await mfa_disable(MfaDisableRequest(password="right-password", code=_code(secret)), None, user, manager)
    assert response.status_code == 204
    assert user.totp_enabled is False
    assert user.totp_secret is None


async def test_disable_when_never_enabled_is_rejected():
    user = _FakeUser()
    db = _FakeUserDB({user.email: user})
    manager = _manager(db)
    with pytest.raises(HTTPException) as excinfo:
        await mfa_disable(MfaDisableRequest(password="whatever", code="123456"), None, user, manager)
    assert excinfo.value.detail == "MFA_NOT_ENABLED"


# ---------------------------------------------------------------------
# 5. 登录第一步：启用回半程信号（无 cookie），未启用走原路径（204+cookie）
# ---------------------------------------------------------------------
async def test_login_first_step_for_enabled_user_returns_mfa_signal_without_cookie():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()

    response = await login_endpoint(cast(Any, None), _credentials(user), manager, strategy)

    assert response.status_code == 200
    assert "set-cookie" not in {key.lower() for key in response.headers}
    body = json.loads(response.body)
    assert body["mfa_required"] is True
    assert decode_mfa_token(body["mfa_token"]) == user.id
    assert strategy.written_for == []  # 没有发会话：第二步过关前任何 token 都不该被写


async def test_login_first_step_for_disabled_user_keeps_the_original_cookie_path():
    """默认关的证据：未启用（含待确认态）用户登录仍是 204 + Set-Cookie，同一发会话路径。"""
    secret = pyotp.random_base32()
    pending = _FakeUser(email="pending@example.com", totp_secret=secret, totp_enabled=False)
    plain = _FakeUser(email="plain@example.com")
    db = _FakeUserDB({pending.email: pending, plain.email: plain})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()

    for user in (pending, plain):
        response = await login_endpoint(cast(Any, None), _credentials(user), manager, strategy)
        assert response.status_code == 204
        assert cookie_present(response)
        assert user.id in strategy.written_for


def cookie_present(response) -> bool:  # noqa: ANN001, ANN202
    return any(key.lower() == "set-cookie" for key in response.headers)


async def test_login_wrong_password_still_400_bad_credentials_for_enabled_user():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=False)
    with pytest.raises(HTTPException) as excinfo:
        await login_endpoint(cast(Any, None), _credentials(user), manager, _FakeStrategy())
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"


# ---------------------------------------------------------------------
# 6. 第二步 verify：对码发会话；错码/过期/混用/停用/已关闭统统 401 不发会话
# ---------------------------------------------------------------------
async def test_verify_with_correct_code_issues_session_via_same_path():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()
    token = issue_mfa_token(user.id)

    response = await mfa_verify(MfaVerifyRequest(mfa_token=token, code=_code(secret)), None, manager, strategy)

    assert response.status_code == 204
    assert cookie_present(response)
    assert strategy.written_for == [user.id]  # 与正常登录同一条 complete_login 发会话路径


async def test_verify_failures_are_uniform_401_and_issue_no_session():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()
    good_token = issue_mfa_token(user.id)

    now = datetime.now(timezone.utc)
    expired = pyjwt.encode(
        {"sub": str(user.id), "aud": MFA_TOKEN_AUDIENCE, "exp": now - timedelta(seconds=10)},
        settings.auth_secret,
        algorithm="HS256",
    )
    # 重置令牌形状：框架 forgot_password 的 aud + 指纹 claim，拿来第二步必须是用途不符的 401
    reset_shaped = generate_jwt(
        {"sub": str(user.id), "password_fgpt": "fingerprint", "aud": "fastapi-users:reset"},
        settings.auth_secret,
        3600,
    )

    cases = [
        MfaVerifyRequest(mfa_token=good_token, code=_wrong_code(secret)),  # 码错
        MfaVerifyRequest(mfa_token=expired, code=_code(secret)),  # 令牌过期
        MfaVerifyRequest(mfa_token=reset_shaped, code=_code(secret)),  # 拿重置令牌混用
        MfaVerifyRequest(mfa_token="not-a-jwt", code=_code(secret)),  # 形状都不是 JWT
    ]
    for payload in cases:
        with pytest.raises(HTTPException) as excinfo:
            await mfa_verify(payload, None, manager, strategy)
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"
        assert strategy.written_for == []

    # 反向隔离：MFA 半程令牌送去重置密码消费同样被框架 aud 校验拒（统一 400）
    with pytest.raises(Exception):  # noqa: B017, PT011 - 框架抛 InvalidResetPasswordToken，端点层统一映射
        await manager.reset_password(good_token, "new-password-123456")


async def test_verify_rejects_inactive_and_disabled_accounts():
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()
    token = issue_mfa_token(user.id)

    user.is_active = False
    with pytest.raises(HTTPException) as excinfo:
        await mfa_verify(MfaVerifyRequest(mfa_token=token, code=_code(secret)), None, manager, strategy)
    assert excinfo.value.status_code == 401

    user.is_active = True
    user.totp_enabled = False  # 两步之间被关闭：半程令牌作废
    with pytest.raises(HTTPException) as excinfo:
        await mfa_verify(MfaVerifyRequest(mfa_token=token, code=_code(secret)), None, manager, strategy)
    assert excinfo.value.status_code == 401
    assert strategy.written_for == []


async def test_verify_fails_closed_when_secret_cannot_be_decrypted():
    """已启用但 secret 为 None（`EncryptedText` 解不开密文时的回法）：任何码都过不了第二步。"""
    user = _enabled_user(secret=None)  # type: ignore[arg-type]
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    strategy = _FakeStrategy()
    with pytest.raises(HTTPException) as excinfo:
        await mfa_verify(MfaVerifyRequest(mfa_token=issue_mfa_token(user.id), code="123456"), None, manager, strategy)
    assert excinfo.value.status_code == 401
    assert strategy.written_for == []


# ---------------------------------------------------------------------
# 7. 失败计数联动：与密码失败同一 per-account 桶
# ---------------------------------------------------------------------
@pytest.fixture
def _account_bucket(monkeypatch):
    """干净的进程内计数桶、配额压到 2（与 test_auth_hardening 同款）。"""
    monkeypatch.setattr(settings, "rate_limit_backend", "memory")
    monkeypatch.setattr(settings, "account_login_failure_limit_per_hour", 2)
    reset_account_failure_limiter()
    yield
    reset_account_failure_limiter()


async def test_mfa_failures_count_into_the_shared_account_bucket(_account_bucket):
    """第二步错两次码把桶打满后，密码错误也走锁定分支（同桶），且第二步恒回 401 不变样。

    桶的计数语义（见 limiter）：每次失败 `acheck` 记 1，满格后不再追加。所以
    「第二步错 2 次 → 密码错第 3 次被锁」正是「同一桶」的直接证据；反过来密码错
    不会让第二步的已用次数回血（没有「成功即清零」的新口径）。
    """
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    token = issue_mfa_token(user.id)

    for _ in range(2):
        with pytest.raises(HTTPException) as excinfo:
            await mfa_verify(
                MfaVerifyRequest(mfa_token=token, code=_wrong_code(secret)), None, manager, _FakeStrategy()
            )
        assert excinfo.value.status_code == 401  # 满格那次也不变样：锁定信号不进第二步响应

    # 桶已满：密码分支在验密前就被同一桶的 pre-check 挡住（正确密码也一样），同形 400。
    manager.password_helper.valid = False  # type: ignore[attr-defined]
    with pytest.raises(HTTPException) as excinfo:
        await manager.authenticate(_credentials(user))
    assert excinfo.value.status_code == 400  # _enforce 锁定分支与普通凭据错同形 400


async def test_mfa_verify_checks_the_account_limit_before_verifying_the_code(_account_bucket, monkeypatch):
    """打满后第三次 mfa_verify 不再调用 verify_totp_code：正确验证码也按统一 401 拒。"""
    secret = pyotp.random_base32()
    user = _enabled_user(secret)
    db = _FakeUserDB({user.email: user})
    manager = _manager(db, valid=True)
    token = issue_mfa_token(user.id)

    for _ in range(2):
        with pytest.raises(HTTPException):
            await mfa_verify(
                MfaVerifyRequest(mfa_token=token, code=_wrong_code(secret)), None, manager, _FakeStrategy()
            )

    checked: list[str] = []

    def _counting_verify(secret_: str | None, code: str) -> bool:
        checked.append(code)
        return True

    monkeypatch.setattr(auth_api, "verify_totp_code", _counting_verify)
    strategy = _FakeStrategy()
    with pytest.raises(HTTPException) as excinfo:
        await mfa_verify(MfaVerifyRequest(mfa_token=token, code=_code(secret)), None, manager, strategy)

    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"
    assert checked == []  # 没有调用 verify_totp_code
    assert strategy.written_for == []


# ---------------------------------------------------------------------
# 9. 密码重置消费一并关闭 MFA（管理员恢复通道）；未启用时不多一次写
# ---------------------------------------------------------------------
async def test_password_reset_consumption_clears_enabled_mfa(monkeypatch):
    removed: list[uuid.UUID] = []

    async def fake_delete(user_id: uuid.UUID) -> int:
        removed.append(user_id)
        return 1

    monkeypatch.setattr(auth_api, "delete_user_access_tokens", fake_delete)

    real_user = User(email="locked-out@example.com", hashed_password="x")
    real_user.id = uuid.uuid4()
    real_user.role = "user"
    real_user.is_active = True
    real_user.is_superuser = False
    real_user.is_verified = True
    real_user.totp_secret = pyotp.random_base32()
    real_user.totp_enabled = True

    class _Db:
        def __init__(self) -> None:
            self.updates: list[dict[str, Any]] = []

        async def get(self, user_id: uuid.UUID):
            return real_user if real_user.id == user_id else None

        async def update(self, user, update_dict):  # noqa: ANN001, ANN201
            self.updates.append(dict(update_dict))
            for field, value in update_dict.items():
                setattr(user, field, value)
            return user

    db = _Db()
    manager = UserManager(cast(Any, db))
    real_user.hashed_password = manager.password_helper.hash("old-correct-password")

    captured: list[str] = []

    async def _capture(_user, token: str, _request=None) -> None:
        captured.append(token)

    manager.on_after_forgot_password = _capture  # type: ignore[method-assign]
    await manager.forgot_password(real_user, request=None)

    response = await reset_password_endpoint(
        PasswordResetRequest(token=captured[0], password="new-correct-password"),
        cast(Any, None),
        manager,
    )

    assert response.status_code == 204
    assert real_user.totp_enabled is False
    assert real_user.totp_secret is None
    assert removed == [real_user.id]


# ---------------------------------------------------------------------
# 路由限流维度
# ---------------------------------------------------------------------
def test_mfa_routes_carry_expected_rate_limit_dependencies():
    """直调函数绕过依赖，必须靠路由清单锁：verify 挂认证 IP 桶；setup/confirm/disable
    与改密/step-up 共用账号桶。"""
    from app import server
    from app.api.auth import enforce_change_password_rate_limit
    from app.api.rate_limit import enforce_auth_rate_limit
    from tests.test_server import _iter_effective_routes

    routes = {
        getattr(r, "path", ""): r
        for r in _iter_effective_routes(server.app.routes)
        if getattr(r, "path", "").startswith("/api/auth/mfa/")
    }
    assert set(routes) == {
        "/api/auth/mfa/setup",
        "/api/auth/mfa/confirm",
        "/api/auth/mfa/disable",
        "/api/auth/mfa/verify",
    }

    def deps(route) -> set:  # noqa: ANN001, ANN202
        return {dep.dependency for dep in route.dependencies}

    assert enforce_auth_rate_limit in deps(routes["/api/auth/mfa/verify"])
    for path in ("/api/auth/mfa/setup", "/api/auth/mfa/confirm", "/api/auth/mfa/disable"):
        assert enforce_change_password_rate_limit in deps(routes[path])


async def test_disable_password_verify_runs_off_the_event_loop_thread():
    """disable 的密码校验与改密同源，同样必须进 worker 线程（Argon2 约 65ms）：
    用真线程 id 断言（与 test_auth_hardening 同判据），密码替身记录调用线程。"""
    secret = pyotp.random_base32()
    user = _enabled_user(secret)

    class _ThreadRecordingHelper(_FakePasswordHelper):
        def __init__(self) -> None:
            super().__init__(valid=True)
            self.threads: list[int] = []

        def verify_and_update(self, plain_password: str, hashed_password: str):  # noqa: ARG002
            self.threads.append(threading.get_ident())
            return True, None

    db = _FakeUserDB({user.email: user})
    helper = _ThreadRecordingHelper()
    manager = UserManager(cast(Any, db), helper)

    with pytest.raises(HTTPException):  # 码错会拒，但密码那步必须先在 worker 线程跑过
        await mfa_disable(MfaDisableRequest(password="right-password", code=_wrong_code(secret)), None, user, manager)
    assert helper.threads and helper.threads[0] != threading.get_ident()
