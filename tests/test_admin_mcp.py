"""管理端 MCP 连接测试端点（`POST /api/admin/mcp/test`）：纯探测的行为锁。

零基础设施：不连真实 MCP server、不用 DNS 判定上游——守卫放行与否靠 `monkeypatch`
到 `mcp_client.reject_unsafe_target`（与 `tests/test_mcp_client.py` 发现用例同一替身
点），工具列表靠 monkeypatch `mcp_client._list_server_tools` 给假返回。SSRF 用例是
例外：不换守卫，直接用真守卫对字面量元数据 IP 判定（不依赖 DNS），并断言列表函数
与 toolset 构造在拒绝前一次都没被调到。

被锁住的口径：
- 成功 200 + `ok=true`；连接失败/超时同提供商测试端点先例，200 + `ok=false` +
  类别短语，且上游异常原文/URL 凭据绝不回显；
- 目标被出站守卫拒（元数据地址）在建连之前 400；
- 非法形状与 stdio 型输入在 schema 层明确拒绝（422），不假装测了本地命令；
- 端点挂 `current_admin` 守卫（与配置写入同级），普通用户 403。
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import admin as admin_api
from app.config import settings
from app.db import User
from app.schemas.admin import McpTestRequest
from app.services.auth import current_admin
from app.tools import mcp_client


def make_user(role: str = "admin") -> User:
    """造一个未落库的 `User`：`role_level` 从 `role` 派生，不需要数据库。"""
    user = User(email=f"{role}-{uuid.uuid4().hex[:6]}@example.com", hashed_password="x")
    user.id = uuid.uuid4()
    user.role = role
    user.is_active = True
    user.is_superuser = role == "superadmin"
    user.is_verified = True
    return user


async def _allow_all(_url: str) -> None:
    return None


def _patch_list(monkeypatch, fake) -> list:
    calls: list = []

    async def _counting(toolset):
        calls.append(toolset)
        return await fake(toolset)

    monkeypatch.setattr(mcp_client, "_list_server_tools", _counting)
    return calls


# ---------------------------------------------------------------------
# 成功 / 截断
# ---------------------------------------------------------------------


async def test_mcp_test_success_maps_tool_names(monkeypatch):
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)
    before = settings.mcp_servers

    async def fake_list(_toolset):
        return [("echo", "Echo"), ("add", "Add")]

    calls = _patch_list(monkeypatch, fake_list)

    result = await admin_api.test_mcp_server(McpTestRequest(url="https://demo.example/mcp"), admin=make_user("admin"))

    assert result.ok is True
    assert result.tool_count == 2
    assert result.tools == ["echo", "add"]
    assert result.error is None
    assert len(calls) == 1
    # 纯探测：不改 MCP_SERVERS 配置（落库/重发现更不在这条路径上）。
    assert settings.mcp_servers == before


async def test_mcp_test_truncates_names_but_counts_all(monkeypatch):
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)

    async def fake_list(_toolset):
        return [(f"tool{i}", "") for i in range(150)]

    _patch_list(monkeypatch, fake_list)

    result = await admin_api.test_mcp_server(McpTestRequest(url="https://demo.example/mcp"), admin=make_user("admin"))

    assert result.ok is True
    assert result.tool_count == 150
    assert len(result.tools) == admin_api.MCP_TEST_MAX_TOOLS == 100
    assert result.tools[0] == "tool0"
    assert result.tools[-1] == "tool99"


# ---------------------------------------------------------------------
# 失败：类别短语，不回显上游原文/凭据（HTTP 200，同提供商 test 先例）
# ---------------------------------------------------------------------


async def test_mcp_test_connection_failure_does_not_echo_upstream_text(monkeypatch):
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)
    marker = "UPSTREAM-SECRET-MARKER-xyz"

    async def fake_list(_toolset):
        raise ConnectionError(f"{marker} dial failed for https://user:URL-SECRET@demo.example/mcp")

    _patch_list(monkeypatch, fake_list)

    result = await admin_api.test_mcp_server(
        McpTestRequest(url="https://user:URL-SECRET@demo.example/mcp"), admin=make_user("admin")
    )

    assert result.ok is False
    assert result.tool_count == 0
    assert result.tools == []
    assert result.error == "连接失败"
    payload = result.model_dump_json()
    assert marker not in payload
    assert "URL-SECRET" not in payload


async def test_mcp_test_timeout_is_a_short_category(monkeypatch):
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)
    monkeypatch.setattr(admin_api, "MCP_TEST_TIMEOUT_SECONDS", 0.01)

    async def fake_list(_toolset):
        await asyncio.sleep(5)
        return [("echo", "")]

    _patch_list(monkeypatch, fake_list)

    result = await admin_api.test_mcp_server(McpTestRequest(url="https://demo.example/mcp"), admin=make_user("admin"))

    assert result.ok is False
    assert result.error == "连接超时"
    assert result.tool_count == 0


# ---------------------------------------------------------------------
# SSRF：真守卫先拒，列表函数与 toolset 构造都不调
# ---------------------------------------------------------------------


async def test_mcp_test_rejects_metadata_target_before_listing(monkeypatch):
    async def fake_list(_toolset):
        return [("echo", "")]

    calls = _patch_list(monkeypatch, fake_list)
    built: list = []

    def fake_build(config, **_kwargs):
        built.append(config)
        raise AssertionError("目标被拒后不应构造 toolset")

    monkeypatch.setattr(mcp_client, "build_toolset", fake_build)

    with pytest.raises(HTTPException) as exc:
        await admin_api.test_mcp_server(
            McpTestRequest(url="http://user:URL-SECRET@169.254.169.254/latest/meta-data"),
            admin=make_user("admin"),
        )

    assert exc.value.status_code == 400
    assert "拒绝" in exc.value.detail
    assert "URL-SECRET" not in exc.value.detail
    assert calls == []
    assert built == []


async def test_mcp_test_build_failure_is_400_without_leaking(monkeypatch):
    """守卫放行后构造 toolset 才暴露的畸形地址：回 400 类别短语，不回显构造异常原文。"""
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)

    def fake_build(config, **_kwargs):
        raise ValueError("BUILD-SECRET-MARKER bad client url")

    monkeypatch.setattr(mcp_client, "build_toolset", fake_build)

    with pytest.raises(HTTPException) as exc:
        await admin_api.test_mcp_server(McpTestRequest(url="https://demo.example/mcp"), admin=make_user("admin"))

    assert exc.value.status_code == 400
    assert "BUILD-SECRET-MARKER" not in exc.value.detail


async def test_mcp_test_endpoint_parse_failure_is_400(monkeypatch):
    """直调绕过 schema 时，端点层复用的 `parse_server_spec` 校验仍把非法目标挡成 400。"""

    async def fake_list(_toolset):
        return [("echo", "")]

    calls = _patch_list(monkeypatch, fake_list)
    payload = McpTestRequest.model_construct(url="file:///etc/passwd")

    with pytest.raises(HTTPException) as exc:
        await admin_api.test_mcp_server(payload, admin=make_user("admin"))

    assert exc.value.status_code == 400
    assert calls == []


# ---------------------------------------------------------------------
# Schema：非法形状 / stdio 明确拒绝
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["", "   ", "example.com/mcp", "file:///etc/passwd", "ftp://example.com/mcp", "url:https://example.com/mcp"],
)
def test_mcp_test_request_rejects_bad_url_shapes(url):
    with pytest.raises(ValidationError):
        McpTestRequest(url=url)


def test_mcp_test_request_rejects_stdio_explicitly():
    """stdio 是本地命令执行不是网络探测：明确拒绝并点名，不假装测了。"""
    with pytest.raises(ValidationError) as exc:
        McpTestRequest(url="stdio:/usr/local/bin/my-mcp-server --port 8080")

    assert "stdio" in str(exc.value)

    # 用 `command` 字段冒充 stdio 输入同样拒绝（extra=forbid），不静默忽略。
    with pytest.raises(ValidationError):
        McpTestRequest(url="https://demo.example/mcp", command="/bin/true")  # type: ignore[call-arg]


def test_mcp_test_request_accepts_http_url_and_strips():
    assert McpTestRequest(url="  https://demo.example/mcp  ").url == "https://demo.example/mcp"
    assert McpTestRequest(url="http://127.0.0.1:8931/mcp").url == "http://127.0.0.1:8931/mcp"


# ---------------------------------------------------------------------
# 守卫：current_admin（与配置写入同级）
# ---------------------------------------------------------------------


def _dependant_calls(dependant) -> list:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_dependant_calls(dep))
    return calls


def test_mcp_test_route_carries_current_admin_guard():
    """守卫必须真的挂在路由上：直调路由函数的用例绕过依赖时帮不了这个忙。

    本端点会让服务进程主动外连管理员给的任意 URL，挂不上 `current_admin` 就等于
    给所有登录用户开任意 URL 探测口——这一层是唯一能发现这件事的地方。
    """
    routes = [route for route in admin_api.router.routes if getattr(route, "path", None) == "/api/admin/mcp/test"]
    assert len(routes) == 1
    assert current_admin in _dependant_calls(routes[0].dependant)


async def test_current_admin_rejects_plain_user():
    with pytest.raises(HTTPException) as exc:
        await current_admin(user=make_user("user"))
    assert exc.value.status_code == 403

    admin = make_user("admin")
    assert await current_admin(user=admin) is admin
