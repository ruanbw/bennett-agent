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


class _FakeSession:
    """只实现这三个端点用到的方法；`executed` 里能拿到原子守卫那条 UPDATE。"""

    def __init__(self, target: User | None, *, rowcount: int = 1) -> None:
        self.target = target
        self.rowcount = rowcount
        self.commits = 0
        self.rollbacks = 0
        self.executed: list[Any] = []
        self.refreshed: list[Any] = []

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
