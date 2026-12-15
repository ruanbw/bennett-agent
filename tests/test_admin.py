"""模型服务里「写入时就要判定」的规则：出站守卫、明文 key 告警、key 重填、并发冲突。

这些规则都发生在**管理员的一次写操作里**，出错方式是「存进去了、某次对话才失败」，
所以只能在服务层直接验证（路由层只做异常到状态码的映射）。用户封禁/解封/改角色不在本文件：
它们直接调用路由函数，见 `tests/test_admin_users.py`。

- 出站守卫：元数据族地址任何配置下都拒绝，环回/私网默认放行（本机 LiteLLM 网关是
  文档里的主要用法），严格模式才拦内网；解析失败（超时 / SERVFAIL / 空答案）按「无法判定」
  拒绝——失败关闭，否则攻击者用一次可控的解析失败就能把连接导向内网。
- `http://` + 公网地址只**告警**不拒绝：内网/本机网关的 http 是主要用法。
- 换 Base URL 必须对既有凭据逐项表态：有 API Key 必须重填、有自定义请求头必须重供或显式清空，
  只处理一类、把另一类静默带到新地址同样拒绝；只对确实存了对应凭据的提供商生效。
- 并发写撞唯一约束必须翻译成可读的服务层错误，而不是 500。

**零基础设施**：本文件不连数据库、不开任何外部服务。写库相关的用例（换 key、并发写、
同步落库、用户搜索/筛选、模型解析快照）已随「测试环境零基础设施」改造移除；
这里只保留**直接调用纯函数即可判定**的规则。
"""

import socket

import pytest

from app.config import settings
from app.services import model_service
from app.services.model_service import provider_sync
from app.services.model_service.outbound_guard import _warn_plaintext_key_over_public_http

# ---------------------------------------------------------------------
# 出站目标地址检查（API Key 不能送到元数据服务／任意主机）
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        # 元数据族：任何配置下都拒绝（169.254.169.254 是云厂商实例元数据服务）
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:9999/v1",
        "http://[fe80::1]:9999/v1",
    ],
)
async def test_metadata_targets_are_always_rejected(base_url):
    with pytest.raises(model_service.ProviderFetchError) as excinfo:
        await model_service.reject_private_target(base_url)
    assert "链路本地" in str(excinfo.value)


@pytest.mark.parametrize(
    "base_url",
    [
        # 文档里最主要的用法：本机 LiteLLM 网关 / 内网自建 vLLM
        "http://127.0.0.1:3425/v1",
        "http://localhost:4000/v1",
        "http://10.0.0.1:8000/v1",
        "http://172.16.5.4/v1",
        "http://192.168.1.10/v1",
        "http://[::1]:9999/v1",
    ],
)
async def test_loopback_and_private_targets_are_allowed_by_default(base_url):
    await model_service.reject_private_target(base_url)


@pytest.mark.parametrize(
    "base_url",
    ["http://127.0.0.1:3425/v1", "http://localhost:4000/v1", "http://10.0.0.1:8000/v1"],
)
async def test_private_targets_are_rejected_in_strict_mode(monkeypatch, base_url):
    monkeypatch.setattr(settings, "provider_block_private_targets", True)
    with pytest.raises(model_service.ProviderFetchError) as excinfo:
        await model_service.reject_private_target(base_url)
    assert "内网" in str(excinfo.value)


def _public_getaddrinfo(host, port):  # noqa: ANN001, ARG001
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def _loopback_getaddrinfo(host, port):  # noqa: ANN001, ARG001
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]


@pytest.mark.parametrize(
    "base_url",
    ["https://api.deepseek.com/v1", "http://8.8.8.8:9999/v1", "http://93.184.216.34/v1"],
)
async def test_public_targets_are_allowed(monkeypatch, base_url):
    # 公网域名不该真的去解析：用例只关心这条规则是否放行
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)
    await model_service.reject_private_target(base_url)


async def test_dns_failure_is_rejected_as_undecidable(monkeypatch):
    """解析失败按不安全拒绝，且文案说「无法解析」而不是「内网」。

    老行为是放行（「解析不出来连也连不上」），但判定与连接各解析一次：攻击者控制的域名只要
    让守卫这一次解析失败、再让连接那一次解析到 169.254.169.254，守卫就白做了。文案也要分开，
    否则运维会去查私网配置这个错误的方向。
    """

    def _unresolvable(host, port):  # noqa: ANN001, ARG001
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _unresolvable)

    with pytest.raises(model_service.ProviderFetchError) as excinfo:
        await model_service.reject_private_target("https://provider.invalid/v1")

    message = str(excinfo.value)
    assert "无法解析" in message
    assert "内网" not in message


# ---------------------------------------------------------------------
# F3: http + 公网 → 明文 key 告警（只告警，不拒绝）
#
# 告警判定本身不查库：直接调守卫层函数，不需要先写一条提供商。
# ---------------------------------------------------------------------
async def test_plaintext_key_over_public_http_warns(monkeypatch, caplog):
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)

    with caplog.at_level("WARNING", logger="app.services.model_service.outbound_guard"):
        await _warn_plaintext_key_over_public_http(
            "http://api.example.com/v1",
            provider_name="公网网关",
            has_api_key=True,
        )

    warning = " ".join(record.getMessage() for record in caplog.records)
    assert "明文 http" in warning
    assert "api.example.com" in warning
    # 告警里不能出现密钥原文
    assert "sk-secret" not in warning


async def test_plaintext_key_warning_skips_private_hosts(monkeypatch, caplog):
    """内网/本机网关走 http 是文档里的主要用法，不该被提示。"""
    monkeypatch.setattr(socket, "getaddrinfo", _loopback_getaddrinfo)

    with caplog.at_level("WARNING", logger="app.services.model_service.outbound_guard"):
        await _warn_plaintext_key_over_public_http(
            "http://gateway.internal:4000/v1",
            provider_name="本机",
            has_api_key=True,
        )

    assert not caplog.records


async def test_plaintext_key_warning_skips_https_and_keyless_providers(monkeypatch, caplog):
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)

    with caplog.at_level("WARNING", logger="app.services.model_service.outbound_guard"):
        # https：本来就是加密通道
        await _warn_plaintext_key_over_public_http(
            "https://api.example.com/v1",
            provider_name="https",
            has_api_key=True,
        )
        # 无凭据：没有 key 可以泄露
        await _warn_plaintext_key_over_public_http(
            "http://api.example.com/v1",
            provider_name="无凭据",
            has_api_key=False,
        )

    assert not caplog.records


async def test_plaintext_key_warning_does_not_raise_when_resolution_fails(monkeypatch, caplog):
    """解析失败时告警路径直接跳过，不能抛。

    这里只产出一条日志：判断不了「是不是公网」不等于提供商不能用。真正的拒绝在
    `reject_private_target` 那条路径上，让告警也拦一次等于把「建提供商」误伤成不可用。
    """

    def _unresolvable(host, port):  # noqa: ANN001, ARG001
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _unresolvable)

    with caplog.at_level("WARNING", logger="app.services.model_service.outbound_guard"):
        await _warn_plaintext_key_over_public_http(
            "http://unknown.example.com/v1",
            provider_name="解析不出来",
            has_api_key=True,
        )

    assert not [record for record in caplog.records if "明文 http" in record.getMessage()]


# ---------------------------------------------------------------------
# F4: 换地址必须对既有凭据表态 —— API Key 重填、自定义请求头重供或显式传 {} 清空，逐项判定
# ---------------------------------------------------------------------
async def test_create_provider_rejects_unknown_preset():
    """未知预设要报可读错误（400），而不是落一条半截的提供商。"""
    with pytest.raises(model_service.ProviderFetchError, match="未知的提供商预设"):
        await model_service.create_provider(name="x", preset_key="does-not-exist")


async def test_create_provider_without_preset_or_url_is_rejected():
    with pytest.raises(model_service.ProviderFetchError, match="Base URL"):
        await model_service.create_provider(name="x")


# ---------------------------------------------------------------------
# 换地址守卫（update_provider）：既有凭据逐项表态
#
# 规则：地址变化且改前已有凭据时，每一类既有凭据都必须在同一次更新里表态——既有的
# `api_key` 必须重填（沿用既有判定：传了值即算表态，显式清空也算）；既有的
# `extra_headers`（可能载荷 Authorization 等凭据）必须显式重供或传 {} 清空。只处理
# 一类、把另一类原样带到新域名同样拒绝，走既有 `ApiKeyRequiredError` → 400 通道。
# 地址不变、或提供商本无任何凭据时与既有实现一致，不新增拒绝。
#
# 替身沿用 test_admin_audit 的写路径模式：假 session 只当事务边界（计数 commit），
# 仓储读写、审计与出站守卫用 monkeypatch 短路，不连库、不解析真实 DNS。
# ---------------------------------------------------------------------
_OLD_BASE_URL = "https://old.example.com/v1"
_NEW_BASE_URL = "https://new.example.com/v1"


class _UpdateProviderSession:
    """只当事务边界：`update_provider` 自己开会话，计数 commit 来断言「被拒时没有落库」。"""

    def __init__(self) -> None:
        self.commits = 0

    async def __aenter__(self) -> "_UpdateProviderSession":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def commit(self) -> None:
        self.commits += 1


def _stub_update_provider(monkeypatch, **credential_fields):  # noqa: ANN001, ANN202
    """内存里的提供商行 + 会话/仓储替身，返回 `(provider, session)` 供断言落库结果。"""
    import uuid
    from datetime import datetime, timezone
    from typing import Any

    from app.db import ModelProvider

    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "p",
        "slug": "p",
        "base_url": _OLD_BASE_URL,
        "api_key": None,
        "auth_style": "bearer",
        "extra_headers": {},
        "enabled": True,
        "created_at": datetime.now(timezone.utc),
    }
    fields.update(credential_fields)
    provider = ModelProvider(**fields)
    session = _UpdateProviderSession()

    async def fake_load(_session: Any, _provider_id: Any) -> Any:
        return provider

    async def fake_noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: session)
    monkeypatch.setattr(provider_sync.provider_repo, "load_provider", fake_load)
    monkeypatch.setattr(provider_sync.provider_repo, "mark_registry_initialized", fake_noop)
    monkeypatch.setattr(provider_sync, "record_admin_audit", fake_noop)
    monkeypatch.setattr(provider_sync, "reject_private_target", fake_noop)
    return provider, session


async def test_update_provider_rejects_base_url_change_when_only_extra_headers_carry_credentials(monkeypatch):
    """审计确证的泄漏面：api_key 为空、凭据全在 `extra_headers` 里时改地址不表态必须被拒——
    `auth_style="none"` 时该头里的 Authorization 会原样发往新域名（对话/测试连接/同步三条路径）。"""
    provider, session = _stub_update_provider(monkeypatch, extra_headers={"Authorization": "Bearer SECRET"})

    with pytest.raises(model_service.ApiKeyRequiredError, match="自定义请求头"):
        await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL)

    assert provider.base_url == _OLD_BASE_URL
    assert provider.extra_headers == {"Authorization": "Bearer SECRET"}
    assert session.commits == 0


async def test_update_provider_allows_base_url_change_when_extra_headers_restated(monkeypatch):
    provider, session = _stub_update_provider(monkeypatch, extra_headers={"Authorization": "Bearer SECRET"})

    loaded = await provider_sync.update_provider(
        provider.id, base_url=_NEW_BASE_URL, extra_headers={"Authorization": "Bearer NEW"}
    )

    assert loaded is not None
    assert loaded.base_url == _NEW_BASE_URL
    assert loaded.extra_headers == {"Authorization": "Bearer NEW"}
    assert session.commits == 1


async def test_update_provider_allows_base_url_change_when_extra_headers_explicitly_cleared(monkeypatch):
    """显式传 {} 是对既有请求头的表态（清空），与「没传」必须分得开：清空后放行且不带走旧凭据。"""
    provider, session = _stub_update_provider(monkeypatch, extra_headers={"Authorization": "Bearer SECRET"})

    loaded = await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL, extra_headers={})

    assert loaded is not None
    assert loaded.base_url == _NEW_BASE_URL
    assert loaded.extra_headers == {}
    assert session.commits == 1


async def test_update_provider_rejects_base_url_change_when_api_key_not_restated(monkeypatch):
    """两类凭据并存：只重供了请求头、没重填 key，旧 key 仍会被静默带走——必须拒绝。"""
    provider, session = _stub_update_provider(
        monkeypatch, api_key="sk-old", extra_headers={"Authorization": "Bearer SECRET"}
    )

    with pytest.raises(model_service.ApiKeyRequiredError, match="API Key"):
        await provider_sync.update_provider(
            provider.id, base_url=_NEW_BASE_URL, extra_headers={"Authorization": "Bearer NEW"}
        )

    assert provider.base_url == _OLD_BASE_URL
    assert session.commits == 0


async def test_update_provider_rejects_base_url_change_when_extra_headers_not_restated(monkeypatch):
    """反向：只重填了 key、没对既有请求头表态，旧请求头仍会被静默带走——必须拒绝。"""
    provider, session = _stub_update_provider(
        monkeypatch, api_key="sk-old", extra_headers={"Authorization": "Bearer SECRET"}
    )

    with pytest.raises(model_service.ApiKeyRequiredError, match="自定义请求头"):
        await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL, api_key="sk-new")

    assert provider.base_url == _OLD_BASE_URL
    assert session.commits == 0


async def test_update_provider_rejects_base_url_change_without_refilled_api_key(monkeypatch):
    """既有守卫回归：有 key 改地址不重填 → 拒（与请求头守卫走同一个异常）。"""
    provider, session = _stub_update_provider(monkeypatch, api_key="sk-old")

    with pytest.raises(model_service.ApiKeyRequiredError, match="API Key"):
        await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL)

    assert provider.base_url == _OLD_BASE_URL
    assert provider.api_key == "sk-old"
    assert session.commits == 0


async def test_update_provider_allows_base_url_change_with_refilled_api_key(monkeypatch):
    provider, session = _stub_update_provider(monkeypatch, api_key="sk-old")

    loaded = await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL, api_key="sk-new")

    assert loaded is not None
    assert loaded.base_url == _NEW_BASE_URL
    assert loaded.api_key == "sk-new"
    assert session.commits == 1


async def test_update_provider_allows_base_url_change_when_api_key_explicitly_cleared(monkeypatch):
    """既有守卫的判定是「有没有表态」而非「值非空」：显式传 None 清空 key 同样算表态，不收紧。"""
    provider, session = _stub_update_provider(monkeypatch, api_key="sk-old")

    loaded = await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL, api_key=None)

    assert loaded is not None
    assert loaded.base_url == _NEW_BASE_URL
    assert loaded.api_key is None
    assert session.commits == 1


async def test_update_provider_allows_base_url_change_without_any_credentials(monkeypatch):
    """回归：本无任何凭据（无 key 且请求头为空）的提供商改地址不拦，与既有实现一致。"""
    provider, session = _stub_update_provider(monkeypatch)

    loaded = await provider_sync.update_provider(provider.id, base_url=_NEW_BASE_URL)

    assert loaded is not None
    assert loaded.base_url == _NEW_BASE_URL
    assert session.commits == 1


@pytest.mark.parametrize("pass_base_url", [True, False])
async def test_update_provider_without_base_url_change_needs_no_credential_statement(monkeypatch, pass_base_url):
    """回归：地址没变不拦——前端每次保存都原样回传 base_url，比的是地址是否变化而非是否出现；
    根本没传地址的普通更新同样放行。两种形状都必须放行且不动既有凭据。"""
    provider, session = _stub_update_provider(
        monkeypatch, api_key="sk-old", extra_headers={"Authorization": "Bearer SECRET"}
    )

    if pass_base_url:
        loaded = await provider_sync.update_provider(provider.id, name="改名", base_url=_OLD_BASE_URL)
    else:
        loaded = await provider_sync.update_provider(provider.id, name="改名")

    assert loaded is not None
    assert loaded.name == "改名"
    assert loaded.api_key == "sk-old"
    assert loaded.extra_headers == {"Authorization": "Bearer SECRET"}
    assert session.commits == 1


async def test_admin_update_provider_maps_extra_headers_guard_to_400(monkeypatch):
    """端点层走同一通道：只改地址不表态由 `exclude_unset` 透传后在服务层被拒，映射 400，
    与既有 API Key 守卫同一个异常、同一个状态码（不是 422/500）。"""
    import uuid
    from types import SimpleNamespace
    from typing import Any, cast

    from fastapi import HTTPException

    from app.api import admin as admin_api
    from app.db import User
    from app.schemas.admin import ProviderUpdate

    provider, _session = _stub_update_provider(monkeypatch, extra_headers={"Authorization": "Bearer SECRET"})

    async def fake_get_provider(_provider_id: Any) -> Any:
        return provider

    monkeypatch.setattr(admin_api.model_service, "get_provider", fake_get_provider)

    admin = cast(User, SimpleNamespace(id=uuid.uuid4()))
    with pytest.raises(HTTPException) as excinfo:
        await admin_api.update_provider(provider.id, ProviderUpdate(base_url=_NEW_BASE_URL), admin=admin)

    assert excinfo.value.status_code == 400
    assert "自定义请求头" in str(excinfo.value.detail)


async def test_admin_update_provider_passes_explicit_empty_extra_headers_through(monkeypatch):
    """显式 {} 必须穿过路由层（`exclude_unset` 保留它、`is None` 过滤不丢弃它），否则服务层
    永远收不到「清空」这张表态，守卫会把合法的清空请求误拒。"""
    import uuid
    from types import SimpleNamespace
    from typing import Any, cast

    from app.api import admin as admin_api
    from app.db import User
    from app.schemas.admin import ProviderUpdate

    provider, _session = _stub_update_provider(monkeypatch, extra_headers={"Authorization": "Bearer SECRET"})

    async def fake_get_provider(_provider_id: Any) -> Any:
        return provider

    monkeypatch.setattr(admin_api.model_service, "get_provider", fake_get_provider)

    admin = cast(User, SimpleNamespace(id=uuid.uuid4()))
    result = await admin_api.update_provider(
        provider.id, ProviderUpdate(base_url=_NEW_BASE_URL, extra_headers={}), admin=admin
    )

    assert result.base_url == _NEW_BASE_URL
    assert provider.extra_headers == {}


def test_provider_read_exposes_extra_headers_for_edit_round_trip():
    """响应模型必须带出既有固定请求头：前端看不到它，编辑 Base URL 时就无从重供，
    带 `anthropic-version` 的 Anthropic 预设会被换地址守卫一律 400 拒掉。"""
    import uuid
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.api import admin as admin_api

    provider = SimpleNamespace(
        id=uuid.uuid4(),
        name="Anthropic",
        slug="anthropic",
        base_url=_OLD_BASE_URL,
        api_key="sk-old",
        enabled=True,
        models=[],
        created_at=datetime.now(timezone.utc),
        auth_style="x-api-key",
        preset_key="anthropic",
        extra_headers={"anthropic-version": "2023-06-01"},
    )

    read = admin_api._provider_read(provider)

    assert read.extra_headers == {"anthropic-version": "2023-06-01"}


# ---------------------------------------------------------------------
# 用户搜索：LIKE 元字符按字面匹配
# ---------------------------------------------------------------------
def test_escape_like_pattern_escapes_metacharacters():
    from app.api.admin import escape_like_pattern

    assert escape_like_pattern("%") == "\\%"
    assert escape_like_pattern("a_b") == "a\\_b"
    assert escape_like_pattern("a\\b") == "a\\\\b"
    assert escape_like_pattern("alice") == "alice"


# ---------------------------------------------------------------------
# 环境变量引导：一条写错的 LITELLM_API_BASE 不该把实例变成「零个可用模型」
# ---------------------------------------------------------------------
def test_validate_bootstrap_base_url_accepts_http_and_strips_trailing_slash():
    from app.services.model_service.provider_sync import validate_bootstrap_base_url

    assert validate_bootstrap_base_url("http://localhost:4000/") == ("http://localhost:4000", "")
    assert validate_bootstrap_base_url("  https://api.example.com/v1  ") == ("https://api.example.com/v1", "")


@pytest.mark.parametrize(
    "raw,fragment",
    [
        ("", "为空"),
        ("   ", "为空"),
        ("localhost:4000", "http://"),
        ("ftp://gateway/v1", "http://"),
        ("http://", "缺少主机名"),
        ("http://localhost:abc/v1", "格式不合法"),
        ("http://[::1", "格式不合法"),
        ("http://169.254.169.254/latest", "链路本地"),
    ],
)
def test_validate_bootstrap_base_url_rejects_bad_values(raw, fragment):
    from app.services.model_service.provider_sync import validate_bootstrap_base_url

    url, reason = validate_bootstrap_base_url(raw)

    assert url is None
    assert fragment in reason


# ---------------------------------------------------------------------
# 认证头 / 厂商预设
# ---------------------------------------------------------------------
def test_auth_headers_follow_auth_style():
    """API Key 放进哪个头由库里的 auth_style 决定；固定头原样合并。"""
    from app.db import ModelProvider

    def provider(**fields):
        fields.setdefault("name", "p")
        fields.setdefault("slug", "p")
        fields.setdefault("base_url", "http://127.0.0.1:4000/v1")
        return ModelProvider(**fields)

    bearer = provider(api_key="sk-1", auth_style="bearer")
    assert provider_sync.build_auth_headers(bearer) == {"Authorization": "Bearer sk-1"}

    anthropic = provider(api_key="sk-2", auth_style="x-api-key", extra_headers={"anthropic-version": "2023-06-01"})
    assert provider_sync.build_auth_headers(anthropic) == {"anthropic-version": "2023-06-01", "x-api-key": "sk-2"}

    goog = provider(api_key="sk-3", auth_style="x-goog-api-key")
    assert provider_sync.build_auth_headers(goog) == {"x-goog-api-key": "sk-3"}

    keyless = provider(api_key="sk-4", auth_style="none")
    # none 是「这个网关不收凭据」：即使误存了 key 也不能发出去
    assert provider_sync.build_auth_headers(keyless) == {}

    no_key = provider(api_key=None, auth_style="bearer", extra_headers={"x-flag": "1"})
    assert provider_sync.build_auth_headers(no_key) == {"x-flag": "1"}


# ---------------------------------------------------------------------
# 内嵌 IPv4 / NAT64：只看外层地址会漏掉元数据与环回
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "base_url",
    [
        # IPv6 内嵌 IPv4：外层 is_global=True，实际会连到内嵌的元数据/环回地址
        "http://[64:ff9b::a9fe:a9fe]/latest/meta-data",
        "http://[::a9fe:a9fe]/latest/meta-data",
        # 云厂商元数据不全是 link-local
        "http://100.100.100.200/latest/meta-data",
        "http://[fd00:ec2::254]/latest/meta-data",
    ],
)
async def test_embedded_and_cloud_metadata_targets_are_rejected(base_url):
    with pytest.raises(model_service.ProviderFetchError) as excinfo:
        await model_service.reject_private_target(base_url)
    assert "链路本地" in str(excinfo.value)


async def test_nat64_loopback_is_internal_in_strict_mode(monkeypatch):
    """64:ff9b::7f00:1 外层是 global，严格模式也必须按内嵌 127.0.0.1 拦下。"""
    monkeypatch.setattr(settings, "provider_block_private_targets", True)
    with pytest.raises(model_service.ProviderFetchError) as excinfo:
        await model_service.reject_private_target("http://[64:ff9b::7f00:1]/v1")
    assert "内网" in str(excinfo.value)


async def test_nat64_public_embedded_address_is_allowed(monkeypatch):
    """NAT64 包装的公网地址不应被误杀（严格模式下也放行）。"""
    monkeypatch.setattr(settings, "provider_block_private_targets", True)
    await model_service.reject_private_target("http://[64:ff9b::808:808]/v1")


# ---------------------------------------------------------------------
# 思考等级校验：模型没声明等级时不能凭空拒绝
# ---------------------------------------------------------------------
def test_validate_reasoning_effort_rejects_undeclared_levels():
    """前端不应发未声明等级；手工构造的请求也不能把任意值塞进 extra_body。"""
    import pytest as _pytest
    from fastapi import HTTPException

    from app.api.chat import validate_reasoning_effort
    from app.services.model_service import ChatModelSnapshot

    snapshot = ChatModelSnapshot(
        key="gw/thinker",
        target=None,
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=frozenset({"gw/thinker"}),
        registry_managed=True,
        reasoning_levels=frozenset({"low", "high"}),
    )

    validate_reasoning_effort(snapshot, None)
    validate_reasoning_effort(snapshot, "HIGH")
    validate_reasoning_effort(snapshot, "off")  # 关闭思考始终允许

    with _pytest.raises(HTTPException) as excinfo:
        validate_reasoning_effort(snapshot, "ultra")
    assert excinfo.value.status_code == 400


def test_validate_reasoning_effort_is_skipped_when_model_does_not_declare_levels():
    """网关没枚举等级（很多 OpenAI 兼容网关）时不能凭空拒绝。"""
    from app.api.chat import validate_reasoning_effort
    from app.services.model_service import ChatModelSnapshot

    snapshot = ChatModelSnapshot(
        key="gw/unknown",
        target=None,
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=frozenset({"gw/unknown"}),
        registry_managed=True,
    )

    validate_reasoning_effort(snapshot, "whatever")


# ---------------------------------------------------------------------
# 自定义请求头：保留头 / 超长值（以前都是「存得进去、每条出站请求才炸」）
#
# 这些校验在 `app/schemas/admin.py` 里，FastAPI 把 `ValidationError` 映射成 422，
# 所以用例直接断言 schema 层拒绝（也就等于断言那两个端点会 422）。
# ---------------------------------------------------------------------
#: 两个入口都走同一个校验器：只锁一个的话，`PATCH` 仍然能把坏头写进库。
_EXTRA_HEADER_SCHEMAS = ["create", "update"]


def _schema(name):
    from app.schemas.admin import ProviderCreate, ProviderUpdate

    return ProviderCreate if name == "create" else ProviderUpdate


def _schema_kwargs(name, extra_headers):  # noqa: ANN001, ANN202
    if name == "create":
        # ProviderCreate 要求 base_url 或 preset_key，与本次要测的规则无关
        return {"name": "p", "base_url": "https://api.example.com/v1", "extra_headers": extra_headers}
    return {"extra_headers": extra_headers}


@pytest.mark.parametrize("schema_name", _EXTRA_HEADER_SCHEMAS)
@pytest.mark.parametrize(
    "name",
    ["Host", "host", "content-length", "Content-Length", "transfer-encoding", "connection", "expect", "upgrade"],
)
def test_reserved_extra_headers_are_rejected(schema_name, name):
    """`Host`/`Content-Length`/… 由传输层生成，手填会在**本地**抛 `httpx.LocalProtocolError`。

    它的现象是「上游挂了」：脚本、同步、对话全走这套头，一次保存就让所有模型都不可用，
    而错误发生在 httpx 构造请求的瞬间，日志里只有一条看不懂的协议错误。
    必须点名具体是哪个头：管理员要能直接改对。
    """
    from pydantic import ValidationError

    schema = _schema(schema_name)
    with pytest.raises(ValidationError) as excinfo:
        schema(**_schema_kwargs(schema_name, {name: "x"}))

    message = str(excinfo.value)
    assert name in message
    assert "保留头" in message


@pytest.mark.parametrize("schema_name", _EXTRA_HEADER_SCHEMAS)
def test_overlong_extra_header_values_are_rejected(schema_name):
    """100KB 的值会进每一条出站请求：网关与 httpx 都会拒，现象同样是「上游挂了」。

    上限要进 schema 而不是只靠 httpx 报错：报错发生在对话里，管理员看不到是哪个头的问题。
    """
    from pydantic import ValidationError

    from app.schemas.admin import MAX_EXTRA_HEADER_VALUE_CHARS

    schema = _schema(schema_name)
    with pytest.raises(ValidationError) as excinfo:
        schema(**_schema_kwargs(schema_name, {"x-big": "y" * (MAX_EXTRA_HEADER_VALUE_CHARS + 1)}))

    assert "x-big" in str(excinfo.value)


@pytest.mark.parametrize("schema_name", _EXTRA_HEADER_SCHEMAS)
def test_at_limit_value_and_normal_custom_headers_pass(schema_name):
    """上限内、非保留的自定义头必须原样通过：微软的 `api-key`、私有网关的 `x-project-id` 都靠它接入。"""
    from app.schemas.admin import MAX_EXTRA_HEADER_VALUE_CHARS

    headers = {
        "api-key": "k" * MAX_EXTRA_HEADER_VALUE_CHARS,
        "anthropic-version": "2023-06-01",
        "x-project-id": "p-1",
    }

    parsed = _schema(schema_name)(**_schema_kwargs(schema_name, headers))

    assert parsed.extra_headers == headers


def test_missing_extra_headers_stay_none():
    """不传头时不能变成 `{}`：`PATCH` 靠「没传」与「传了空字典」区分「不修改」与「清空」。"""
    from app.schemas.admin import ProviderCreate, ProviderUpdate

    assert ProviderCreate(name="p", base_url="https://api.example.com/v1").extra_headers is None
    assert ProviderUpdate().extra_headers is None


@pytest.mark.parametrize("field,value", [("context_window", 1), ("max_output_tokens", 1), ("context_window", 2**31)])
def test_model_limits_reject_absurd_values(field, value):
    """窗口/输出上限是**有量纲**的，不能只校验「正整数」。

    填 1：`build_budget` 扣掉系统提示词开销（约 1.5k token）后 `limit_tokens=0`，
    该模型下每一条对话都以 `context_overflow` 收尾，文案是「超过可用上限 0」——管理员
    不会认为这是自己填错了一个数字。

    填 2^31：列是 PG `INTEGER`，asyncpg 抛 DataError → 未捕获 → 500。
    """
    from pydantic import ValidationError

    from app.schemas.admin import ModelCreate, ModelUpdate

    with pytest.raises(ValidationError):
        ModelCreate(model_id="openai/x", **{field: value})
    with pytest.raises(ValidationError):
        ModelUpdate(**{field: value})


# ---------------------------------------------------------------------
# PATCH /models：enabled / is_default 的显式 null = 不修改，不能把模型关掉
# ---------------------------------------------------------------------
async def test_admin_update_model_treats_null_enabled_and_is_default_as_no_change(monkeypatch):
    """前端把 `enabled` / `is_default` 原样回传成 null 时，不能流进服务层被 `bool(None)` 当成
    False——那会把模型停用并连带清掉默认标记。显式 null 与「没传」一样是「不修改」。"""
    import uuid
    from types import SimpleNamespace

    from app.api import admin as admin_api
    from app.schemas.admin import ModelUpdate

    model_uuid = uuid.uuid4()
    model = SimpleNamespace(
        id=model_uuid,
        provider_id=uuid.uuid4(),
        model_id="m",
        display_name="M",
        description=None,
        reasoning=None,
        supported_reasoning_levels=[],
        context_window=None,
        max_output_tokens=None,
        enabled=True,
        is_default=True,
        raw=None,
        min_role="user",
        supports_vision=None,
    )
    provider = SimpleNamespace(slug="p")
    session = _UpdateProviderSession()

    async def fake_get_model(_session, _model_uuid):  # noqa: ANN001, ANN202
        return model

    async def fake_record_admin_audit(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        return None

    async def fake_get_provider(_provider_id):  # noqa: ANN001, ANN202
        return provider

    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: session)
    monkeypatch.setattr(provider_sync.provider_repo, "get_model", fake_get_model)
    monkeypatch.setattr(provider_sync, "record_admin_audit", fake_record_admin_audit)
    monkeypatch.setattr(admin_api.model_service, "get_provider", fake_get_provider)
    admin = SimpleNamespace(id=uuid.uuid4())

    result = await admin_api.update_model(model_uuid, ModelUpdate(enabled=None, is_default=None), admin=admin)

    assert result.enabled is True
    assert result.is_default is True
    assert session.commits == 1

    result = await admin_api.update_model(model_uuid, ModelUpdate(enabled=False), admin=admin)
    assert result.enabled is False
    assert result.is_default is False
