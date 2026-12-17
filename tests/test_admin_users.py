"""管理员端点：封禁 / 解封 / 角色变更的规则锁（直接调用路由函数，不起 HTTP 服务）。

这三条是**全仓最容易造成不可恢复后果**的写操作：

- 封错人 = 对方立刻掉线且机器被回收；
- 降错人 = 后台可能永久无人可管（「最后一个超管」只能改库救回来）。

它们此前一条用例都没有（`tests/test_admin.py` 的 docstring 把「没有 HTTP 层测试」写成
刻意的现状），于是 `admin.py:442-462` 那条「计数与写入同一条 UPDATE」的守卫被改成
「先 count 再写」时 CI 全绿，而并发的 A、B 互降会让两个超管同时消失。

**零基础设施**：不连库、不起服务。`session` 是一个记录提交/回滚/执行的替身，
`delete_user_access_tokens` 与 `destroy_leases_for_user` 是 `monkeypatch` 掉的桩。
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from fastapi import HTTPException

from app.api import admin as admin_api
from app.db import User
from app.schemas.admin import RoleUpdate


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _KeyScalars:
    def __init__(self, keys: list[str]) -> None:
        self._keys = keys

    def all(self) -> list[str]:
        return list(self._keys)


class _FakeSession:
    """只实现这三个端点用到的方法；`executed` 里能拿到原子守卫那条 UPDATE。"""

    def __init__(
        self,
        target: User | None,
        *,
        rowcount: int = 1,
        attachment_keys: list[str] | None = None,
    ) -> None:
        self.target = target
        self.rowcount = rowcount
        self.commits = 0
        self.rollbacks = 0
        self.executed: list[Any] = []
        self.refreshed: list[Any] = []
        self.deleted: list[Any] = []
        self.scalar_statements: list[Any] = []
        self._attachment_keys = attachment_keys or []

    async def get(self, _model: Any, _user_id: uuid.UUID) -> User | None:
        return self.target

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def execute(self, statement: Any) -> _Result:
        self.executed.append(statement)
        return _Result(self.rowcount)

    async def refresh(self, obj: Any) -> None:
        self.refreshed.append(obj)

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    async def scalars(self, statement: Any) -> _KeyScalars:
        self.scalar_statements.append(statement)
        return _KeyScalars(self._attachment_keys)


def make_user(role: str = "user", *, active: bool = True, user_id: uuid.UUID | None = None) -> User:
    """造一个未落库的 `User`：`role_level` 是从 `role` 派生的，不需要数据库。"""
    user = User(
        email=f"{role}-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
    )
    user.id = user_id or uuid.uuid4()
    user.role = role
    user.is_active = active
    user.is_superuser = role == "superadmin"
    user.is_verified = True
    return user


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    """副作用都换成桩：删会话、拆机器都不该在单测里真的发生；审计落库同理
    （`record_admin_audit` 是 best-effort 真落库，不桩就会去连本机 Postgres）。
    审计行的字段/端点接线断言在 `tests/test_admin_audit.py`，这里只保证零基础设施。"""
    calls: dict[str, Any] = {"tokens": [], "leases": [], "audit": []}

    async def fake_delete_tokens(user_id: uuid.UUID) -> int:
        calls["tokens"].append(user_id)
        return 1

    async def fake_destroy_leases(user_id: uuid.UUID) -> int:
        calls["leases"].append(user_id)
        return 0

    async def fake_record_admin_audit(*args: Any, **kwargs: Any) -> None:
        calls["audit"].append((args, kwargs))

    monkeypatch.setattr(admin_api, "delete_user_access_tokens", fake_delete_tokens)
    monkeypatch.setattr("app.services.sandbox.reaper.destroy_leases_for_user", fake_destroy_leases)
    monkeypatch.setattr(admin_api.admin_audit, "record_admin_audit", fake_record_admin_audit)
    return calls


# ---------------------------------------------------------------------
# 封禁 / 解封
# ---------------------------------------------------------------------
async def test_admin_cannot_ban_themselves():
    admin = make_user("admin")
    session = _FakeSession(make_user())

    with pytest.raises(HTTPException) as exc:
        await admin_api.ban_user(admin.id, admin=admin, session=cast(Any, session))

    assert exc.value.status_code == 400
    assert "当前登录" in exc.value.detail
    assert session.commits == 0


async def test_ban_refuses_equal_and_higher_roles():
    """同级与更高一级都不能封：不然任意 admin 就能清掉超管。"""
    admin = make_user("admin")

    for target_role, expected in (("admin", "同级"), ("superadmin", "超级管理员")):
        session = _FakeSession(make_user(target_role))
        with pytest.raises(HTTPException) as exc:
            await admin_api.ban_user(uuid.uuid4(), admin=admin, session=cast(Any, session))
        assert exc.value.status_code == 400
        assert expected in exc.value.detail
        assert session.commits == 0


async def test_ban_normal_user_deactivates_and_revokes(_stubs):
    admin = make_user("admin")
    target = make_user("user")
    session = _FakeSession(target)

    result = await admin_api.ban_user(target.id, admin=admin, session=cast(Any, session))

    assert target.is_active is False
    assert session.commits == 1
    # 会话与机器必须一起失效：被改过的客户端否则还能用旧 token 与旧租约
    assert _stubs["tokens"] == [target.id]
    assert _stubs["leases"] == [target.id]
    assert result.id == target.id


async def test_unban_is_symmetric_with_ban():
    """解封的等级校验必须与封禁完全对称，否则任意 admin 都能把超管封掉再解封。"""
    admin = make_user("admin")

    for target_role in ("admin", "superadmin"):
        session = _FakeSession(make_user(target_role, active=False))
        with pytest.raises(HTTPException) as exc:
            await admin_api.unban_user(uuid.uuid4(), admin=admin, session=cast(Any, session))
        assert exc.value.status_code == 400
        assert session.commits == 0

    target = make_user("user", active=False)
    session = _FakeSession(target)
    await admin_api.unban_user(target.id, admin=admin, session=cast(Any, session))
    assert target.is_active is True
    assert session.commits == 1


async def test_ban_missing_user_is_404():
    admin = make_user("admin")

    with pytest.raises(HTTPException) as exc:
        await admin_api.ban_user(uuid.uuid4(), admin=admin, session=cast(Any, _FakeSession(None)))

    assert exc.value.status_code == 404


# ---------------------------------------------------------------------
# 角色变更
# ---------------------------------------------------------------------
async def test_role_change_rejects_self():
    admin = make_user("superadmin")
    session = _FakeSession(make_user("user"))

    with pytest.raises(HTTPException) as exc:
        await admin_api.set_user_role(
            admin.id,
            RoleUpdate(role="user"),
            admin=admin,
            session=cast(Any, session),
        )

    assert exc.value.status_code == 400
    assert "自己" in exc.value.detail


async def test_role_change_rejects_banned_target():
    admin = make_user("superadmin")
    session = _FakeSession(make_user("user", active=False))

    with pytest.raises(HTTPException) as exc:
        await admin_api.set_user_role(
            uuid.uuid4(),
            RoleUpdate(role="admin"),
            admin=admin,
            session=cast(Any, session),
        )

    assert exc.value.status_code == 400
    assert "解封" in exc.value.detail


async def test_role_change_is_idempotent_and_never_revokes_sessions(_stubs):
    """重复提交同一个角色不算错误，但也不该写库、不该踢人下线。"""
    admin = make_user("superadmin")
    target = make_user("admin")
    session = _FakeSession(target)

    await admin_api.set_user_role(target.id, RoleUpdate(role="admin"), admin=admin, session=cast(Any, session))

    assert session.commits == 0
    assert _stubs["tokens"] == []


def _role_update(session: _FakeSession) -> Any:
    """降级路径会先执行一条 advisory lock，再执行守卫 UPDATE；测试只关心后者。"""
    updates = [statement for statement in session.executed if str(statement).lstrip().upper().startswith("UPDATE")]
    assert len(updates) == 1, f"预期恰好一条 UPDATE，实际 {len(updates)} 条：{session.executed}"
    return updates[0]


async def test_demoting_the_last_superadmin_is_refused_by_the_atomic_guard(_stubs):
    """`rowcount == 0` 是「守卫拒绝」的唯一信号：必须回滚并给可读错误，而不是当成成功。

    守卫写成一条带子查询的 UPDATE（`remaining_superadmins > 1`）正是为了这个：先 count
    再写会让并发的两次降级都通过，后台从此无人可管。
    """
    admin = make_user("superadmin")
    target = make_user("superadmin")
    session = _FakeSession(target, rowcount=0)

    with pytest.raises(HTTPException) as exc:
        await admin_api.set_user_role(target.id, RoleUpdate(role="user"), admin=admin, session=cast(Any, session))

    assert exc.value.status_code == 400
    assert "最后一个" in exc.value.detail
    assert session.rollbacks == 1
    assert session.commits == 0
    # 没有真的改角色、也没有踢会话：守卫拒绝时对象状态必须原样（回滚之外还有一层保障）
    assert target.role == "superadmin"
    assert target.is_superuser is True
    assert session.refreshed == []
    assert len(session.executed) == 2
    assert "pg_advisory_xact_lock" in str(session.executed[0])
    assert _stubs["tokens"] == []


async def test_demoting_a_superadmin_sends_one_atomic_update(_stubs):
    """守卫必须是单条 UPDATE（含计数子查询），不能是「先 count 再写」。"""
    admin = make_user("superadmin")
    target = make_user("superadmin")
    session = _FakeSession(target, rowcount=1)

    await admin_api.set_user_role(target.id, RoleUpdate(role="user"), admin=admin, session=cast(Any, session))

    assert len(session.executed) == 2
    assert "pg_advisory_xact_lock" in str(session.executed[0])
    statement = _role_update(session)
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "UPDATE" in sql.upper()
    # 计数与写入在同一条语句里：子查询要出现在 UPDATE 的 WHERE 中
    assert "count(" in sql.lower(), sql

    # 谓词语义逐项锁死：写错方向（`> 1` → `> 0`）或换成别的列都不会被上面两条断言发现。
    where = str(statement.whereclause.compile(compile_kwargs={"literal_binds": True}))
    subquery = where[where.index("(SELECT") : where.rindex(")") + 1]
    assert "count(" in subquery.lower(), where
    # 计的是 role 而不是 is_superuser：后者是「admin 及以上」的镜像，拿它计数会把 admin 也算进来
    assert "role = 'superadmin'" in subquery, where
    # 阈值必须是 > 1：降到 > 0 会让最后一个超管也能被降级，后台从此无人可管
    assert where.rstrip().endswith("> 1"), where
    assert session.commits == 1
    assert target.id in _stubs["tokens"], "权限变更必须立刻失效旧会话"


async def test_promoting_a_user_writes_role_and_revokes_sessions(_stubs):
    admin = make_user("superadmin")
    target = make_user("user")
    session = _FakeSession(target)

    await admin_api.set_user_role(target.id, RoleUpdate(role="admin"), admin=admin, session=cast(Any, session))

    assert target.role == "admin"
    # `is_superuser` 是「admin 及以上」的镜像（`role_assignment`），不是「只有 superadmin」
    assert target.is_superuser is True
    assert session.commits == 1
    assert session.refreshed == [target]
    assert _stubs["tokens"] == [target.id]


async def test_security_group_config_requires_superadmin(monkeypatch):
    """最低一档 admin 不能在线收紧/放宽审批上限与登录限流。

    `PERMISSION_CEILING`、`AUTH_RATE_LIMIT_PER_MINUTE` 属于 operator 的决定；被攻陷的
    admin 账号不应该能单方面拆掉审批闸门。非安全组仍然对 admin 开放。
    """
    from app.schemas.admin import SystemConfigUpdate

    calls: list[str] = []

    async def fake_set_value(session, key, value, actor):
        calls.append(key)
        return {
            "key": key,
            "field": key.lower(),
            "label": key,
            "help": "",
            "kind": "str",
            "value": value,
        }

    monkeypatch.setattr(admin_api.system_config_service, "set_value", fake_set_value)
    admin = make_user("admin")
    superadmin = make_user("superadmin")
    payload = SystemConfigUpdate(value="read")

    with pytest.raises(HTTPException) as exc:
        await admin_api.update_system_config(
            "PERMISSION_CEILING", payload, cast(Any, None), admin=admin, session=cast(Any, _FakeSession(None))
        )
    assert exc.value.status_code == 403
    assert calls == []

    # 安全组之外的项不受影响（例如限流配额仍由 admin 维护）
    await admin_api.update_system_config(
        "CHAT_RATE_LIMIT_PER_MINUTE",
        SystemConfigUpdate(value="30"),
        cast(Any, None),
        admin=admin,
        session=cast(Any, _FakeSession(None)),
    )
    assert calls == ["CHAT_RATE_LIMIT_PER_MINUTE"]

    # superadmin 可以改安全组
    await admin_api.update_system_config(
        "PERMISSION_CEILING", payload, cast(Any, None), admin=superadmin, session=cast(Any, _FakeSession(None))
    )
    assert calls == ["CHAT_RATE_LIMIT_PER_MINUTE", "PERMISSION_CEILING"]


@pytest.mark.parametrize("key", ["AUTH_RATE_LIMIT_PER_MINUTE", "ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR"])
async def test_auth_throttle_config_requires_superadmin(monkeypatch, key):
    """认证限流与账号登录失败上限虽在「限流与配额」组，`=0` 等于关掉登录防爆破。

    它们和 `PERMISSION_CEILING` 一样是 operator 的决定：普通 admin 改不了，superadmin 可以。
    """
    from app.schemas.admin import SystemConfigUpdate

    calls: list[str] = []

    async def fake_set_value(session, key, value, actor):
        calls.append(key)
        return {
            "key": key,
            "field": key.lower(),
            "label": key,
            "help": "",
            "kind": "int",
            "value": value,
        }

    monkeypatch.setattr(admin_api.system_config_service, "set_value", fake_set_value)
    admin = make_user("admin")
    superadmin = make_user("superadmin")
    payload = SystemConfigUpdate(value="0")

    with pytest.raises(HTTPException) as exc:
        await admin_api.update_system_config(
            key, payload, cast(Any, None), admin=admin, session=cast(Any, _FakeSession(None))
        )
    assert exc.value.status_code == 403
    assert calls == []

    await admin_api.update_system_config(
        key, payload, cast(Any, None), admin=superadmin, session=cast(Any, _FakeSession(None))
    )
    assert calls == [key]


def test_config_catalog_marks_superadmin_only_items_for_the_admin_ui():
    """目录响应的 `superadmin_only` 必须与写入口的 403 判据同源（同一份 `requires_superadmin`）。

    漏标会让普通 admin 在「限流与配额」组里编辑两个认证限流项，填完点保存才收到 403；
    整个 security 组也要标上，前端的只读态与后端约束保持一致。
    """
    from app.api.admin import _config_item
    from app.config.system_config import SPECS

    items = {item.key: item for group in SPECS.values() for item in map(lambda spec: _config_item(spec), group)}
    for key in ("AUTH_RATE_LIMIT_PER_MINUTE", "ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR", "PERMISSION_CEILING"):
        assert items[key].superadmin_only is True, key
    assert items["CHAT_RATE_LIMIT_PER_MINUTE"].superadmin_only is False
    assert items["SANDBOX_CPU"].superadmin_only is False


# ---------------------------------------------------------------------
# 用户生命周期：建号 / 删号 / 重置链接签发
# ---------------------------------------------------------------------


class _FakeUserDb:
    """真实 `UserManager` 的替身后端：只实现建号用到的 get_by_email / create。

    用真实 manager 是刻意的：密码哈希断言（存的是 PasswordHelper 哈希不是明文）
    只有走真实 `UserManager.create` 才有意义，假 manager 自己 hash 一次等于自证。
    """

    def __init__(self, existing: User | None = None) -> None:
        self.existing = existing
        self.created_dicts: list[dict[str, Any]] = []

    async def get_by_email(self, _email: str) -> User | None:
        return self.existing

    async def create(self, user_dict: dict[str, Any]) -> User:
        self.created_dicts.append(dict(user_dict))
        user = User(email=user_dict["email"], hashed_password=user_dict["hashed_password"])
        user.id = uuid.uuid4()
        user.role = user_dict.get("role", "user")
        user.is_active = user_dict.get("is_active", True)
        user.is_superuser = user_dict.get("is_superuser", False)
        user.is_verified = user_dict.get("is_verified", False)
        return user


def _real_manager(db: _FakeUserDb) -> Any:
    from app.services.auth import UserManager

    return UserManager(cast(Any, db))


_STRONG_PASSWORD = "correct horse battery staple"


async def test_create_user_as_user_and_admin_with_hashed_password(_stubs):
    """超管可建 user（默认）与 admin；密码经真实 PasswordHelper 落库（哈希不是明文），
    safe=True 的字典里没有 password 明文键，审计只记字段名不含密码值。"""
    from app.schemas.admin import AdminUserCreate

    operator = make_user("superadmin")

    db = _FakeUserDb()
    session = _FakeSession(None)
    created = await admin_api.create_user(
        AdminUserCreate(email="new-user@example.com", password=_STRONG_PASSWORD),
        cast(Any, None),
        admin=operator,
        session=cast(Any, session),
        user_manager=_real_manager(db),
    )
    assert created.email == "new-user@example.com"
    assert created.role == "user"
    assert created.is_superuser is False
    assert created.is_verified is False  # 普通用户与注册同一语义：未验证
    assert session.commits == 1 and [user.id for user in session.refreshed] == [created.id]
    (created_dict,) = db.created_dicts
    assert "password" not in created_dict
    assert created_dict["hashed_password"] != _STRONG_PASSWORD
    assert created_dict["hashed_password"].startswith("$argon2id$")

    db2 = _FakeUserDb()
    created_admin = await admin_api.create_user(
        AdminUserCreate(email="new-admin@example.com", password=_STRONG_PASSWORD, role="admin"),
        cast(Any, None),
        admin=operator,
        session=cast(Any, _FakeSession(None)),
        user_manager=_real_manager(db2),
    )
    assert created_admin.role == "admin"
    assert created_admin.is_superuser is True  # >= admin 的镜像
    assert created_admin.is_verified is True  # 管理员一并记为已验证（role_assignment）

    # 两次建号各落一行审计，字段名只有 email/password/role，明文密码不在任何审计字段里
    assert [call[0][2] for call in _stubs["audit"]] == ["user.create", "user.create"]
    assert _stubs["audit"][0][0][5] == ["email", "password", "role"]
    assert _STRONG_PASSWORD not in repr(_stubs["audit"])


async def test_create_user_rejects_non_superadmin_operator():
    """建号与改角色同级：普通 admin 直调也拒绝（函数内纵深防御让直调可断言，
    HTTP 层还有 Depends(current_superadmin) 第一道）。"""
    from app.schemas.admin import AdminUserCreate

    with pytest.raises(HTTPException) as exc:
        await admin_api.create_user(
            AdminUserCreate(email="x@example.com", password=_STRONG_PASSWORD),
            cast(Any, None),
            admin=make_user("admin"),
            session=cast(Any, _FakeSession(None)),
            user_manager=_real_manager(_FakeUserDb()),
        )
    assert exc.value.status_code == 403


async def test_create_user_rejects_same_or_higher_role():
    """新角色等级必须低于操作者：HTTP 层 `superadmin` 已被 Literal 挡成 422，
    这里用绕过 schema 的入参验证函数内的等级兜底同样拒绝（400）。"""
    from pydantic import ValidationError

    from app.schemas.admin import AdminUserCreate

    with pytest.raises(ValidationError):
        AdminUserCreate(email="root2@example.com", password=_STRONG_PASSWORD, role="superadmin")  # type: ignore[arg-type]

    sneaky = cast(
        Any,
        type("P", (), {"email": "root2@example.com", "password": _STRONG_PASSWORD, "role": "superadmin"})(),
    )
    with pytest.raises(HTTPException) as exc:
        await admin_api.create_user(
            sneaky,
            cast(Any, None),
            admin=make_user("superadmin"),
            session=cast(Any, _FakeSession(None)),
            user_manager=_real_manager(_FakeUserDb()),
        )
    assert exc.value.status_code == 400
    assert "自身" in exc.value.detail


async def test_create_user_email_conflict_is_409(_stubs):
    """邮箱已存在 → 409（与模型创建重复同口径），且不落审计行。"""
    from app.schemas.admin import AdminUserCreate

    db = _FakeUserDb(existing=make_user("user"))
    with pytest.raises(HTTPException) as exc:
        await admin_api.create_user(
            AdminUserCreate(email="dup@example.com", password=_STRONG_PASSWORD),
            cast(Any, None),
            admin=make_user("superadmin"),
            session=cast(Any, _FakeSession(None)),
            user_manager=_real_manager(db),
        )
    assert exc.value.status_code == 409
    assert db.created_dicts == []
    assert _stubs["audit"] == []


async def test_create_user_weak_password_is_400(_stubs):
    """密码不达标（<12 位）→ 400 并带 validate_password 的原因，通过真实 manager 校验。"""
    from app.schemas.admin import AdminUserCreate

    with pytest.raises(HTTPException) as exc:
        await admin_api.create_user(
            AdminUserCreate(email="weak@example.com", password="short"),
            cast(Any, None),
            admin=make_user("superadmin"),
            session=cast(Any, _FakeSession(None)),
            user_manager=_real_manager(_FakeUserDb()),
        )
    assert exc.value.status_code == 400
    assert "12" in exc.value.detail
    assert _stubs["audit"] == []


class _FakeObjectStore:
    def __init__(self, fail_keys: Any = ()) -> None:
        self.deleted: list[str] = []
        self.fail_keys = set(fail_keys)

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        if key in self.fail_keys:
            raise RuntimeError("s3 down")


def _stub_object_store(monkeypatch, store: _FakeObjectStore) -> None:
    monkeypatch.setattr("app.services.storage.get_object_store", lambda: store)


async def test_delete_user_success_recycles_sandbox_then_deletes_objects(_stubs, monkeypatch):
    """admin 删 user：先回收沙箱（此时行还没删）→ 删行提交 → 删附件对象 → 撤会话 → 审计。"""
    admin, target = make_user("admin"), make_user("user")
    session = _FakeSession(target, attachment_keys=["attachments/a/1.png", "attachments/a/2.txt"])
    store = _FakeObjectStore()
    _stub_object_store(monkeypatch, store)

    sandbox_seen_deleted: list[Any] = []

    async def recording_destroy(user_id: uuid.UUID) -> int:
        sandbox_seen_deleted.append(list(session.deleted))
        return 1

    monkeypatch.setattr("app.services.sandbox.reaper.destroy_leases_for_user", recording_destroy)

    response = await admin_api.delete_user(target.id, admin=admin, session=cast(Any, session))

    assert response.status_code == 204
    assert sandbox_seen_deleted == [[]]  # 沙箱回收发生在删行之前
    assert session.deleted == [target]
    assert session.commits == 1
    assert store.deleted == ["attachments/a/1.png", "attachments/a/2.txt"]
    assert _stubs["tokens"] == [target.id]
    assert _stubs["audit"] == [((admin.id, admin.email, "user.delete", "user", target.id, []), {})]


async def test_delete_user_is_best_effort_for_attachment_objects(_stubs, monkeypatch):
    """某个附件对象删失败只记日志：删行已成功，其余对象照删，端点仍回 204。"""
    admin, target = make_user("admin"), make_user("user")
    session = _FakeSession(target, attachment_keys=["attachments/a/bad.png", "attachments/a/ok.png"])
    store = _FakeObjectStore(fail_keys={"attachments/a/bad.png"})
    _stub_object_store(monkeypatch, store)

    response = await admin_api.delete_user(target.id, admin=admin, session=cast(Any, session))

    assert response.status_code == 204
    assert session.deleted == [target]
    assert store.deleted == ["attachments/a/bad.png", "attachments/a/ok.png"]


async def test_delete_user_guards_self_peer_and_missing():
    """删自己 / 同级 / 更高级被对称规则拒绝（admin 删 admin、admin 删超管），不存在 404。"""
    admin = make_user("admin")

    session = _FakeSession(make_user("user"))
    with pytest.raises(HTTPException) as exc:
        await admin_api.delete_user(admin.id, admin=admin, session=cast(Any, session))
    assert exc.value.status_code == 400
    assert session.deleted == [] and session.commits == 0

    for target_role, expected in (("admin", "同级"), ("superadmin", "超级管理员")):
        session = _FakeSession(make_user(target_role))
        with pytest.raises(HTTPException) as exc:
            await admin_api.delete_user(uuid.uuid4(), admin=admin, session=cast(Any, session))
        assert exc.value.status_code == 400
        assert expected in exc.value.detail
        assert session.deleted == [] and session.commits == 0

    with pytest.raises(HTTPException) as exc:
        await admin_api.delete_user(uuid.uuid4(), admin=admin, session=cast(Any, _FakeSession(None)))
    assert exc.value.status_code == 404


def _delete_statement(session: _FakeSession) -> Any:
    deletes = [s for s in session.executed if str(s).lstrip().upper().startswith("DELETE")]
    assert len(deletes) == 1, f"预期恰好一条 DELETE，实际 {len(deletes)} 条：{session.executed}"
    return deletes[0]


async def test_delete_peer_superadmin_uses_atomic_last_admin_guard(_stubs, monkeypatch):
    """超管删另一个超管走原子守卫：同一把 advisory lock（与降级共用）+ 单条 DELETE
    带 count 子查询，`> 1` 谓词锁死后不留最后一个超管。"""
    _stub_object_store(monkeypatch, _FakeObjectStore())
    operator, target = make_user("superadmin"), make_user("superadmin")
    session = _FakeSession(target, rowcount=1)

    response = await admin_api.delete_user(target.id, admin=operator, session=cast(Any, session))

    assert response.status_code == 204
    assert session.deleted == []  # 超管路径不走 ORM delete，走原子 DELETE
    assert len(session.executed) == 2
    assert "pg_advisory_xact_lock" in str(session.executed[0])
    statement = _delete_statement(session)
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "DELETE" in sql.upper()
    assert "count(" in sql.lower(), sql
    where = str(statement.whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert "role = 'superadmin'" in where, where
    assert where.rstrip().endswith("> 1"), where
    assert session.commits == 1
    assert _stubs["leases"] == [target.id]
    assert _stubs["tokens"] == [target.id]


async def test_delete_last_superadmin_is_refused_and_rolls_back(_stubs, monkeypatch):
    """原子守卫 rowcount==0（只剩最后一个超管）：回滚 + 400，不删行、不删对象、不落审计。"""
    store = _FakeObjectStore()
    _stub_object_store(monkeypatch, store)
    operator, target = make_user("superadmin"), make_user("superadmin")
    session = _FakeSession(target, rowcount=0, attachment_keys=["attachments/a/1.png"])

    with pytest.raises(HTTPException) as exc:
        await admin_api.delete_user(target.id, admin=operator, session=cast(Any, session))

    assert exc.value.status_code == 400
    assert "最后一个" in exc.value.detail
    assert session.rollbacks == 1
    assert session.commits == 0
    assert session.deleted == []
    assert store.deleted == []
    assert _stubs["tokens"] == []
    assert _stubs["audit"] == []


async def test_reset_link_success_returns_framework_token_without_auditing_it(_stubs):
    """真实 manager 的 forgot_password 签发 JWT（框架路径）：响应带令牌与有效期，
    审计行只有动作名，令牌值不进审计。"""
    admin, target = make_user("admin"), make_user("user")
    session = _FakeSession(target)

    result = await admin_api.issue_password_reset_link(
        target.id,
        cast(Any, None),
        admin=admin,
        session=cast(Any, session),
        user_manager=_real_manager(_FakeUserDb()),
    )

    assert result.reset_token and result.reset_token.count(".") == 2  # JWT 三段式
    assert result.expires_in == 3600  # 框架默认 reset_password_token_lifetime_seconds
    assert len(_stubs["audit"]) == 1
    args, kwargs = _stubs["audit"][0]
    assert args == (admin.id, admin.email, "user.password_reset_link", "user", target.id, [])
    assert kwargs == {}
    assert result.reset_token not in repr((args, kwargs))


async def test_reset_link_refuses_banned_user_before_issuing(_stubs):
    """封禁账号拒绝签发（也登录不了，签发无意义）；与框架 UserInactive 同语义，
    但在签发前拦截，文案与改角色的「先解封」口径一致。"""
    admin = make_user("admin")
    banned = make_user("user", active=False)

    with pytest.raises(HTTPException) as exc:
        await admin_api.issue_password_reset_link(
            banned.id,
            cast(Any, None),
            admin=admin,
            session=cast(Any, _FakeSession(banned)),
            user_manager=_real_manager(_FakeUserDb()),
        )

    assert exc.value.status_code == 400
    assert "解封" in exc.value.detail
    assert _stubs["audit"] == []


async def test_reset_link_guards_self_peer_superadmin_and_missing():
    """封禁同级对称守卫：不能给自己、同级 admin、超管签发；不存在 404。
    超管 operator 给 admin 签发则放行（等级严格低于操作者）。"""
    admin = make_user("admin")

    session = _FakeSession(make_user("user"))
    with pytest.raises(HTTPException) as exc:
        await admin_api.issue_password_reset_link(
            admin.id,
            cast(Any, None),
            admin=admin,
            session=cast(Any, session),
            user_manager=_real_manager(_FakeUserDb()),
        )
    assert exc.value.status_code == 400

    for role in ("admin", "superadmin"):
        with pytest.raises(HTTPException) as exc:
            await admin_api.issue_password_reset_link(
                uuid.uuid4(),
                cast(Any, None),
                admin=admin,
                session=cast(Any, _FakeSession(make_user(role))),
                user_manager=_real_manager(_FakeUserDb()),
            )
        assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await admin_api.issue_password_reset_link(
            uuid.uuid4(),
            cast(Any, None),
            admin=admin,
            session=cast(Any, _FakeSession(None)),
            user_manager=_real_manager(_FakeUserDb()),
        )
    assert exc.value.status_code == 404

    result = await admin_api.issue_password_reset_link(
        uuid.uuid4(),
        cast(Any, None),
        admin=make_user("superadmin"),
        session=cast(Any, _FakeSession(make_user("admin"))),
        user_manager=_real_manager(_FakeUserDb()),
    )
    assert result.reset_token


def _route_dependant_calls(dependant: Any) -> list[Any]:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_route_dependant_calls(dep))
    return calls


def test_lifecycle_routes_carry_decided_guard_levels():
    """守卫级别锁死在路由依赖上：建号 = superadmin（与改角色同级），
    重置链接 = admin（与封禁同级、不升 superadmin）。直调函数绕过依赖，
    这一层由路由检查断言（与审计列表端点的既有惯例一致）。"""
    from app import server
    from app.services.auth import current_admin, current_superadmin
    from tests.test_server import _iter_effective_routes

    def find(path: str, method: str) -> Any:
        (route,) = [
            r
            for r in _iter_effective_routes(server.app.routes)
            if getattr(r, "path", None) == path and method in (getattr(r, "methods", None) or set())
        ]
        return route

    create_calls = _route_dependant_calls(find("/api/admin/users", "POST").dependant)
    assert current_superadmin in create_calls

    reset_calls = _route_dependant_calls(find("/api/admin/users/{user_id}/reset-link", "POST").dependant)
    assert current_admin in reset_calls
    assert current_superadmin not in reset_calls

    delete_calls = _route_dependant_calls(find("/api/admin/users/{user_id}", "DELETE").dependant)
    assert current_admin in delete_calls
    assert current_superadmin not in delete_calls


async def test_plain_user_is_forbidden_from_admin_guard():
    """普通用户在 HTTP 层由 router/current_admin 给 403（重置链接与删号同级）：
    直调 current_admin 断言该拒绝形状，与审计端点测试同一惯例。"""
    from app.services.auth import current_admin

    with pytest.raises(HTTPException) as exc:
        await current_admin(user=make_user("user"))
    assert exc.value.status_code == 403
