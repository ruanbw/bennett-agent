"""模型目标 → 装配结果（`build_agent` 的纯装配逻辑）。

提供商凭据 / 地址变化必须换一个装配结果（否则「后台改了没生效」），备用模型要包成
`FallbackModel`。数据库解析路径（`resolve_model_target`、提供商 CRUD）的用例已随
全量/端到端层移除。
"""

from pydantic_ai.models.fallback import FallbackModel

from app.services.agent_factory import build_agent, build_provider
from app.services.model_target import ModelTarget, build_auth_headers


def test_agent_uses_the_target_upstream_model_and_base_url():
    target = ModelTarget(
        key="provider-scoped/upstream-model",
        upstream_model="upstream-model",
        provider_name="Provider",
        base_url="http://target-a.test/v1",
        api_key="sk-target-a",
    )

    agent = build_agent(target.key, target=target)

    assert agent.model.model_name == "upstream-model"
    assert str(agent.model.provider.client.base_url).startswith("http://target-a.test/v1")


def test_agent_cache_is_invalidated_when_provider_credentials_change():
    """管理员改了 API Key/地址后必须换一个装配结果，否则「后台改了没生效」。"""
    base = ModelTarget(
        key="cache-test/model",
        upstream_model="model",
        provider_name="Provider",
        base_url="http://cache-a.test/v1",
        api_key="sk-old",
    )
    first = build_agent(base.key, target=base)
    assert build_agent(base.key, target=base) is first

    rotated = ModelTarget(
        key=base.key,
        upstream_model=base.upstream_model,
        provider_name=base.provider_name,
        base_url=base.base_url,
        api_key="sk-new",
    )
    assert build_agent(rotated.key, target=rotated) is not first


def test_fallback_target_is_wrapped_in_fallback_model():
    primary = ModelTarget(
        key="fallback-test/primary",
        upstream_model="primary",
        provider_name="Provider",
        base_url="http://fallback-test.test/v1",
        api_key="sk",
    )
    fallback = ModelTarget(
        key="fallback-test/secondary",
        upstream_model="secondary",
        provider_name="Provider",
        base_url="http://fallback-test.test/v1",
        api_key="sk",
    )
    target = ModelTarget(
        key=primary.key,
        upstream_model=primary.upstream_model,
        provider_name=primary.provider_name,
        base_url=primary.base_url,
        api_key=primary.api_key,
        fallback=fallback,
    )

    agent = build_agent(target.key, target=target)

    assert isinstance(agent.model, FallbackModel)


# ---------------------------------------------------------------------
# 鉴权：auth_style / extra_headers 必须真的到达对话链路的请求头
# ---------------------------------------------------------------------


def test_api_key_style_puts_the_key_in_the_api_key_header():
    """Azure OpenAI 只认 `api-key`：只传 api_key 给 SDK 时它发 `Authorization: Bearer`，配好也 401。"""
    target = ModelTarget(
        key="azure/gpt-4o",
        upstream_model="gpt-4o",
        provider_name="Azure",
        base_url="http://azure.test/v1",
        api_key="sk-azure",
        auth_style="api-key",
    )

    client = build_provider(target).client

    assert client.default_headers["api-key"] == "sk-azure"
    # 不能同时发 Bearer：Azure 会把两个头一起看，凭据来源必须唯一。
    assert "Authorization" not in client.default_headers


def test_extra_headers_reach_the_client():
    """固定头（如 Anthropic 的 `anthropic-version`）也必须随请求发出，否则上游直接 400/401。"""
    target = ModelTarget(
        key="anthropic/claude",
        upstream_model="claude",
        provider_name="Anthropic",
        base_url="http://anthropic.test/v1",
        api_key="sk-ant",
        auth_style="x-api-key",
        extra_headers=(("anthropic-version", "2023-06-01"),),
    )

    client = build_provider(target).client

    assert client.default_headers["x-api-key"] == "sk-ant"
    assert client.default_headers["anthropic-version"] == "2023-06-01"


def test_bearer_target_adds_no_custom_auth_header():
    """bearer 交给 SDK 自己放 `Authorization`：我们自己再塞一份只会多一个不一致的来源。"""
    target = ModelTarget(
        key="gw/model",
        upstream_model="model",
        provider_name="Gateway",
        base_url="http://gw.test/v1",
        api_key="sk-gw",
    )

    client = build_provider(target).client

    assert target.auth_style == "bearer"
    assert "Authorization" not in client.default_headers
    assert "api-key" not in client.default_headers


def test_none_style_does_not_leak_a_stored_key():
    """`none` = 这个网关不收凭据：库里误存的 key 不能被发出去（与 `build_auth_headers` 同口径）。"""
    target = ModelTarget(
        key="open/gateway",
        upstream_model="model",
        provider_name="Open",
        base_url="http://open.test/v1",
        api_key="sk-should-not-leak",
        auth_style="none",
    )

    client = build_provider(target).client

    assert "Authorization" not in client.default_headers
    assert "sk-should-not-leak" not in str(client.api_key)


def test_build_auth_headers_covers_every_auth_style():
    """对话与同步共用同一份实现，这里直接锁住每种 auth_style 的落点。"""
    assert build_auth_headers("sk", "bearer") == {"Authorization": "Bearer sk"}
    assert build_auth_headers("sk", "api-key") == {"api-key": "sk"}
    assert build_auth_headers("sk", "x-api-key") == {"x-api-key": "sk"}
    assert build_auth_headers("sk", "x-goog-api-key") == {"x-goog-api-key": "sk"}
    assert build_auth_headers("sk", "none") == {}
    assert build_auth_headers(None, "bearer") == {}
    # 固定头先放、key 后覆盖同名项：库里配错了固定头也不该顶掉真凭据。
    assert build_auth_headers("sk", "api-key", {"anthropic-version": "2023-06-01", "api-key": "stale"}) == {
        "anthropic-version": "2023-06-01",
        "api-key": "sk",
    }


def test_model_target_with_headers_stays_hashable_for_the_agent_cache():
    """`ModelTarget` 是 `lru_cache` 的键：带 extra_headers 也必须是可哈希且相等即同槽位。"""

    def target() -> ModelTarget:
        return ModelTarget(
            key="cache/model",
            upstream_model="model",
            provider_name="Provider",
            base_url="http://cache.test/v1",
            api_key="sk",
            auth_style="api-key",
            extra_headers=(("x-flag", "1"),),
        )

    first = build_agent(target().key, target=target())

    assert hash(target()) == hash(target())
    assert build_agent(target().key, target=target()) is first
