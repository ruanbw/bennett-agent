"""管理端 MCP 按需重发现（`POST /api/admin/mcp/rediscover`）与配置变更自动触发的行为锁。

零基础设施：假上游是 monkeypatch `mcp_client._list_server_tools` 按 toolset id 给假工具
（与 `test_admin_mcp.py` 同一替身点）；出站守卫默认 monkeypatch 放行（守卫判定本身由
`test_mcp_client.py` 第 6 组覆盖），被拦用例单独换成抛错的守卫。自动触发用例给
`system_config_service.set_value`/`clear_value` 配假 session，monkeypatch 掉
`mcp_client.rediscover_mcp_tools` 数调用次数。

被锁住的口径：
- 成功（全部 server 可达）：新一代注册表换上、逐 server 结果与工具总数正确；
- 配置解析失败（启动时会掀翻进程的那种错误）：旧注册表整代保留、`ok=false`、
  `installed=false`，且声明原文/凭据不回显；
- 部分失败：`ok=false` 但 `installed=true`（其余工具生效），失败 server 只报类别短语；
- 已有一次在发现：第二次直接得「正在发现中」，不排队；
- 总超时：旧注册表保留；出站被拦的 server 对外只报「出站地址被拒绝」，不回显守卫细节；
- 同进程 `set_value`/`clear_value` 改 `MCP_SERVERS` 后后台重发现被安排（替身被调），
  改其它配置不触发；
- 端点挂 `current_admin` 守卫（与 `mcp/test` 同级）；注册表条目不再标 `restart_required`。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.api import admin as admin_api
from app.config import settings
from app.config.system_config import SPEC_BY_KEY
from app.db import User
from app.services import system_config_service as config_service
from app.services.auth import current_admin
from app.tools import mcp_client
from app.tools.mcp_client import McpRediscoveryResult, McpRegistry, McpServerConfig, McpToolInfo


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


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """MCP 配置与注册中心都是进程级的，不隔离会跨用例串味（同 `test_mcp_client.py`）。"""
    monkeypatch.setattr(settings, "mcp_servers", "")
    monkeypatch.setattr(settings, "mcp_tool_timeout_seconds", 30.0)
    monkeypatch.setattr(mcp_client, "reject_unsafe_target", _allow_all)
    mcp_client.reset_mcp_registry()
    yield
    # 先把声明恢复为空再重建：解析失败用例留下的坏声明会让 _build_registry 直接抛错。
    settings.mcp_servers = ""
    mcp_client.reset_mcp_registry()


def _install_old_registry(monkeypatch) -> McpRegistry:
    """先装一代已发现的旧注册表：断言换代/保留都拿它作参照（身份即一代）。"""
    old = McpRegistry(configs=[McpServerConfig(name="old", url="https://old.example/mcp")])
    old._toolsets = []  # 不真连：只作参照系
    old._discovered = [McpToolInfo(server="old", name="echo", qualified_name="old__echo", description="")]
    monkeypatch.setattr(mcp_client, "_registry", old)
    return old


def _patch_list(monkeypatch, behavior: Callable[[str], list[tuple[str, str]]]) -> list[str]:
    """按 toolset 的 server id 分发假工具列表；behavior 抛错即模拟该 server 连不上。"""
    calls: list[str] = []

    async def fake_list(toolset):
        server_id = str(getattr(toolset, "id", ""))
        calls.append(server_id)
        return behavior(server_id)

    monkeypatch.setattr(mcp_client, "_list_server_tools", fake_list)
    return calls


# ---------------------------------------------------------------------
# 成功：整代换上、逐 server 映射、旧代快照不受影响
# ---------------------------------------------------------------------


async def test_rediscover_success_replaces_registry_generation(monkeypatch):
    old = _install_old_registry(monkeypatch)
    monkeypatch.setattr(
        settings,
        "mcp_servers",
        "demo=url:https://demo.example/mcp;fs=url:https://fs.example/mcp",
    )

    def behavior(server_id: str):
        return {"demo": [("echo", "Echo"), ("add", "Add")], "fs": [("read", "Read")]}[server_id]

    calls = _patch_list(monkeypatch, behavior)

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert result.ok is True
    assert result.installed is True
    assert result.in_progress is False
    assert result.tool_count == 3
    assert result.errors == []
    assert [(s.name, s.ok, s.tool_count, s.error) for s in result.servers] == [
        ("demo", True, 2, None),
        ("fs", True, 1, None),
    ]
    assert sorted(calls) == ["demo", "fs"]

    new_registry = mcp_client.get_mcp_registry()
    assert new_registry is not old
    assert new_registry.qualified_names() == {"demo__echo", "demo__add", "fs__read"}
    # 快照语义：旧代对象原封不动，已构建的在途流继续用它那一代。
    assert [info.qualified_name for info in old.cached_tools()] == ["old__echo"]
    # 重发现不改配置本身。
    assert settings.mcp_servers == "demo=url:https://demo.example/mcp;fs=url:https://fs.example/mcp"


async def test_rediscover_with_same_names_invalidates_cached_agent(monkeypatch):
    """同名同工具的新一代也要换掉装配缓存：只改了 URL 时 `_mcp_prompt_names()` 完全一样。

    否则在异步重发现窗口里用一个聊天按新 settings 建出的 Agent 会绑着旧注册表缓存在新
    设置键下，等注册表换代后键仍然不变，旧 Agent 永远命中。
    """
    from app.services import agent_factory

    old = _install_old_registry(monkeypatch)
    old._discovered = [McpToolInfo(server="demo", name="echo", qualified_name="demo__echo", description="")]
    monkeypatch.setattr(settings, "mcp_servers", "demo=url:https://old.example/mcp")
    agent_factory.reset_agent_cache()
    try:
        before = agent_factory.build_agent("openai/gpt-4o")

        # 管理员改了 URL：settings 键变了，但发现还没完成，注册表仍是旧一代。
        monkeypatch.setattr(settings, "mcp_servers", "demo=url:https://new.example/mcp")
        during = agent_factory.build_agent("openai/gpt-4o")
        assert during is not before

        generation_before = mcp_client.get_mcp_registry_generation()
        _patch_list(monkeypatch, lambda _server_id: [("echo", "Echo")])
        result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))
        assert result.installed is True
        assert mcp_client.get_mcp_registry_generation() > generation_before

        after = agent_factory.build_agent("openai/gpt-4o")
        assert after is not during
    finally:
        agent_factory.reset_agent_cache()


async def test_rediscover_empty_config_installs_empty_generation(monkeypatch):
    """管理员把 server 全删掉再重发现：新一代就是空工具集，这是删配置的预期结果。"""
    _install_old_registry(monkeypatch)

    def must_not_list(_server_id: str):
        raise AssertionError("没有配置 server 时不该发现任何东西")

    calls = _patch_list(monkeypatch, must_not_list)

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert result.ok is True
    assert result.installed is True
    assert result.tool_count == 0
    assert result.servers == []
    assert result.errors == []
    assert calls == []
    assert mcp_client.get_mcp_registry().cached_tools() == []


# ---------------------------------------------------------------------
# 配置解析失败：保留旧代、类别短语、不回显凭据
# ---------------------------------------------------------------------


async def test_rediscover_parse_failure_keeps_old_registry(monkeypatch):
    old = _install_old_registry(monkeypatch)
    # 声明笔误（把完整 URL 当成 spec 写）：启动时这条会让 load_server_configs 抛 ValueError。
    monkeypatch.setattr(settings, "mcp_servers", "bad=https://user:URL-SECRET@demo.example/mcp")

    def must_not_list(_server_id: str):
        raise AssertionError("配置都解析不过，不该去连任何 server")

    calls = _patch_list(monkeypatch, must_not_list)

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert result.ok is False
    assert result.installed is False
    assert result.in_progress is False
    assert result.errors == ["配置解析失败"]
    assert result.servers == []
    assert result.tool_count == 0
    assert calls == []

    payload = result.model_dump_json()
    assert "URL-SECRET" not in payload
    assert "demo.example" not in payload

    # 硬要求：失败绝不能清空可用工具集，旧代整代还在。
    assert mcp_client.get_mcp_registry() is old
    assert [info.qualified_name for info in old.cached_tools()] == ["old__echo"]


# ---------------------------------------------------------------------
# 部分失败：换上其余部分、逐 server 类别、不回显上游原文
# ---------------------------------------------------------------------


async def test_rediscover_partial_failure_installs_available_servers(monkeypatch):
    _install_old_registry(monkeypatch)
    monkeypatch.setattr(
        settings,
        "mcp_servers",
        "good=url:https://good.example/mcp;broken=url:https://broken.example/mcp",
    )
    marker = "UPSTREAM-SECRET-MARKER-xyz"

    def behavior(server_id: str):
        if server_id == "broken":
            raise ConnectionError(f"{marker} dial failed for https://user:URL-SECRET@broken.example/mcp")
        return [("echo", "Echo")]

    _patch_list(monkeypatch, behavior)

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    # 部分成功的口径：ok=false 只说「没换全」，installed=true 说明新一代已生效。
    assert result.ok is False
    assert result.installed is True
    assert result.tool_count == 1
    assert result.errors == ["broken: 连接失败"]
    assert [(s.name, s.ok, s.tool_count, s.error) for s in result.servers] == [
        ("good", True, 1, None),
        ("broken", False, 0, "连接失败"),
    ]

    payload = result.model_dump_json()
    assert marker not in payload
    assert "URL-SECRET" not in payload

    new_registry = mcp_client.get_mcp_registry()
    assert new_registry.qualified_names() == {"good__echo"}
    assert new_registry.discovery_error is not None
    assert "broken" in new_registry.discovery_error


async def test_rediscover_blocked_server_reports_only_category(monkeypatch):
    """出站守卫拦下的 server：对管理端只报「出站地址被拒绝」，守卫细节（IP）不回显。"""
    _install_old_registry(monkeypatch)
    monkeypatch.setattr(
        settings,
        "mcp_servers",
        "evil=url:http://169.254.169.254/latest/meta-data;good=url:https://good.example/mcp",
    )

    async def guard(url: str) -> None:
        if "169.254.169.254" in url:
            raise mcp_client.UnsafeOutboundTargetError("出站地址不允许指向链路本地或未指定地址（169.254.169.254）")

    monkeypatch.setattr(mcp_client, "reject_unsafe_target", guard)
    _patch_list(monkeypatch, lambda _server_id: [("echo", "Echo")])

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert result.ok is False
    assert result.installed is True
    assert [(s.name, s.ok, s.error) for s in result.servers] == [
        ("evil", False, "出站地址被拒绝"),
        ("good", True, None),
    ]
    assert "169.254.169.254" not in result.model_dump_json()
    assert mcp_client.get_mcp_registry().qualified_names() == {"good__echo"}


# ---------------------------------------------------------------------
# 并发与总超时
# ---------------------------------------------------------------------


async def test_rediscover_second_call_reports_in_progress(monkeypatch):
    old = _install_old_registry(monkeypatch)
    monkeypatch.setattr(settings, "mcp_servers", "demo=url:https://demo.example/mcp")
    entered = asyncio.Event()
    release = asyncio.Event()
    state = {"blocked_once": True}

    async def fake_list(_toolset):
        entered.set()
        if state["blocked_once"]:
            state["blocked_once"] = False
            await release.wait()
        return [("echo", "Echo")]

    monkeypatch.setattr(mcp_client, "_list_server_tools", fake_list)

    first = asyncio.create_task(admin_api.rediscover_mcp_servers(admin=make_user("admin")))
    await asyncio.wait_for(entered.wait(), timeout=5)

    second = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert second.ok is False
    assert second.in_progress is True
    assert second.installed is False
    assert second.errors == ["正在发现中"]
    # 第二次调用不排队、也不动注册表：第一代发现还没落定，仍是旧代。
    assert mcp_client.get_mcp_registry() is old

    release.set()
    first_result = await asyncio.wait_for(first, timeout=5)
    assert first_result.ok is True
    assert first_result.installed is True
    assert mcp_client.get_mcp_registry() is not old

    # 发现结束后锁要释放：再调一次能正常完成（替身这时不再阻塞）。
    third = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))
    assert third.ok is True


async def test_rediscover_overall_timeout_keeps_old_registry(monkeypatch):
    old = _install_old_registry(monkeypatch)
    monkeypatch.setattr(settings, "mcp_servers", "demo=url:https://demo.example/mcp")
    monkeypatch.setattr(mcp_client, "REDISCOVER_TIMEOUT_SECONDS", 0.05)

    async def slow_list(_toolset):
        await asyncio.sleep(5)
        return [("echo", "Echo")]

    monkeypatch.setattr(mcp_client, "_list_server_tools", slow_list)

    result = await admin_api.rediscover_mcp_servers(admin=make_user("admin"))

    assert result.ok is False
    assert result.installed is False
    assert result.errors == ["重发现超时"]
    assert mcp_client.get_mcp_registry() is old


# ---------------------------------------------------------------------
# 自动触发：同进程 set_value / clear_value 改 MCP_SERVERS 后后台重发现被安排
# ---------------------------------------------------------------------


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakeSession:
    """只够 `set_value`/`clear_value` 走通：execute 回一个时间戳、get 回已删的覆盖行状态。"""

    def __init__(self) -> None:
        self.committed = False

    async def execute(self, _statement):
        return _Result(datetime.now(timezone.utc))

    async def get(self, _model, _key):
        return None  # 覆盖行已不在库里：clear_value 只需把进程内状态清掉

    async def commit(self) -> None:
        self.committed = True


@pytest.fixture
def _isolate_config_service(monkeypatch):
    for name in ("_OVERRIDES", "_VALUES", "_SECRET_HINTS", "_UPDATED_AT", "_UPDATED_BY"):
        monkeypatch.setattr(config_service, name, {})
    monkeypatch.setattr(config_service, "_BASELINE", {"mcp_servers": "", "chat_rate_limit_per_minute": 10})
    monkeypatch.setattr(config_service, "_LOADED_AT", 0.0)


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_set_value_on_mcp_servers_schedules_background_rediscovery(monkeypatch, _isolate_config_service):
    calls: list[str] = []

    async def fake_rediscover():
        calls.append("called")
        return McpRediscoveryResult(ok=True)

    monkeypatch.setattr(mcp_client, "rediscover_mcp_tools", fake_rediscover)
    session = _FakeSession()

    await config_service.set_value(session, "MCP_SERVERS", "demo=url:https://demo.example/mcp", "admin@example.com")
    await _drain_background_tasks()

    assert calls == ["called"]
    assert settings.mcp_servers == "demo=url:https://demo.example/mcp"

    # 改其它配置项不触发（触发点只挂在 MCP_SERVERS 上，不是所有写入）。
    await config_service.set_value(session, "CHAT_RATE_LIMIT_PER_MINUTE", "12", "admin@example.com")
    await _drain_background_tasks()
    assert calls == ["called"]


async def test_clear_value_on_mcp_servers_schedules_background_rediscovery(monkeypatch, _isolate_config_service):
    calls: list[str] = []

    async def fake_rediscover():
        calls.append("called")
        return McpRediscoveryResult(ok=True)

    monkeypatch.setattr(mcp_client, "rediscover_mcp_tools", fake_rediscover)

    await config_service.clear_value(_FakeSession(), "MCP_SERVERS")
    await _drain_background_tasks()

    assert calls == ["called"]


def test_mcp_servers_spec_no_longer_requires_restart():
    """改值后本进程自动重发现、任意进程可手动触发，不再是「改完必须重启」的条目。"""
    assert SPEC_BY_KEY["MCP_SERVERS"].restart_required is False


# ---------------------------------------------------------------------
# 守卫：current_admin（与 mcp/test 同级）
# ---------------------------------------------------------------------


def _dependant_calls(dependant) -> list:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_dependant_calls(dep))
    return calls


def test_rediscover_route_carries_current_admin_guard():
    routes = [route for route in admin_api.router.routes if getattr(route, "path", None) == "/api/admin/mcp/rediscover"]
    assert len(routes) == 1
    assert current_admin in _dependant_calls(routes[0].dependant)


async def test_current_admin_rejects_plain_user_for_rediscover():
    with pytest.raises(HTTPException) as exc:
        await current_admin(user=make_user("user"))
    assert exc.value.status_code == 403
