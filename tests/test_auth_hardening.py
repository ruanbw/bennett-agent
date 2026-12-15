"""登录/注册路径的加固锁（审计 `01-auth` 第 1/3/4/5 项）。

四条性质互相独立，失效时都不会让任何既有用例变红：

1. **Argon2 不在事件循环线程上跑**（登录校验、登录的假哈希、注册哈希三条路径）。断言用
   线程 id 而不是耗时：耗时在 CI 上不稳定，而「跑在哪个线程」是被测代码的直接后果。
2. **rehash-on-login 仍然落库**：这段主体是从框架复制过来的，升级后最容易悄悄丢的就是它。
3. **账号维度的失败上限**：IP 桶换个出口即绕过，分布式凭据填充只能按 `user.id` 拦；
   打满后下一次尝试在验密前就被拒，不再跑 Argon2——正确密码同样被挡。
4. **登录失败留痕**：日志只写邮箱摘要（不落明文），指标按 `reason` 分桶。

另有几条与会话存储直接相关的锁：会话库只按摘要查询、不允许回退到原文（最后一节），以及
`test_auth.py` 里的会话生命周期守卫。它们的共同判据是「读库能不能直接接管在线会话」——
这种情况下其余用例全绿也毫无意义，所以必须单独钉住。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi_users.exceptions import InvalidPasswordException, UserAlreadyExists
from fastapi_users_db_sqlalchemy.access_token import SQLAlchemyAccessTokenDatabase
from sqlalchemy.exc import IntegrityError

from app.api.rate_limit import RedisSlidingWindowLimiter
from app.config import settings
from app.db import session_cache
from app.db.models import user as user_module
from app.db.models.user import AccessToken, HashedAccessTokenDatabase, hash_access_token
from app.schemas.user import UserCreate
from app.services.auth import (
    AUTH_LOGIN_FAILURES_TOTAL,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    UserManager,
    get_account_failure_limiter,
    reset_account_failure_limiter,
)
from app.services.metrics import metrics


class _FakeUser:
    def __init__(self, *, email: str, hashed_password: str) -> None:
        self.id = uuid.uuid4()
        self.email = email
        self.hashed_password = hashed_password
        self.role = "user"


class _FakeUserDB:
    """只实现 `authenticate` / `create` 用到的三个方法。"""

    def __init__(self, users: dict[str, _FakeUser] | None = None) -> None:
        self.users = users or {}
        self.updates: list[tuple[object, dict]] = []
        self.created: list[dict] = []

    async def get_by_email(self, email: str):  # noqa: ANN201
        # 适配器的约定：找不到就返回 None（抛 `UserNotExists` 是 `UserManager.get_by_email` 的事）
        return self.users.get(email.lower())

    async def update(self, user, update_dict):  # noqa: ANN001, ANN201
        self.updates.append((user, update_dict))
        return user

    async def create(self, user_dict: dict):  # noqa: ANN201
        self.created.append(user_dict)
        return SimpleNamespace(
            id=uuid.uuid4(),
            role="user",
            email=user_dict["email"],
            hashed_password=user_dict["hashed_password"],
        )


class _FakePasswordHelper:
    """记录每次调用发生在哪个线程；返回值可控，避免真跑 Argon2（65ms × 用例数）。"""

    def __init__(self, *, valid: bool = False, rehash: str | None = None) -> None:
        self.valid = valid
        self.rehash = rehash
        self.verify_threads: list[int] = []
        self.hash_threads: list[int] = []

    def hash(self, password: str) -> str:
        self.hash_threads.append(threading.get_ident())
        return f"hashed::{password}"

    def verify_and_update(self, plain_password: str, hashed_password: str):  # noqa: ANN201, ARG002
        self.verify_threads.append(threading.get_ident())
        return self.valid, self.rehash


def _manager(*, valid: bool = False, rehash: str | None = None, user: _FakeUser | None = None):  # noqa: ANN202
    user = user or _FakeUser(email="victim@example.com", hashed_password="$argon2$fake")
    helper = _FakePasswordHelper(valid=valid, rehash=rehash)
    return UserManager(_FakeUserDB({user.email: user}), helper), helper


def _credentials(email: str = "victim@example.com", password: str = "wrong-password"):  # noqa: ANN202
    return SimpleNamespace(username=email, password=password)


# ---------------------------------------------------------------------
# 1. 哈希必须离开事件循环
# ---------------------------------------------------------------------
async def test_authenticate_verifies_password_in_a_worker_thread():
    """一次 Argon2 约 65ms 且占几十 MiB，跑在事件循环线程上等于让匿名请求卡住全站。"""
    manager, helper = _manager()

    result = await manager.authenticate(_credentials())

    assert result is None
    assert helper.verify_threads, "没有调用密码校验"
    assert helper.verify_threads[0] != threading.get_ident()


async def test_authenticate_unknown_email_hashes_in_a_worker_thread():
    """「邮箱不存在」时的假哈希同样不能在事件循环线程上跑，否则那条时间旁路缓解等于没做。"""
    helper = _FakePasswordHelper()
    manager = UserManager(_FakeUserDB(), helper)

    assert await manager.authenticate(_credentials(email="nobody@example.com")) is None

    assert helper.hash_threads, "没有跑假哈希"
    assert helper.hash_threads[0] != threading.get_ident()


async def test_create_hashes_password_in_a_worker_thread():
    manager, helper = _manager()

    created = await manager.create(UserCreate(email="new@example.com", password="a" * MIN_PASSWORD_LENGTH), safe=True)

    assert helper.hash_threads, "没有调用密码哈希"
    assert helper.hash_threads[0] != threading.get_ident()
    # 明文密码只在内存里过一遍，落库的是哈希
    assert "password" not in manager.user_db.created[0]
    assert created.hashed_password == f"hashed::{'a' * MIN_PASSWORD_LENGTH}"


# ---------------------------------------------------------------------
# 2. 复制的框架主体：rehash-on-login 不能丢
# ---------------------------------------------------------------------
async def test_authenticate_persists_rehashed_password():
    """上游生成的更强哈希必须落库；且直接写 `user_db`（走 `update` 会连带删掉该用户全部会话）。"""
    manager, _ = _manager(valid=True, rehash="$argon2$rehashed")

    user = await manager.authenticate(_credentials(password="right-password"))

    assert user is not None
    assert manager.user_db.updates == [(user, {"hashed_password": "$argon2$rehashed"})]


async def test_authenticate_does_not_touch_db_when_hash_is_current():
    manager, _ = _manager(valid=True, rehash=None)

    assert await manager.authenticate(_credentials(password="right-password")) is not None
    assert manager.user_db.updates == []


async def test_create_rejects_duplicate_email_before_hashing(monkeypatch):
    """查重必须发生在哈希之前：已存在的邮箱不该再白付一次 Argon2（注册路由自己补那一次）。"""
    user = _FakeUser(email="taken@example.com", hashed_password="$argon2$fake")
    manager, helper = _manager(user=user)

    with pytest.raises(UserAlreadyExists):
        await manager.create(UserCreate(email=user.email, password="a" * MIN_PASSWORD_LENGTH), safe=True)

    assert helper.hash_threads == []


async def test_create_maps_duplicate_email_integrity_error_to_user_already_exists():
    """并发注册的输家：get_by_email 查空后 INSERT 撞唯一索引，要变成 UserAlreadyExists。"""

    class _IntegrityErrorOnCreateUserDB(_FakeUserDB):
        async def create(self, user_dict: dict):  # noqa: ANN201
            raise IntegrityError(
                "INSERT INTO user ...", {}, Exception("duplicate key value violates unique constraint ix_user_email")
            )

    manager = UserManager(_IntegrityErrorOnCreateUserDB(), _FakePasswordHelper())

    with pytest.raises(UserAlreadyExists):
        await manager.create(UserCreate(email="race@example.com", password="a" * MIN_PASSWORD_LENGTH), safe=True)


async def test_create_normalises_email_and_rejects_case_variant_duplicate():
    """大小写变体要落到同一个键：否则 lower() 查重与原文唯一索引各说各话，能建出两份。"""
    manager, helper = _manager()
    password = "a" * MIN_PASSWORD_LENGTH

    created = await manager.create(UserCreate(email="MixedCase@Example.COM", password=password), safe=True)

    assert manager.user_db.created[0]["email"] == "mixedcase@example.com"
    assert created.email == "mixedcase@example.com"

    # 把落库行按小写键放进假库（真实 get_by_email 也是 lower 比对）
    manager.user_db.users[created.email] = created
    hashes_before = len(helper.hash_threads)
    with pytest.raises(UserAlreadyExists):
        await manager.create(UserCreate(email="MIXEDCASE@EXAMPLE.COM", password=password), safe=True)
    assert len(helper.hash_threads) == hashes_before  # 查重先拒，不白跑哈希


# ---------------------------------------------------------------------
# 3. 账号维度的失败上限（ASVS 2.2.1）
# ---------------------------------------------------------------------
@pytest.fixture
def _account_bucket(monkeypatch):
    """每个用例用一份干净的进程内计数桶：Redis 后端下键会跨用例残留，配额也不好压到 2。"""
    monkeypatch.setattr(settings, "rate_limit_backend", "memory")
    monkeypatch.setattr(settings, "account_login_failure_limit_per_hour", 2)
    reset_account_failure_limiter()
    yield
    reset_account_failure_limiter()


async def test_account_failures_beyond_limit_look_like_bad_credentials(_account_bucket):
    """按 IP 的桶换 IP 就绕过：单账号连续失败必须自己封顶。

    响应必须与未知邮箱一致（400 LOGIN_BAD_CREDENTIALS），不能回 429——否则「第 21 次
    变 429」本身就是邮箱存在性信号。
    """
    manager, _ = _manager()

    assert await manager.authenticate(_credentials()) is None
    assert await manager.authenticate(_credentials()) is None
    with pytest.raises(HTTPException) as excinfo:
        await manager.authenticate(_credentials())

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"


async def test_account_limit_does_not_leak_across_accounts(_account_bucket):
    """计数按 `user.id` 分桶：打满 A 的配额不能让 B 也登不上（否则就是可远程触发的账号锁死）。"""
    manager, _ = _manager()
    other = _FakeUser(email="other@example.com", hashed_password="$argon2$fake")
    manager.user_db.users[other.email] = other

    for _ in range(2):
        await manager.authenticate(_credentials())
    with pytest.raises(HTTPException):
        await manager.authenticate(_credentials())

    assert await manager.authenticate(_credentials(email=other.email)) is None


async def test_account_limit_blocks_the_next_attempt_before_verifying(_account_bucket):
    """打满之后下一次尝试在验密前直接拒绝：不再调用 verify_and_update，正确密码也挡。

    旧语义「只在失败分支计数，所以正确密码永远能登录」与封顶不相容：若先验完再查桶，
    每个猜测仍要付一次 Argon2。桶满 = 这个账号停止接受任何登录尝试。
    """
    manager, helper = _manager()
    assert await manager.authenticate(_credentials()) is None
    assert await manager.authenticate(_credentials()) is None
    assert len(helper.verify_threads) == 2

    helper.valid = True
    with pytest.raises(HTTPException) as excinfo:
        await manager.authenticate(_credentials(password="right-password"))

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"
    assert len(helper.verify_threads) == 2  # 没有再多跑一次 verify_and_update


async def test_account_limit_uses_the_shared_redis_bucket(monkeypatch):
    """生产默认 `RATE_LIMIT_BACKEND=redis`：配额必须真的落到共享存储上（进程内计数在
    多 worker 下会乘以实例数），且窗口是一小时而不是 IP 桶那个 60 秒。
    """
    monkeypatch.setattr(settings, "rate_limit_backend", "redis")
    monkeypatch.setattr(settings, "account_login_failure_limit_per_hour", 1)
    reset_account_failure_limiter()
    manager, _ = _manager()
    victim = _FakeUser(email="redis-bucket@example.com", hashed_password="$argon2$fake")
    manager.user_db.users[victim.email] = victim
    try:
        assert isinstance(get_account_failure_limiter(), RedisSlidingWindowLimiter)

        assert await manager.authenticate(_credentials(email=victim.email)) is None
        with pytest.raises(HTTPException) as excinfo:
            await manager.authenticate(_credentials(email=victim.email))

        assert excinfo.value.status_code == 400
        assert excinfo.value.detail == "LOGIN_BAD_CREDENTIALS"
    finally:
        reset_account_failure_limiter()


async def test_account_limit_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_backend", "memory")
    monkeypatch.setattr(settings, "account_login_failure_limit_per_hour", 0)
    reset_account_failure_limiter()
    manager, _ = _manager()
    try:
        for _ in range(10):
            assert await manager.authenticate(_credentials()) is None
    finally:
        reset_account_failure_limiter()


# ---------------------------------------------------------------------
# 4. 登录失败留痕
# ---------------------------------------------------------------------
async def test_login_failure_logs_digest_not_plaintext(caplog):
    """日志会被轮转/抓取/贴进工单：明文邮箱等于把用户清单抄一份出去，摘要足够串起同一账号。"""
    manager, _ = _manager()
    digest = hashlib.sha256(b"victim@example.com").hexdigest()[:8]

    with caplog.at_level(logging.WARNING, logger="app.services.auth"):
        await manager.authenticate(_credentials())

    messages = [record.getMessage() for record in caplog.records]
    assert any(f"email_hash={digest}" in message and "reason=wrong_password" in message for message in messages)
    assert not any("victim@example.com" in message for message in messages)


async def test_login_failure_is_counted_with_reason_label():
    manager, _ = _manager()
    before = metrics.counter_value(AUTH_LOGIN_FAILURES_TOTAL, reason="wrong_password")

    await manager.authenticate(_credentials())

    assert metrics.counter_value(AUTH_LOGIN_FAILURES_TOTAL, reason="wrong_password") == before + 1


async def test_unknown_email_failure_is_a_separate_reason():
    """`unknown_email` 与 `wrong_password` 必须分开：前者是枚举探测，后者是猜密码。"""
    helper = _FakePasswordHelper()
    manager = UserManager(_FakeUserDB(), helper)
    before = metrics.counter_value(AUTH_LOGIN_FAILURES_TOTAL, reason="unknown_email")

    await manager.authenticate(_credentials(email="nobody@example.com"))

    assert metrics.counter_value(AUTH_LOGIN_FAILURES_TOTAL, reason="unknown_email") == before + 1


# ---------------------------------------------------------------------
# 5. 密码长度上下限（ASVS 2.1.1 / 2.1.2）
# ---------------------------------------------------------------------
def test_password_length_bounds_follow_asvs():
    """12 是 ASVS 2.1.1 的下限；128 是 2.1.2 允许的上限（改密入参也是 128，两侧必须一致）。"""
    assert MIN_PASSWORD_LENGTH == 12
    assert MAX_PASSWORD_LENGTH == 128


@pytest.mark.parametrize(
    ("password", "expected_reason"),
    [
        ("a" * (MIN_PASSWORD_LENGTH - 1), f"密码至少需要 {MIN_PASSWORD_LENGTH} 个字符"),
        ("a" * (MAX_PASSWORD_LENGTH + 1), f"密码最多 {MAX_PASSWORD_LENGTH} 个字符"),
    ],
)
async def test_validate_password_enforces_length_bounds(password, expected_reason):
    manager, _ = _manager()

    with pytest.raises(InvalidPasswordException) as excinfo:
        await manager.validate_password(password, user=None)

    assert excinfo.value.reason == expected_reason


@pytest.mark.parametrize("length", [MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH])
async def test_validate_password_accepts_boundary_lengths(length):
    manager, _ = _manager()

    await manager.validate_password("a" * length, user=None)


# ---------------------------------------------------------------------
# 6. 会话库只按摘要查询（不允许明文回退）
# ---------------------------------------------------------------------


class _FakeAccessTokenTable:
    """`accesstoken` 访问器的替身：`rows` 的键就是库里 `token` 列的**字面值**。

    刻意不建表、不连库：本节的判据是「按哪个值去查」，而真库只会把「查了两次」这件事
    藏在 SQL 日志里。这里把每次查询的入参原样记下来，回退分支一出现就会多一条记录。
    """

    def __init__(self, rows: dict[str, SimpleNamespace]) -> None:
        self.rows = rows
        self.queries: list[str] = []

    async def get_by_token(self, token: str, max_age=None):  # noqa: ANN001, ANN201
        self.queries.append(token)
        row = self.rows.get(token)
        if row is None:
            return None
        # 与基类语义保持一致：`max_age` 是「最早可接受的 created_at」
        if max_age is not None and row.created_at < max_age:
            return None
        return row


def _token_row(token: str, *, age_seconds: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        token=token,
        user_id=uuid.uuid4(),
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
    )


@pytest.fixture
def _token_db(monkeypatch):
    """把 `super().get_by_token` 换成替身，并把 Redis 缓存短路掉（不连真库/真 Redis）。"""

    async def _cache_miss(_key: str):  # noqa: ANN202
        """撤销检查 + 缓存读合成一次：这几条用例关心的是「按哪个值查库」，钉成未命中且未撤销。"""
        return (False, None)

    async def _backfill_ok(_key, _row) -> bool:  # noqa: ANN001
        return True

    def _install(rows: dict[str, SimpleNamespace]):  # noqa: ANN202
        table = _FakeAccessTokenTable(rows)
        # 我们调用的 `super().get_by_token` 在运行期解析到基类属性，所以替换基类即可生效
        monkeypatch.setattr(SQLAlchemyAccessTokenDatabase, "get_by_token", table.get_by_token)
        monkeypatch.setattr(user_module, "_session_cache_get_checked", _cache_miss)
        monkeypatch.setattr(user_module, "_session_cache_backfill", _backfill_ok)
        return table, HashedAccessTokenDatabase(None, AccessToken)

    return _install


async def test_plaintext_row_is_rejected(_token_db):
    """历史明文行（`token` 列 == 原始 token）必须失效。

    留着它，读过库的人就拿着 cookie 本身直接登录——而 cookie 是 HttpOnly 也挡不住
    「先读库再回放」。这些会话被一次性踢下线是刻意的：重新登录一次远好于「读库即接管」。
    """
    raw = "5xQ7-historical-plaintext-token"
    table, db = _token_db({raw: _token_row(raw)})

    assert await db.get_by_token(raw) is None
    # 只按摘要查过一次，没有拿原文再回源一次（回退分支的特征就是多这一条查询）
    assert table.queries == [hash_access_token(raw)]


async def test_digest_row_is_found_by_raw_token(_token_db):
    """正常路径不受影响：库里存摘要，cookie 里是原文，查询时先摘要再匹配。"""
    raw = "5xQ7-live-token"
    digest = hash_access_token(raw)
    table, db = _token_db({digest: _token_row(digest)})

    row = await db.get_by_token(raw)

    assert row is not None
    assert row.token == digest
    assert table.queries == [digest]


async def test_stored_digest_cannot_be_replayed_as_cookie(_token_db):
    """把库里读到的摘要当 cookie 发来不能命中——这正是必须删掉明文回退的理由。

    摘要是 43 字符 base64url，和 `secrets.token_urlsafe()` 的产物同形状；有了「原文再查一次」，
    第一步 `sha256(摘要)` 查不中、第二步原文正好等于库里的值，于是读库 = 接管在线会话。
    """
    raw = "5xQ7-token-whose-digest-leaked"
    digest = hash_access_token(raw)
    table, db = _token_db({digest: _token_row(digest)})

    assert len(digest) == 43  # 与 `secrets.token_urlsafe()` 的取值形状一致，才谈得上混淆
    assert await db.get_by_token(digest) is None
    # 摘要被再摘要一次后查不中，且没有回退到「拿摘要原文查一次」
    assert table.queries == [hash_access_token(digest)]

    # 同一个库、同一行，真正的原始 token 依然能登进它的会话
    assert await db.get_by_token(raw) is not None


async def test_expired_digest_row_is_still_filtered(_token_db):
    """`max_age` 必须继续传下去：删掉回退分支顺手漏掉它，等于会话永不过期。"""
    raw = "5xQ7-stale-token"
    digest = hash_access_token(raw)
    _, db = _token_db({digest: _token_row(digest, age_seconds=3600)})

    assert await db.get_by_token(raw, max_age=datetime.now(timezone.utc) - timedelta(seconds=60)) is None
    # 同一个 max_age 对新鲜行仍是命中，确认上面那条 None 来自过期而不是查询写错
    _, fresh_db = _token_db({digest: _token_row(digest, age_seconds=1)})

    assert await fresh_db.get_by_token(raw, max_age=datetime.now(timezone.utc) - timedelta(seconds=60)) is not None


# ---------------------------------------------------------------------
# 7. 撤销之后不许被「迟到的回填」复活（登出/改密立即生效）
# ---------------------------------------------------------------------


class _MemoryRedis:
    """会话缓存用到的四个命令的内存替身：不连 Redis，也能断言「先写标记、后删键」的顺序。"""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}
        self.calls: list[str] = []

    async def get(self, key: str):  # noqa: ANN201
        self.calls.append(f"get {key}")
        return self.values.get(key)

    async def set(self, key: str, value, ex: int | None = None, nx: bool = False) -> bool | None:  # noqa: ANN001
        self.calls.append(f"{'setnx' if nx else 'set'} {key}")
        if nx and key in self.values:
            return None
        self.values[key] = value if isinstance(value, bytes) else str(value).encode()
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def delete(self, key: str) -> int:
        self.calls.append(f"delete {key}")
        self.ttls.pop(key, None)
        return 1 if self.values.pop(key, None) is not None else 0

    async def exists(self, key: str) -> int:
        self.calls.append(f"exists {key}")
        return 1 if key in self.values else 0


@pytest.fixture
def _memory_redis(monkeypatch):
    """打开会话缓存并把 `get_redis()` 换成内存替身（全程不连真 Redis）。"""
    redis = _MemoryRedis()
    monkeypatch.setattr(settings, "redis_session_cache_enabled", True)
    monkeypatch.setattr("app.services.redis_client.get_redis", lambda: redis)
    return redis


def _session_key(digest: str) -> str:
    return f"{settings.redis_key_prefix}:session:{digest}"


class _RacingTokenTable:
    """库读得**成功**，但在返回结果之前用户刚好完成了撤销（登出 / 改密删行）。"""

    def __init__(self, rows: dict[str, SimpleNamespace], on_read) -> None:  # noqa: ANN001
        self.rows = rows
        self.on_read = on_read
        self.queries: list[str] = []

    async def get_by_token(self, token: str, max_age=None):  # noqa: ANN001, ANN201
        self.queries.append(token)
        row = self.rows.get(token)
        if self.on_read is not None:
            await self.on_read()
        return row


async def test_a_late_backfill_cannot_resurrect_a_revoked_session(monkeypatch, _memory_redis):
    """时序「读库成功 → 撤销 → 回填」：撤销必须立即生效，而不是等缓存 TTL（默认 60 秒）。

    真实路径：`get_by_token` 缓存 miss → 回源库拿到行（`await`）→ 此刻用户登出/改密，删行并把
    缓存键原子替换成墓碑 → 本次请求接着回填。`SET NX` 因为墓碑而失败，再 GET 看到墓碑，于是
    拒绝本次会话。「登出立即生效」不再有 60 秒窗口。
    """
    raw = "5xQ7-token-being-revoked"
    digest = hash_access_token(raw)

    async def _revoke_now() -> None:
        # 登出/改密删库行之后做的正是这一句：用墓碑原子替换缓存键。
        await session_cache._session_cache_delete(digest)

    table = _RacingTokenTable({digest: _token_row(digest)}, on_read=_revoke_now)
    monkeypatch.setattr(SQLAlchemyAccessTokenDatabase, "get_by_token", table.get_by_token)
    db = HashedAccessTokenDatabase(None, AccessToken)

    assert await db.get_by_token(raw) is None
    # 关键断言：键上是墓碑，而不是会话行——迟到回填被 NX + 墓碑判断挡住了
    key = _session_key(digest)
    assert _memory_redis.values[key] == session_cache._REVOKED_VALUE
    # 墓碑必须比缓存活得久，否则「墓碑先过期 + 又一次迟到回填」= 洞还在
    assert _memory_redis.ttls[key] >= settings.redis_session_cache_ttl_seconds
    # 回填确实尝试过 SET NX（正常路径一个 RTT），失败后才 GET 区分墓碑与有效行
    assert f"setnx {key}" in _memory_redis.calls

    # 后续请求同样直接失败，且不再回源数据库（墓碑已经足够）
    assert await db.get_by_token(raw) is None
    assert table.queries == [digest]


async def test_a_revoked_tombstone_beats_a_cached_hit(monkeypatch, _memory_redis):
    """缓存行还在时，撤销必须原子替换它；命中路径只读一次就能判出「已撤销」。

    否则「撤销」只等于「删缓存键」：删键失败或传播延迟的那一刻，已登出的会话又从缓存里被取出来用了。
    """
    raw = "5xQ7-token-with-stale-cache-entry"
    digest = hash_access_token(raw)
    await session_cache._session_cache_set(digest, _token_row(digest))
    # 撤销直接覆盖同一个键（不是「另写标记 + 删键」两步）
    await session_cache._session_cache_delete(digest)

    async def _must_not_be_read(token, max_age=None):  # noqa: ANN001, ANN202
        raise AssertionError("撤销之后不该再回源数据库")

    monkeypatch.setattr(SQLAlchemyAccessTokenDatabase, "get_by_token", _must_not_be_read)
    db = HashedAccessTokenDatabase(None, AccessToken)

    assert await db.get_by_token(raw) is None
    assert _memory_redis.values[_session_key(digest)] == session_cache._REVOKED_VALUE


async def test_a_cache_hit_costs_exactly_one_redis_round_trip(monkeypatch, _memory_redis):
    """命中路径只能有一次 GET：撤销检查与缓存读合成一次，TTFT 前少一个 RTT。

    锁的是「一次往返」而不是墙钟耗时——Redis 本地/远程差几个数量级，但往返次数是代码性质。
    """
    raw = "5xQ7-token-cache-hit"
    digest = hash_access_token(raw)
    await session_cache._session_cache_set(digest, _token_row(digest))
    _memory_redis.calls.clear()

    async def _must_not_be_read(token, max_age=None):  # noqa: ANN001, ANN202
        raise AssertionError("缓存命中不该回源数据库")

    monkeypatch.setattr(SQLAlchemyAccessTokenDatabase, "get_by_token", _must_not_be_read)
    db = HashedAccessTokenDatabase(None, AccessToken)

    assert await db.get_by_token(raw) is not None
    assert _memory_redis.calls == [f"get {_session_key(digest)}"]


async def test_a_cache_hit_older_than_max_age_is_rejected(monkeypatch, _memory_redis):
    """缓存命中也要按 `max_age` 过滤：调短 SESSION_LIFETIME_SECONDS 后不能靠缓存 TTL 续命。"""
    raw = "5xQ7-token-expired-cache-hit"
    digest = hash_access_token(raw)
    await session_cache._session_cache_set(digest, _token_row(digest, age_seconds=3600))

    async def _must_not_be_read(token, max_age=None):  # noqa: ANN001, ANN202
        raise AssertionError("过期缓存命中不该回源数据库")

    monkeypatch.setattr(SQLAlchemyAccessTokenDatabase, "get_by_token", _must_not_be_read)
    db = HashedAccessTokenDatabase(None, AccessToken)
    max_age = datetime.now(timezone.utc) - timedelta(seconds=60)

    assert await db.get_by_token(raw, max_age=max_age) is None

    # 同一个 max_age 对新鲜缓存行仍是命中，确认上面那条 None 来自过期而不是一律拒绝
    fresh_raw = "5xQ7-token-fresh-cache-hit"
    fresh_digest = hash_access_token(fresh_raw)
    await session_cache._session_cache_set(fresh_digest, _token_row(fresh_digest, age_seconds=1))

    assert await db.get_by_token(fresh_raw, max_age=max_age) is not None


async def test_backfill_does_not_overwrite_a_valid_entry(monkeypatch, _memory_redis):
    """两个请求同时回填同一会话：先写的那份有效，后到的 NX 失败后看到有效行，仍可继续用。

    这条锁的是「NX 失败 = 已撤销」这个误判：键上可能只是另一个请求刚回填的同一会话。
    区分方式是失败后再 GET 一次，只有墓碑才拒绝。
    """
    raw = "5xQ7-token-concurrent-backfill"
    digest = hash_access_token(raw)
    first, second = _token_row(digest), _token_row(digest)

    assert await session_cache._session_cache_backfill(digest, first) is True
    assert await session_cache._session_cache_backfill(digest, second) is True

    # 先写的那份没有被覆盖（NX）
    import json

    payload = json.loads(_memory_redis.values[_session_key(digest)])
    assert payload["user_id"] == str(first.user_id)


async def test_legacy_set_cannot_overwrite_a_revocation_tombstone(monkeypatch, _memory_redis):
    """兼容导出名 `_session_cache_set` 也必须走 NX：否则任何一次误用都会把已删会话写回来。"""
    raw = "5xQ7-token-legacy-set"
    digest = hash_access_token(raw)
    await session_cache._session_cache_delete(digest)

    await session_cache._session_cache_set(digest, _token_row(digest))

    assert _memory_redis.values[_session_key(digest)] == session_cache._REVOKED_VALUE
