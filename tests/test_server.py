"""反代部署下的认证限流退化告警（`app.server`）。

`request.client.host` 在反代后面恒为代理地址，于是认证限流从「每 IP 10 次/分钟」
退化成「全站共享 10 次/分钟」。代码侧判断不出部署形态，只能在启动日志里说清楚。
"""

import logging
from importlib.metadata import PackageNotFoundError

from app import server
from app.config import settings


def test_warns_when_auth_rate_limit_is_global(monkeypatch, caplog):
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 10)
    monkeypatch.setattr(settings, "trusted_proxy_headers", "")

    with caplog.at_level(logging.WARNING, logger="app.server"):
        server._warn_if_auth_rate_limit_is_global()

    warning = " ".join(record.getMessage() for record in caplog.records)
    assert "TRUSTED_PROXY_HEADERS" in warning
    assert "10" in warning


def test_no_warning_when_trusted_proxy_headers_and_ips_configured(monkeypatch, caplog):
    """标头与代理网段都配好，限流能识别真实来源，不必再提醒。"""
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 10)
    monkeypatch.setattr(settings, "trusted_proxy_headers", "X-Forwarded-For")
    monkeypatch.setattr(settings, "trusted_proxy_ips", "10.0.0.0/8")

    with caplog.at_level(logging.WARNING, logger="app.server"):
        server._warn_if_auth_rate_limit_is_global()

    assert not caplog.records


def test_warns_when_headers_configured_without_proxy_ips(monkeypatch, caplog):
    """只配标头不配代理网段 = 谁来都信：必须显式告警（L-10）。"""
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 10)
    monkeypatch.setattr(settings, "trusted_proxy_headers", "X-Forwarded-For")
    monkeypatch.setattr(settings, "trusted_proxy_ips", "")

    with caplog.at_level(logging.WARNING, logger="app.server"):
        server._warn_if_auth_rate_limit_is_global()

    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "TRUSTED_PROXY_IPS 为空" in messages


def test_no_warning_when_auth_rate_limit_disabled(monkeypatch, caplog):
    """限流关掉时不存在「退化成单桶」这回事。"""
    monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 0)
    monkeypatch.setattr(settings, "trusted_proxy_headers", "")

    with caplog.at_level(logging.WARNING, logger="app.server"):
        server._warn_if_auth_rate_limit_is_global()

    assert not caplog.records


def test_openapi_tags_are_documented_and_cover_every_operation():
    """每个端点都必须落在已声明的 tag 下，否则 /docs 会多出一个没有说明的 default 组。"""
    spec = server.create_app().openapi()

    declared = {tag["name"]: tag for tag in spec.get("tags", [])}
    assert {"auth", "chat", "capabilities", "sync", "admin"} <= set(declared)
    assert all(tag.get("description") for tag in declared.values())

    operations = 0
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            operations += 1
            assert operation.get("tags"), f"{method.upper()} {path} 未分组"
            assert set(operation["tags"]) <= set(declared), f"{method.upper()} {path} 用了未声明的 tag"

    # 防止 spec 结构变化让上面的循环空转（路径一个都没遍历到也算「通过」）
    assert operations > 0


def test_openapi_description_explains_auth_and_docs_exposure():
    spec = server.create_app().openapi()

    description = spec["info"]["description"]
    assert "HttpOnly cookie" in description
    assert "ENABLE_API_DOCS" in description


def test_every_operation_has_a_chinese_summary():
    """框架自动生成的路由曾带着 `Auth:Cookie.Login` 这类英文 summary 混进 /docs。

    其余端点全是中文，只有那三条是英文，看起来像漏翻；而且它们连 description 都没有，
    打开 /docs 的人看不到「登录要发表单编码而不是 JSON」这种关键差异。
    """
    spec = server.create_app().openapi()

    missing = []
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            summary = operation.get("summary") or ""
            if not any("\u4e00" <= char <= "\u9fff" for char in summary):
                missing.append(f"{method.upper()} {path}: {summary!r}")

    assert not missing, f"这些端点没有中文说明：{missing}"


def test_generated_auth_routes_document_their_contract():
    """登录是表单编码、注册不能指定角色——这两条差异必须写在文档里，而不是靠读代码。"""
    spec = server.create_app().openapi()

    login = spec["paths"]["/api/auth/login"]["post"]
    assert "表单编码" in login["description"]
    assert "username" in login["description"]

    register = spec["paths"]["/api/auth/register"]["post"]
    assert "普通用户" in register["description"]
    assert "没有任何请求参数能指定角色" in register["description"]

    logout = spec["paths"]["/api/auth/logout"]["post"]
    assert "失效" in logout["description"]


# ---------------------------------------------------------------------
# OpenAPI：版本只有单一来源、会话是 cookie 要在文档里声明
# ---------------------------------------------------------------------
def test_openapi_version_matches_the_package_version():
    """此前写死 `1.0.0`，与 pyproject 的 `0.1.0` 各说各话——版本是诊断信息，只能有一个来源。"""
    from app.version import APP_VERSION

    spec = server.create_app().openapi()

    assert spec["info"]["version"] == APP_VERSION
    assert spec["info"]["version"] != "1.0.0"


def test_version_falls_back_to_pyproject_when_metadata_is_missing(monkeypatch):
    """源码树直跑时没有包元数据：退回 pyproject 的 [project].version，而不是 0.0.0+unknown。"""
    from app import version as version_module

    monkeypatch.setattr(
        version_module,
        "version",
        lambda _name: (_ for _ in ()).throw(PackageNotFoundError("not installed")),
    )

    assert version_module.get_app_version() == version_module._version_from_pyproject()
    assert version_module.get_app_version() != version_module.UNKNOWN_VERSION


def test_version_is_unknown_only_when_no_source_exists(tmp_path, monkeypatch):
    from app import version as version_module

    monkeypatch.setattr(
        version_module,
        "version",
        lambda _name: (_ for _ in ()).throw(PackageNotFoundError("not installed")),
    )

    assert version_module._version_from_pyproject(tmp_path / "missing.toml") is None


def test_openapi_declares_the_cookie_session_scheme():
    """文档要能一眼看出「凭据是一个 cookie」：否则 /docs 里没有 Authorize 入口，客户端生成器
    也不知道把凭据放哪。"""
    from app.config import settings

    spec = server.create_app().openapi()
    schemes = spec["components"]["securitySchemes"]

    # 复用 fastapi-users 已声明的方案，不能再造一个等价的
    assert list(schemes) == ["APIKeyCookie"]
    scheme = schemes["APIKeyCookie"]
    assert scheme["type"] == "apiKey"
    assert scheme["in"] == "cookie"
    assert scheme["name"] == settings.auth_cookie_name
    assert "HttpOnly" in scheme["description"]


def test_openapi_marks_session_endpoints_but_not_the_public_ones():
    """公开端点若被标上认证要求，客户端生成器会在登录前就伸手要凭据（死循环）。"""
    spec = server.create_app().openapi()

    assert spec["paths"]["/api/chat"]["post"]["security"] == [{"APIKeyCookie": []}]
    assert spec["paths"]["/api/models"]["get"]["security"] == [{"APIKeyCookie": []}]
    assert spec["paths"]["/api/sync/pull"]["get"]["security"] == [{"APIKeyCookie": []}]
    assert spec["paths"]["/api/auth/login"]["post"].get("security") is None
    assert spec["paths"]["/api/auth/register"]["post"].get("security") is None


def test_openapi_marks_token_only_auth_routes_as_public():
    """reset-password 与 mfa/verify 只凭令牌 / 半程令牌，不依赖当前会话 cookie。

    `_PUBLIC_PATHS` 漏了这两条时，生成的 OpenAPI 会标 `APIKeyCookie`，客户端生成器在
    尚未登录时就会伸手要会话 cookie（与 login/register 同一个死循环）。
    """
    spec = server.create_app().openapi()

    for path in ("/api/auth/reset-password", "/api/auth/mfa/verify"):
        assert path in server._PUBLIC_PATHS
        assert spec["paths"][path]["post"].get("security") is None


def test_every_operation_outside_the_public_list_requires_the_cookie():
    """新增一个公开端点必须显式改清单，而不是悄悄多出一个没有认证说明的接口。"""
    spec = server.create_app().openapi()

    missing = []
    for path, methods in spec["paths"].items():
        if path in server._PUBLIC_PATHS:
            continue
        for method, operation in methods.items():
            if method.lower() not in server._HTTP_METHODS:
                continue
            if operation.get("security") != [{"APIKeyCookie": []}]:
                missing.append(f"{method.upper()} {path}")

    assert not missing, f"这些端点没写认证要求：{missing}"


def test_public_path_list_does_not_contain_ghost_endpoints():
    """清单里写一个不存在的路径等于给后来者挖坑：它永远不会被校验到。"""
    spec = server.create_app().openapi()

    ghosts = sorted(path for path in server._PUBLIC_PATHS if path not in spec["paths"])
    assert not ghosts, f"公开端点清单里有不存在的路径：{ghosts}"


# ---------------------------------------------------------------------
# 装配：中间件顺序与认证闸门
# ---------------------------------------------------------------------


def test_middleware_order_keeps_the_three_wiring_promises():
    """顺序本身就是实现：`add_middleware` 后注册的更外层，列表顺序即「由外到内」。

    这套顺序承载三条承诺，任何一条错序都不会让行为用例变红：

    - `CORSMiddleware` 在 `OriginGuardMiddleware` 之外：否则跨站 403 没有 CORS 头，
      浏览器读不到 `Retry-After` 与正文，前端只能显示「网络错误」。
    - `OriginGuardMiddleware` 在 `MaxBodySizeMiddleware` 之外：否则 413 先于 CSRF 判定，
      跨站请求在读/拒超大 body 之前就被当成合法请求处理。
    - `RequestContextMiddleware` 与 `SecurityHeadersMiddleware` 在最外两层：否则 413/403
      这两类由中间件自己产生的响应既没有 `X-Request-ID`，也没有安全头。
    """
    from fastapi.middleware.cors import CORSMiddleware

    from app.middleware import MaxBodySizeMiddleware, OriginGuardMiddleware, SecurityHeadersMiddleware
    from app.observability import HttpMetricsMiddleware, RequestContextMiddleware
    from app.server import UnhandledErrorMiddleware

    order = [entry.cls for entry in server.create_app().user_middleware]

    assert order == [
        SecurityHeadersMiddleware,  # 最外层：连 CORS 短路产生的响应也带安全头
        RequestContextMiddleware,  # 次外层：413/403 也带 X-Request-ID
        CORSMiddleware,  # 在守卫之外：403 也带 CORS 头
        HttpMetricsMiddleware,  # 在 CORS 之内：预检不打进请求率分母
        OriginGuardMiddleware,  # 在请求体上限之外：先判 CSRF 再读 body
        MaxBodySizeMiddleware,
        UnhandledErrorMiddleware,  # 最内层：500 也经过 CORS/安全头/请求 ID
    ]


#: 每个 router 各挑一条，覆盖三种依赖声明方式：router 级 `dependencies`（admin）、
#: 装饰器上的 `dependencies`（chat）、handler 参数里的 `Depends`（sandbox）。
_AUTH_GATED_REQUESTS = [
    ("GET", "/api/admin/providers", None),
    ("GET", "/api/admin/users", None),
    ("POST", "/api/chat", {}),
    ("GET", "/api/sandbox/status?session_id=sess_probe", None),
]


async def test_every_router_requires_login_anonymously():
    """认证闸门只有 sync 一条 HTTP 层回归锁时，删掉 `dependencies=[Depends(current_admin)]`
    或另建一个不带依赖的 router 都会让 CI 全绿，而普通用户能封号、改密钥。

    匿名请求必须 401（而不是 403/422）：依赖在请求体与查询参数校验之前解析。
    """
    import httpx

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method, path, body in _AUTH_GATED_REQUESTS:
            response = await client.request(method, path, json=body)
            assert response.status_code == 401, f"{method} {path} 匿名访问返回 {response.status_code}"


def _iter_effective_routes(routes):
    """展开惰性 include：`router.routes` 里是 `_IncludedRouter` 而不是扁平路由（FastAPI 0.142 起）。"""
    for route in routes:
        effective_candidates = getattr(route, "effective_candidates", None)
        if callable(effective_candidates):
            yield from _iter_effective_routes(effective_candidates())
        else:
            yield route


def test_login_route_carries_the_ip_rate_limit_and_logout_does_not():
    """`_limit_login_only` 是「先 `include_router` 再补依赖」的反面：它靠后置 append 再重建路由。

    顺序一挪（先 include 再 append，或换了路由对象）登录就**没有 IP 限流**，而这不会让任何用例变红。
    登出刻意不加：它被限流会让用户连登出都做不了，也不是暴力破解的目标。
    """
    from app.api.rate_limit import enforce_auth_rate_limit

    dependant_calls = {
        route.path: [dependency.call for dependency in route.dependant.dependencies]
        for route in _iter_effective_routes(server.app.routes)
        if getattr(route, "path", None) in {"/api/auth/login", "/api/auth/logout"}
    }

    assert enforce_auth_rate_limit in dependant_calls["/api/auth/login"]
    assert enforce_auth_rate_limit not in dependant_calls["/api/auth/logout"]


# ---------------------------------------------------------------------
# 停机：装配期的 httpx 客户端必须被关闭
# ---------------------------------------------------------------------
async def _noop(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
    return None


def _stub_lifespan(monkeypatch, steps: list[str], *, agent_close_raises: bool = False) -> None:
    """把 lifespan 的启动/停机副作用全部换成记录器，只留「谁被调用、顺序对不对」。

    真正的启动要连库、连对象存储、连 MCP，这些都与本条规则无关；这里关心的是
    `finally` 段里每个资源都有人关，且互相不遮蔽。
    """

    async def _close_agents() -> None:
        steps.append("agent_clients")
        if agent_close_raises:
            raise RuntimeError("aclose 失败")

    async def _seed() -> bool:
        return False

    class _FakeEngine:
        """`AsyncEngine.dispose` 是只读属性，只能在 server 模块里换掉整个 engine。"""

        async def dispose(self) -> None:
            steps.append("engine")

    def _record(name):  # noqa: ANN001, ANN202
        async def _closure(*_args, **_kwargs):  # noqa: ANN002, ANN003
            steps.append(name)

        return _closure

    monkeypatch.setattr(server, "validate_prompts", lambda: None)
    monkeypatch.setattr(server, "verify_schema_at_head", _noop)
    monkeypatch.setattr(server, "seed_default_provider", _seed)
    monkeypatch.setattr(server, "_cleanup_expired_sessions_on_startup", _noop)
    monkeypatch.setattr(server, "_sweep_sync_tombstones_on_startup", _noop)
    monkeypatch.setattr(server, "_warn_if_auth_rate_limit_is_global", lambda: None)
    monkeypatch.setattr(server, "_warn_if_provider_keys_are_undecryptable", _noop)
    monkeypatch.setattr(server, "_ensure_object_storage", _noop)
    monkeypatch.setattr(server, "_discover_mcp_tools", _noop)
    monkeypatch.setattr(server, "run_reaper", _noop)
    monkeypatch.setattr(server, "run_tombstone_sweeper", _noop)
    monkeypatch.setattr(server, "aclose_agent_clients", _close_agents)
    monkeypatch.setattr(server, "close_http_client", _record("shared_http"))
    monkeypatch.setattr(server, "close_redis", _record("redis"))
    monkeypatch.setattr(server, "_close_mcp_clients", _record("mcp"))
    monkeypatch.setattr(server, "engine", _FakeEngine())


async def test_lifespan_closes_agent_clients_on_shutdown(monkeypatch):
    """装配期每个缓存槽各建过一个 `httpx.AsyncClient`（`_build_upstream_http_client`）。

    它们不归共享客户端管，`reset_agent_cache()` 又是同步函数（关不了协程资源），
    所以唯一的关闭点就是 lifespan 的 `finally`。漏掉它的表现是连接池随缓存槽位放大、
    `--reload` / worker 回收后连接一直挂在宿主上——没有任何功能性用例会因此变红。
    """
    steps: list[str] = []
    _stub_lifespan(monkeypatch, steps)

    async with server.lifespan(server.app):
        assert steps == [], "启动阶段不该有停机动作"

    assert "agent_clients" in steps


async def test_agent_client_close_failure_does_not_mask_other_cleanup(monkeypatch):
    """`finally` 里的几段清理互不遮蔽：一个 aclose 抛异常不能让数据库连接池漏掉。"""
    steps: list[str] = []
    _stub_lifespan(monkeypatch, steps, agent_close_raises=True)

    async with server.lifespan(server.app):
        pass

    # 关闭顺序：共享 HTTP → 装配期客户端 → Redis → MCP → 数据库
    assert steps == ["shared_http", "agent_clients", "redis", "mcp", "engine"]
