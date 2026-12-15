"""管理动作审计：落库映射、best-effort 契约、三类写路径接线与查询端点。

零基础设施：不连真库。落库用假 session 断言字段映射；端点接线用既有
`test_admin_users._FakeSession` 直调路由函数 + monkeypatch 审计服务；
查询端点用假 session 断言过滤透传与分页形状，守卫按 `test_usage_ledger` 的
既有惯例（依赖挂载检查 + 匿名 401）。

核心契约只有两条：审计写失败绝不拖垮已成功的管理操作（CancelledError 除外），
以及 `changed_fields` 只存字段名——值（密钥、配置原文）一个字符都不进这张表。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import HTTPException

from app import server
from app.api import admin as admin_api
from app.db import AdminAudit
from app.schemas.admin import RoleUpdate, SystemConfigUpdate
from app.services.admin_audit import list_admin_audit, record_admin_audit
from app.services.model_service import provider_sync
from tests.test_admin_users import _FakeSession, make_user
from tests.test_server import _iter_effective_routes

# ---------------------------------------------------------------------
# 落库（record_admin_audit）
# ---------------------------------------------------------------------


class _CaptureSession:
    """只实现 record_admin_audit 用到的 add/commit，捕获插入行。"""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.added: list[AdminAudit] = []
        self.commits = 0
        self._fail_commit = fail_commit

    def add(self, row: AdminAudit) -> None:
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


async def _cancel() -> None:
    raise asyncio.CancelledError


async def test_record_admin_audit_maps_actor_target_and_field_names():
    """字段映射：actor/邮箱快照透传，target_id 的 UUID 转字符串存，
    changed_fields 只存字段名数组（调用方传的列表被复制一份落库）。"""
    session = _CaptureSession()
    actor_id, target_id = uuid.uuid4(), uuid.uuid4()
    changed = ["api_key", "base_url"]

    await record_admin_audit(
        actor_id,
        "admin@example.com",
        "provider.update",
        "provider",
        target_id,
        changed,
        ip="203.0.113.9",
        session_factory=_factory_for(session),
    )

    assert session.commits == 1
    assert len(session.added) == 1
    row = session.added[0]
    assert row.actor_user_id == actor_id
    assert row.actor_email == "admin@example.com"
    assert row.action == "provider.update"
    assert row.target_type == "provider"
    assert row.target_id == str(target_id)  # UUID 转字符串，与配置 key 同列
    assert row.changed_fields == ["api_key", "base_url"]
    assert row.changed_fields is not changed  # 复制：调用方后续改列表不影响已落行
    assert row.ip == "203.0.113.9"


async def test_record_admin_audit_allows_missing_actor_target_and_ip():
    """无操作者（环境变量引导/脚本）与无目标、取不到 IP 时照样留痕，两列为 NULL 而不是跳过。"""
    session = _CaptureSession()

    await record_admin_audit(None, None, "provider.create", "provider", None, [], session_factory=_factory_for(session))

    row = session.added[0]
    assert row.actor_user_id is None
    assert row.actor_email is None
    assert row.target_id is None
    assert row.changed_fields == []
    assert row.ip is None


async def test_record_admin_audit_swallows_commit_failure():
    """best-effort 契约：commit 抛错只记日志，绝不外抛——已成功的管理操作不能因此失败。"""
    session = _CaptureSession(fail_commit=True)

    await record_admin_audit(
        uuid.uuid4(),
        "a@example.com",
        "user.ban",
        "user",
        uuid.uuid4(),
        ["is_active"],
        session_factory=_factory_for(session),
    )

    assert len(session.added) == 1  # 试过插入（失败点在 commit）


async def test_record_admin_audit_swallows_session_open_failure():
    """连 session 都开不出来（库不可达）同样吞掉：失败点不在 commit 也不能外抛。"""

    def boom_factory():
        raise RuntimeError("connection refused")

    await record_admin_audit(
        uuid.uuid4(), None, "user.role", "user", uuid.uuid4(), ["role"], session_factory=boom_factory
    )


async def test_record_admin_audit_does_not_swallow_cancellation():
    """取消是例外：CancelledError 必须原样上抛，吞掉会破坏取消语义（与 usage_ledger 同契约）。"""
    session = _CaptureSession()
    session.commit = _cancel  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await record_admin_audit(
            uuid.uuid4(), None, "user.ban", "user", uuid.uuid4(), ["is_active"], session_factory=_factory_for(session)
        )


# ---------------------------------------------------------------------
# provider/model 接线：_log_provider_write 单点双写
# ---------------------------------------------------------------------


def _stub_provider_record(monkeypatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_record(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(provider_sync, "record_admin_audit", fake_record)
    return calls


async def test_log_provider_write_records_structured_audit_with_field_names_only(monkeypatch, caplog):
    """单点落库：action 拼成 `<target>.<action>`，changed 原样是字段名（api_key 在列里
    只说明凭据被动过，密钥值本身从不经过这个函数）；actor 的 UUID 透传、邮箱/IP 为 NULL。"""
    calls = _stub_provider_record(monkeypatch)
    actor_id, target_id = uuid.uuid4(), uuid.uuid4()

    with caplog.at_level("INFO", logger="app.services.model_service.provider_sync"):
        await provider_sync._log_provider_write(
            "create", target="provider", target_id=target_id, actor=actor_id, changed=["api_key", "base_url"]
        )

    # 文本日志仍在（双写不替代）
    assert "provider_write action=create" in " ".join(r.getMessage() for r in caplog.records)
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (actor_id, None, "provider.create", "provider", target_id, ["api_key", "base_url"])
    assert kwargs == {}
    # 只有字段名进审计：没有多出任何值列
    assert "sk-" not in str(args)  # 本用例构造里根本没有密钥值可进


async def test_log_provider_write_without_actor_records_null_actor(monkeypatch):
    """actor=None（脚本/内部调用）落 NULL 而不是不记：审计行仍有 action/target 先可追溯。"""
    calls = _stub_provider_record(monkeypatch)

    await provider_sync._log_provider_write(
        "sync", target="provider", target_id=uuid.uuid4(), actor=None, changed=["model_list"]
    )

    args, _kwargs = calls[0]
    assert args[0] is None and args[1] is None
    assert args[2] == "provider.sync"


async def test_delete_provider_path_records_audit(monkeypatch):
    """驱动一条真实写路径（delete_provider，仓储层打桩）：成功删除后审计被记录，
    changed_fields 为空数组而不是把目标值抄进来。"""
    calls = _stub_provider_record(monkeypatch)
    session = _CaptureSession()
    monkeypatch.setattr(provider_sync, "async_session_maker", _factory_for(session))

    async def fake_delete(_session: Any, _provider_id: uuid.UUID) -> bool:
        return True

    async def fake_mark(_session: Any) -> None:
        return None

    monkeypatch.setattr(provider_sync.provider_repo, "delete_provider", fake_delete)
    monkeypatch.setattr(provider_sync.provider_repo, "mark_registry_initialized", fake_mark)

    provider_id, actor_id = uuid.uuid4(), uuid.uuid4()
    assert await provider_sync.delete_provider(provider_id, actor=actor_id) is True

    assert session.commits == 1
    args, _kwargs = calls[0]
    assert args == (actor_id, None, "provider.delete", "provider", provider_id, [])


# ---------------------------------------------------------------------
# admin 端点接线：ban / unban / role / system_config
# ---------------------------------------------------------------------


def _stub_endpoint_record(monkeypatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_record(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(admin_api.admin_audit, "record_admin_audit", fake_record)
    return calls


def _stub_token_and_lease_side_effects(monkeypatch) -> None:
    async def fake_delete_tokens(_user_id: uuid.UUID) -> int:
        return 1

    async def fake_destroy_leases(_user_id: uuid.UUID) -> int:
        return 0

    monkeypatch.setattr(admin_api, "delete_user_access_tokens", fake_delete_tokens)
    monkeypatch.setattr("app.services.sandbox.reaper.destroy_leases_for_user", fake_destroy_leases)


async def test_ban_user_records_audit_row(monkeypatch):
    calls = _stub_endpoint_record(monkeypatch)
    _stub_token_and_lease_side_effects(monkeypatch)
    admin, target = make_user("admin"), make_user("user")

    await admin_api.ban_user(target.id, admin=admin, session=cast(Any, _FakeSession(target)))

    assert calls == [((admin.id, admin.email, "user.ban", "user", target.id, ["is_active"]), {})]


async def test_failed_ban_does_not_record_audit(monkeypatch):
    """被拒的封禁（封自己）没有发生写操作，不落审计行——审计只记成功的管理动作。"""
    calls = _stub_endpoint_record(monkeypatch)
    admin = make_user("admin")

    with pytest.raises(HTTPException) as exc:
        await admin_api.ban_user(admin.id, admin=admin, session=cast(Any, _FakeSession(make_user())))

    assert exc.value.status_code == 400
    assert calls == []


async def test_unban_user_records_audit_row(monkeypatch):
    calls = _stub_endpoint_record(monkeypatch)
    admin, target = make_user("admin"), make_user("user", active=False)

    await admin_api.unban_user(target.id, admin=admin, session=cast(Any, _FakeSession(target)))

    assert calls == [((admin.id, admin.email, "user.unban", "user", target.id, ["is_active"]), {})]


async def test_set_user_role_records_audit_row(monkeypatch):
    """角色真变更时落一行（只记字段名 role）；同角色幂等早返回没有变更，不落第二行。"""
    calls = _stub_endpoint_record(monkeypatch)
    _stub_token_and_lease_side_effects(monkeypatch)
    admin, target = make_user("superadmin"), make_user("user")
    session = _FakeSession(target)

    await admin_api.set_user_role(target.id, RoleUpdate(role="admin"), admin=admin, session=cast(Any, session))
    assert calls == [((admin.id, admin.email, "user.role", "user", target.id, ["role"]), {})]

    await admin_api.set_user_role(target.id, RoleUpdate(role="admin"), admin=admin, session=cast(Any, session))
    assert len(calls) == 1  # 幂等无变更：不重复落行


def _fake_request(host: str | None = "203.0.113.9") -> Any:
    return SimpleNamespace(client=SimpleNamespace(host=host) if host else None)


async def test_update_system_config_records_audit_with_client_ip_and_no_value(monkeypatch):
    """PUT 成功后落一行：target/changed 都是规范化后的配置 key，绝不含新值原文；
    ip 取端点的真实客户端地址。URL 里小写 key 也规范成注册表里的 key。"""
    calls = _stub_endpoint_record(monkeypatch)

    async def fake_set_value(_session: Any, key: str, _value: str, _actor_email: str) -> dict[str, Any]:
        return {"key": key, "field": key.lower(), "label": key, "help": "", "kind": "int", "value": 30}

    monkeypatch.setattr(admin_api.system_config_service, "set_value", fake_set_value)
    admin = make_user("admin")

    await admin_api.update_system_config(
        "chat_rate_limit_per_minute",
        SystemConfigUpdate(value="30"),
        _fake_request(),
        admin=admin,
        session=cast(Any, _FakeSession(None)),
    )

    assert calls == [
        (
            (
                admin.id,
                admin.email,
                "system_config.set",
                "system_config",
                "CHAT_RATE_LIMIT_PER_MINUTE",
                ["CHAT_RATE_LIMIT_PER_MINUTE"],
            ),
            {"ip": "203.0.113.9"},
        )
    ]
    # 新值原文不进审计的任何字段（changed/target 只放 key）
    _args, kwargs = calls[0]
    assert "30" not in str(kwargs["ip"])


async def test_update_system_config_without_request_client_records_null_ip(monkeypatch):
    """端点拿不到客户端地址（无 client）时 ip 落 NULL，不伪造。"""
    calls = _stub_endpoint_record(monkeypatch)

    async def fake_set_value(_session: Any, key: str, _value: str, _actor_email: str) -> dict[str, Any]:
        return {"key": key, "field": key.lower(), "label": key, "help": "", "kind": "int", "value": 30}

    monkeypatch.setattr(admin_api.system_config_service, "set_value", fake_set_value)

    await admin_api.update_system_config(
        "CHAT_RATE_LIMIT_PER_MINUTE",
        SystemConfigUpdate(value="30"),
        _fake_request(host=None),
        admin=make_user("admin"),
        session=cast(Any, _FakeSession(None)),
    )

    assert calls[0][1] == {"ip": None}


async def test_reset_system_config_records_audit_with_client_ip_and_no_value(monkeypatch):
    """DELETE 成功后与 PUT 对称落一行：action 是 system_config.reset，target/changed 都是
    规范化后的配置 key，ip 取端点的真实客户端地址；不记被清掉的原值。"""
    calls = _stub_endpoint_record(monkeypatch)
    cleared: list[str] = []

    async def fake_clear_value(_session: Any, key: str) -> None:
        cleared.append(key)

    monkeypatch.setattr(admin_api.system_config_service, "clear_value", fake_clear_value)
    admin = make_user("admin")

    response = await admin_api.reset_system_config(
        "chat_rate_limit_per_minute", _fake_request(), admin=admin, session=cast(Any, _FakeSession(None))
    )

    assert response.status_code == 204
    assert cleared == ["CHAT_RATE_LIMIT_PER_MINUTE"]
    assert calls == [
        (
            (
                admin.id,
                admin.email,
                "system_config.reset",
                "system_config",
                "CHAT_RATE_LIMIT_PER_MINUTE",
                ["CHAT_RATE_LIMIT_PER_MINUTE"],
            ),
            {"ip": "203.0.113.9"},
        )
    ]


async def test_rejected_system_config_write_does_not_record_audit(monkeypatch):
    """安全组配置对普通 admin 被拒（403）时没有发生写操作，不落审计行。"""
    calls = _stub_endpoint_record(monkeypatch)

    async def must_not_run(*_args: Any) -> Any:
        raise AssertionError("被拒时不应写配置")

    monkeypatch.setattr(admin_api.system_config_service, "set_value", must_not_run)

    with pytest.raises(HTTPException) as exc:
        await admin_api.update_system_config(
            "PERMISSION_CEILING",
            SystemConfigUpdate(value="read"),
            _fake_request(),
            admin=make_user("admin"),
            session=cast(Any, _FakeSession(None)),
        )

    assert exc.value.status_code == 403
    assert calls == []


# ---------------------------------------------------------------------
# 列表服务（list_admin_audit）：过滤在计数之前、时间窗半开、最新在前
# ---------------------------------------------------------------------


class _FakeScalars:
    def __init__(self, rows: list[AdminAudit]) -> None:
        self._rows = rows

    def all(self) -> list[AdminAudit]:
        return list(self._rows)


class _FakeListSession:
    """回放 scalar（总数）与 scalars（行），记录每条语句供断言过滤形状。"""

    def __init__(self, rows: list[AdminAudit], total: int) -> None:
        self._rows = rows
        self._total = total
        self.statements: list[Any] = []

    async def scalar(self, statement: Any) -> int:
        self.statements.append(statement)
        return self._total

    async def scalars(self, statement: Any) -> _FakeScalars:
        self.statements.append(statement)
        return _FakeScalars(self._rows)


def _audit_row(action: str = "user.ban") -> AdminAudit:
    row = AdminAudit(
        actor_user_id=uuid.uuid4(),
        actor_email="admin@example.com",
        action=action,
        target_type="user",
        target_id=str(uuid.uuid4()),
        changed_fields=["is_active"],
        ip="203.0.113.9",
        created_at=datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc),
    )
    row.id = 42
    return row


async def test_list_admin_audit_applies_filters_before_counting_and_paginates():
    row = _audit_row()
    session = _FakeListSession([row], total=1)
    actor_id, start = row.actor_user_id, datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 8, 1, tzinfo=timezone.utc)

    rows, total = await list_admin_audit(
        cast(Any, session),
        limit=10,
        offset=20,
        action="user.ban",
        target_type="user",
        actor_user_id=actor_id,
        start=start,
        end=end,
    )

    assert rows == [row] and total == 1
    assert len(session.statements) == 2
    for statement in session.statements:
        sql = str(statement.compile(compile_kwargs={"literal_binds": True})).lower()
        assert "admin_audit" in sql
        assert "user.ban" in sql, sql
        assert "user" in sql
        assert str(actor_id) in sql, sql
    rows_sql = str(session.statements[1].compile(compile_kwargs={"literal_binds": True})).lower()
    assert "created_at >=" in rows_sql and "created_at <" in rows_sql  # [start, end) 半开
    assert "order by" in rows_sql and "desc" in rows_sql  # 最新在前
    assert "limit" in rows_sql and "offset" in rows_sql


async def test_list_admin_audit_without_filters_has_no_where():
    session = _FakeListSession([], total=0)

    rows, total = await list_admin_audit(cast(Any, session), limit=50, offset=0)

    assert rows == [] and total == 0
    rows_sql = str(session.statements[1].compile(compile_kwargs={"literal_binds": True})).lower()
    assert "where" not in rows_sql


# ---------------------------------------------------------------------
# 查询端点 GET /api/admin/audit：透传、响应形状、守卫级别
# ---------------------------------------------------------------------


async def test_audit_endpoint_passes_filters_and_shapes_page(monkeypatch):
    row = _audit_row()
    calls: list[dict[str, Any]] = []

    async def fake_list(session: Any, **kwargs: Any) -> tuple[list[AdminAudit], int]:
        calls.append(kwargs)
        return [row], 7

    monkeypatch.setattr(admin_api.admin_audit, "list_admin_audit", fake_list)
    actor_id = uuid.uuid4()
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)

    response = await admin_api.list_admin_audit(
        action="user.ban",
        target_type="user",
        actor_user_id=actor_id,
        start=start,
        end=None,
        limit=5,
        offset=10,
        session=cast(Any, object()),
    )

    assert calls == [
        {
            "limit": 5,
            "offset": 10,
            "action": "user.ban",
            "target_type": "user",
            "actor_user_id": actor_id,
            "start": start,
            "end": None,
        }
    ]
    assert response.total == 7 and response.limit == 5 and response.offset == 10
    item = response.items[0]
    assert item.id == 42
    assert item.actor_email == "admin@example.com"  # 快照字段进响应
    assert item.changed_fields == ["is_active"]
    assert item.action == "user.ban"


def _dependant_calls(dependant: Any) -> list[Any]:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_dependant_calls(dep))
    return calls


def test_audit_route_carries_router_admin_guard_not_superadmin():
    """审计列表跟随 router 级 `current_admin`（与本组其他 GET 同级），不自升 superadmin：
    升了会让普通 admin 看不到自己刚被审计的操作记录，与整组后台的权限模型不一致。"""
    from app.services.auth import current_admin, current_superadmin

    (route,) = [
        route
        for route in _iter_effective_routes(server.app.routes)
        if getattr(route, "path", None) == "/api/admin/audit"
    ]
    calls = _dependant_calls(route.dependant)
    assert current_admin in calls
    assert current_superadmin not in calls


async def test_audit_endpoint_requires_login_anonymously():
    """匿名访问 401；带普通用户身份由 router 守卫给 403（同组端点的既有拒绝形状）。"""
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/admin/audit")
        assert response.status_code == 401

    from app.services.auth import current_admin

    with pytest.raises(HTTPException) as exc:
        await current_admin(user=make_user("user"))
    assert exc.value.status_code == 403


def test_system_config_put_does_not_expose_request_as_query_param():
    """`request: Request` 是注入参数，不该出现在 OpenAPI 里当查询参数——否则前端会
    误以为要传它、直调方按旧签名调用也会多出一个莫名其妙的参数。"""
    parameters = server.app.openapi()["paths"]["/api/admin/system-config/{key}"]["put"].get("parameters", [])
    assert "request" not in {parameter["name"] for parameter in parameters}
