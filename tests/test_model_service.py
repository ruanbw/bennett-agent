"""模型列表解析与兜底（`app/services/model_service/` 的纯函数）。

这里的关键契约有三个：

1. 兜底**不伪造思考能力**——它返回 `reasoning=False` + 空等级，从而让前端不展示
   思考等级选择器。前端侧对应 `client-frontend/src/lib/reasoning-effort.ts:levelsFor`，
   两边必须一致，否则又会出现「用户选了却请求失败」。
2. `reasoning` 是三态：True/False 只来自网关的明确表态，缺字段/类型不符是 None
   （未知），不能被压成 False。
3. 多厂商解析**只认别名表、不猜**：窗口/输出上限解析不出就留 None，绝不编一个数；
   原始条目原样保留在 `UpstreamModel.raw`，供后台回答「上游到底报了什么」。

上游交互、缓存与模型白名单的用例已随全量/端到端层移除；这里只保留直接调用即可
验证的解析与容错逻辑。
"""

import json
import logging
import uuid
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.model_service import gateway as gateway_module
from app.services.model_service import provider_repo, provider_sync, upstream
from app.services.model_service.gateway import (
    build_models_url,
    fallback_model_list,
    parse_gateway_models,
)
from app.services.model_service.upstream import (
    UpstreamModel,
    next_page_cursor,
    parse_reasoning_levels,
    parse_upstream_models,
)


# ---------------------------------------------------------------------
# 思考等级解析
# ---------------------------------------------------------------------
def test_reasoning_levels_accept_object_shape():
    assert parse_reasoning_levels([{"effort": "high"}, {"effort": "low"}]) == ["high", "low"]


def test_reasoning_levels_accept_string_shape():
    assert parse_reasoning_levels(["high", "low"]) == ["high", "low"]


def test_reasoning_levels_ignore_unknown_shapes():
    """伪造等级会让用户选了之后请求失败。"""
    assert parse_reasoning_levels([1, None, {"other": "x"}, "high"]) == ["high"]


def test_reasoning_levels_ignore_blank_and_non_string_effort():
    """`{"effort": null}` 经 str() 会变成等级 "None"，整行都该丢掉。"""
    assert parse_reasoning_levels([{"effort": None}, {"effort": 5}, {"effort": "  "}, {"effort": "high"}]) == ["high"]


def test_reasoning_levels_are_stripped_and_deduplicated():
    assert parse_reasoning_levels([" high ", "high", {"effort": "low"}, "low"]) == ["high", "low"]


@pytest.mark.parametrize("raw", [None, "high", 42, {"a": 1}])
def test_reasoning_levels_tolerate_non_list(raw):
    assert parse_reasoning_levels(raw) == []


# ---------------------------------------------------------------------
# 响应解析
# ---------------------------------------------------------------------
def test_parses_gateway_payload():
    payload = {
        "data": [
            {
                "id": "openai/gpt-4o",
                "display_name": "GPT-4o",
                "owned_by": "openai",
                "reasoning": True,
                "supported_reasoning_levels": [{"effort": "high"}],
                "context_window": 128000,
            }
        ]
    }

    result = parse_gateway_models(payload, "openai/gpt-4o", "magpie_label")

    assert result is not None
    assert result.default_model == "openai/gpt-4o"
    model = result.models[0]
    assert model.is_default is True
    assert model.name == "GPT-4o"
    assert model.provider == "openai"
    assert model.supported_reasoning_levels == ["high"]
    assert model.context_window == 128000
    assert model.reasoning is True


def test_missing_default_falls_back_to_first_model(caplog):
    """配置的默认模型不在网关列表里时，前端仍需有一个可选项。"""
    payload = {"data": [{"id": "a/one"}, {"id": "b/two"}]}

    with caplog.at_level(logging.INFO, logger="app.services.model_service"):
        result = parse_gateway_models(payload, "missing/model", "magpie_label")

    assert result is not None
    assert result.default_model == "a/one"
    assert result.models[0].is_default is True
    assert result.models[1].is_default is False
    # 静默改选会让排障失去线索，日志里要能看到「为什么不是配置的那个」
    assert "missing/model" in caplog.text
    assert "a/one" in caplog.text


def test_description_field_is_configurable():
    """字段名属于网关细节，由配置传入，不硬编码在模块里。"""
    payload = {"data": [{"id": "a/one", "vendor_label": "厂商标签"}]}

    assert parse_gateway_models(payload, "a/one", "vendor_label").models[0].description == "厂商标签"
    # 未提供展示名时回退为 'provider id'（沿袭原有行为，即使看着有点冗余）
    assert parse_gateway_models(payload, "a/one", "absent_field").models[0].description == "a a/one"


def test_description_falls_back_to_provider_and_display_name():
    payload = {"data": [{"id": "openai/gpt-4o", "display_name": "GPT-4o"}]}

    assert parse_gateway_models(payload, "openai/gpt-4o", "absent").models[0].description == "openai GPT-4o"


def test_derives_provider_from_id_when_absent():
    payload = {"data": [{"id": "openai/gpt-4o"}]}

    assert parse_gateway_models(payload, "openai/gpt-4o", "x").models[0].provider == "openai"


def test_provider_is_custom_without_namespace():
    payload = {"data": [{"id": "plain-model"}]}

    assert parse_gateway_models(payload, "plain-model", "x").models[0].provider == "Custom"


def test_skips_entries_without_id():
    payload = {"data": [{"display_name": "no id"}, {"id": "a/one"}]}

    assert len(parse_gateway_models(payload, "a/one", "x").models) == 1


# ---------------------------------------------------------------------
# 条目级容错（坏条目只丢自己）
# ---------------------------------------------------------------------
def test_bad_entry_does_not_discard_the_whole_list(caplog):
    """回归：此前任一条目抛 ValidationError 都会被外层吞掉，整份列表只剩兜底模型。"""
    payload = {
        "data": [
            {"id": 123},
            {"id": "a/one"},
            {"id": "b/two", "display_name": 5},
            {"id": "c/three"},
        ]
    }

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        result = parse_gateway_models(payload, "a/one", "x")

    assert result is not None
    assert [m.id for m in result.models] == ["a/one", "c/three"]
    assert result.default_model == "a/one"
    # 日志要能定位到具体条目：序号 + id
    assert "index=0" in caplog.text
    assert "index=2" in caplog.text
    assert "b/two" in caplog.text


def test_int_like_strings_are_parsed():
    payload = {"data": [{"id": "a/one", "context_window": "200000", "max_output_tokens": " 8192 "}]}

    model = parse_gateway_models(payload, "a/one", "x").models[0]

    assert model.context_window == 200000
    assert model.max_output_tokens == 8192


@pytest.mark.parametrize("value", ["128k", "abc", None, 1.5, True, [128000]])
def test_unparseable_int_fields_are_none_not_fabricated(value):
    """不做单位换算也不猜：前端会拿这个数字做判断，编一个比空着更糟。"""
    payload = {"data": [{"id": "a/one", "context_window": value, "max_output_tokens": value}]}

    model = parse_gateway_models(payload, "a/one", "x").models[0]

    assert model.context_window is None
    assert model.max_output_tokens is None


@pytest.mark.parametrize(
    "payload",
    [{}, {"data": "not a list"}, {"data": []}, [], None, "nope", {"data": [{"display_name": "x"}]}],
)
def test_unusable_payloads_return_none(payload):
    assert parse_gateway_models(payload, "openai/gpt-4o", "x") is None


# ---------------------------------------------------------------------
# reasoning 三态
# ---------------------------------------------------------------------
def test_reasoning_is_none_when_gateway_omits_the_field():
    """「网关没说」不能当成「明确不支持」，否则前端会白白隐藏思考等级选择器。"""
    model = parse_gateway_models({"data": [{"id": "a/one"}]}, "a/one", "x").models[0]

    assert model.reasoning is None


def test_reasoning_false_is_preserved():
    model = parse_gateway_models({"data": [{"id": "a/one", "reasoning": False}]}, "a/one", "x").models[0]

    assert model.reasoning is False


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_reasoning_non_bool_is_unknown(value):
    model = parse_gateway_models({"data": [{"id": "a/one", "reasoning": value}]}, "a/one", "x").models[0]

    assert model.reasoning is None


# ---------------------------------------------------------------------
# 兜底
# ---------------------------------------------------------------------
def test_fallback_does_not_fabricate_reasoning():
    """刻意不伪造：前端据此隐藏思考等级选择器。"""
    fallback = fallback_model_list("openai/gpt-4o")
    model = fallback.models[0]

    assert model.reasoning is False
    assert model.supported_reasoning_levels == []
    assert model.is_default is True


def test_fallback_splits_namespace():
    model = fallback_model_list("openai/gpt-4o").models[0]

    assert (model.provider, model.name) == ("openai", "gpt-4o")


def test_fallback_without_namespace():
    model = fallback_model_list("plain-model").models[0]

    assert (model.provider, model.name) == ("Custom", "plain-model")


# ---------------------------------------------------------------------
# 多厂商信封与字段别名（upstream.parse_upstream_models）
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "payload",
    [
        {"data": [{"id": "a/one"}]},  # OpenAI 系（绝大多数厂商）
        {"models": [{"id": "a/one"}]},  # Gemini / Ollama 原生
        [{"id": "a/one"}],  # Together 的裸数组
    ],
)
def test_envelope_variants(payload):
    assert [entry.model_id for entry in parse_upstream_models(payload, "x")] == ["a/one"]


def test_raw_entry_is_preserved_verbatim():
    """原始条目是同步白名单之外信息的唯一去处，必须原封不动。"""
    raw = {
        "id": "openai/gpt-4o",
        "owned_by": "openai",
        "created": 1700000000,
        "pricing": {"prompt": "0.0001"},
    }

    entry = parse_upstream_models({"data": [raw]}, "magpie_label")[0]

    assert entry.raw == raw
    assert entry.raw is raw


def test_openrouter_style_entry():
    """OpenRouter：name 是展示名、top_provider 里是实际生效的上限、能力靠 supported_parameters。"""
    raw = {
        "id": "openai/gpt-4o",
        "name": "OpenAI: GPT-4o",
        "description": "GPT-4o via OpenRouter",
        "context_length": 128000,
        "top_provider": {"context_length": 111000, "max_completion_tokens": 16384},
        "supported_parameters": ["tools", "reasoning"],
        "pricing": {"prompt": "0.0001"},
    }

    entry = parse_upstream_models({"data": [raw]}, "magpie_label")[0]

    assert entry.model_id == "openai/gpt-4o"
    assert entry.display_name == "OpenAI: GPT-4o"
    assert entry.description == "GPT-4o via OpenRouter"
    # top_provider 比自报的 context_length 更保守，预算用它更安全
    assert entry.context_window == 111000
    assert entry.max_output_tokens == 16384
    assert entry.reasoning is True


def test_groq_style_entry():
    raw = {"id": "llama-3.3-70b", "owned_by": "meta", "context_window": 131072, "max_completion_tokens": 32768}

    entry = parse_upstream_models({"data": [raw]}, "magpie_label")[0]

    assert (entry.context_window, entry.max_output_tokens) == (131072, 32768)
    assert entry.reasoning is None  # Groq 没给思考信息，不能编


def test_anthropic_style_entry():
    """Anthropic：窗口叫 max_input_tokens、输出叫 max_tokens、思考在 capabilities 里。"""
    raw = {
        "type": "model",
        "id": "claude-sonnet-4-5",
        "display_name": "Claude Sonnet 4.5",
        "max_input_tokens": 200000,
        "max_tokens": 64000,
        "capabilities": {"thinking": True},
    }

    entry = parse_upstream_models({"data": [raw]}, "magpie_label")[0]

    assert (entry.display_name, entry.context_window, entry.max_output_tokens, entry.reasoning) == (
        "Claude Sonnet 4.5",
        200000,
        64000,
        True,
    )


def test_gemini_native_entry_strips_models_prefix():
    """Gemini 原生：信封是 models、id 带 `models/` 前缀、字段是驼峰。"""
    raw = {
        "name": "models/gemini-2.5-pro",
        "displayName": "Gemini 2.5 Pro",
        "description": "desc",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "thinking": True,
    }

    entry = parse_upstream_models({"models": [raw]}, "magpie_label")[0]

    assert (entry.model_id, entry.display_name) == ("gemini-2.5-pro", "Gemini 2.5 Pro")
    assert (entry.context_window, entry.max_output_tokens, entry.reasoning) == (1048576, 65536, True)


def test_ollama_tags_entry():
    """Ollama 原生：id 在 name/model，思考在 capabilities 枚举数组里。"""
    raw = {
        "name": "qwen3:8b",
        "model": "qwen3:8b",
        "details": {"parameter_size": "8.2B"},
        "capabilities": ["completion", "thinking"],
    }

    entry = parse_upstream_models({"models": [raw]}, "magpie_label")[0]

    assert entry.model_id == "qwen3:8b"
    assert entry.reasoning is True
    assert entry.context_window is None  # /api/tags 不报窗口，留空而不是猜


def test_ark_and_mistral_aliases():
    ark = parse_upstream_models(
        {"data": [{"id": "ep-1", "token_limits": {"context_window": 256000, "max_output_token_length": 32768}}]},
        "x",
    )[0]
    assert (ark.context_window, ark.max_output_tokens) == (256000, 32768)

    mistral = parse_upstream_models(
        {"data": [{"id": "mistral-large", "name": "Mistral Large", "max_context_length": 131072}]},
        "x",
    )[0]
    assert (mistral.display_name, mistral.context_window) == ("Mistral Large", 131072)


def test_reasoning_is_never_derived_false():
    """能力表里没列 thinking 不等于不支持：列表不完整是常态。"""
    entry = parse_upstream_models(
        {"data": [{"id": "a/one", "capabilities": {"vision": True}, "supported_parameters": ["tools"]}]},
        "x",
    )[0]

    assert entry.reasoning is None


def test_unparseable_window_is_none_not_fabricated():
    """别名表之外/解析不出的字段一律 None——预算会拿这个数砍请求，编造比缺失危险。"""
    entry = parse_upstream_models({"data": [{"id": "a/one", "context_window": "128k", "max_tokens": True}]}, "x")[0]

    assert entry.context_window is None
    assert entry.max_output_tokens is None


def test_build_models_url_versioned_bases():
    """路径里已有版本段的地址直接拼 /models；裸主机才补 /v1/models。"""
    assert build_models_url("http://localhost:4000") == "http://localhost:4000/v1/models"
    assert build_models_url("https://api.openai.com/v1") == "https://api.openai.com/v1/models"
    assert build_models_url("https://open.bigmodel.cn/api/paas/v4") == "https://open.bigmodel.cn/api/paas/v4/models"
    assert (
        build_models_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/openai/models"
    )
    assert (
        build_models_url("https://ark.cn-beijing.volces.com/api/v3")
        == "https://ark.cn-beijing.volces.com/api/v3/models"
    )


def test_next_page_cursor_only_for_anthropic_shape():
    """游标只认 has_more + last_id；认错形状等于对不分页的上游反复重打第一页。"""
    assert next_page_cursor({"data": [], "has_more": True, "last_id": "claude-a"}) == "claude-a"
    assert next_page_cursor({"data": [], "has_more": False, "last_id": "claude-a"}) is None
    assert next_page_cursor({"data": [], "has_more": True}) is None  # 没有 last_id，翻不了页
    assert next_page_cursor({"data": [{"id": "x"}]}) is None
    assert next_page_cursor([{"id": "x"}]) is None
    assert next_page_cursor(None) is None


# ---------------------------------------------------------------------
# 同步的更新分支：上游省略的字段不能覆盖管理员手填值
# ---------------------------------------------------------------------


def _manual_row(**overrides):  # noqa: ANN001, ANN202 - ProviderModel 替身不需要注解
    """一条「管理员手填过」的库行（不连库：`ProviderModel` 可以在内存里构造）。"""
    from app.db import ProviderModel

    fields = {
        "model_id": "vendor/model",
        "display_name": "手填的名字",
        "description": "手填的描述",
        "reasoning": True,
        "supported_reasoning_levels": ["low", "high"],
        "context_window": 200000,
        "max_output_tokens": 8192,
    }
    fields.update(overrides)
    return ProviderModel(**fields)


def _entry(raw: dict):  # noqa: ANN001, ANN202 - 上游条目
    return parse_upstream_models({"data": [raw]}, "magpie_label")[0]


def test_sync_update_keeps_manual_fields_when_upstream_omits_them():
    """多数厂商 `/v1/models` 只返回 id/owned_by：无条件覆盖会把后台手填的展示名、描述、
    思考能力与等级全部抹掉。等级被清空最危险——`validate_reasoning_effort` 会因为
    「无法校验」而放行任意等级，用户选了模型不支持的等级直接 400。
    """
    from app.services.model_service.provider_sync import _merge_upstream_entry

    row = _manual_row()
    entry = _entry({"id": "vendor/model", "owned_by": "vendor"})

    _merge_upstream_entry(row, entry, description_field="magpie_label")

    assert row.display_name == "手填的名字"
    assert row.description == "手填的描述"
    assert row.reasoning is True
    assert row.supported_reasoning_levels == ["low", "high"]
    assert row.context_window == 200000
    assert row.max_output_tokens == 8192


def test_sync_update_keeps_manual_display_name_when_upstream_only_repeats_the_id():
    """Ollama / Gemini 原生的 `name` 就是 id 本身：那不算上游给了展示名。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    row = _manual_row(model_id="qwen3:8b", display_name="Qwen3 8B")

    _merge_upstream_entry(row, _entry({"name": "qwen3:8b"}), description_field="magpie_label")

    assert row.display_name == "Qwen3 8B"


def test_sync_update_keeps_manual_description_when_upstream_has_no_description_field():
    """`_extract_description` 缺字段时会编一条 `{owned_by} {display_name}` 兜底文案：
    拿它当「上游给了描述」会把管理员写的描述换成一句没信息量的默认值。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    row = _manual_row()

    _merge_upstream_entry(row, _entry({"id": "vendor/model", "owned_by": "vendor"}), description_field="magpie_label")

    assert row.description == "手填的描述"


def test_sync_update_overwrites_fields_the_upstream_actually_declares():
    """反向约束：上游确实表态时必须跟上，否则「同步」就成了空操作。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    row = _manual_row()
    entry = _entry(
        {
            "id": "vendor/model",
            "display_name": "Vendor Model v2",
            "description": "上游描述",
            "reasoning": False,
            "supported_reasoning_levels": ["minimal"],
            "context_window": 400000,
            "max_output_tokens": 16384,
        }
    )

    _merge_upstream_entry(row, entry, description_field="magpie_label")

    assert row.display_name == "Vendor Model v2"
    assert row.description == "上游描述"
    # False 也是上游的表态（区别于 None = 上游没说）
    assert row.reasoning is False
    assert row.supported_reasoning_levels == ["minimal"]
    assert (row.context_window, row.max_output_tokens) == (400000, 16384)


def test_sync_update_uses_the_configured_description_field():
    """描述字段名由 `MODEL_DESCRIPTION_FIELD` 决定：配了别名时也要认。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    row = _manual_row()
    entry = _entry({"id": "vendor/model", "magpie_label": "标签描述"})

    _merge_upstream_entry(row, entry, description_field="magpie_label")

    assert row.description == "标签描述"


# ---------------------------------------------------------------------
# 上下文窗口的可用区间：太大/太小的上游数据不许写成「这个模型 100% 不可用」
# ---------------------------------------------------------------------


@pytest.mark.parametrize("value", [1, 1024, 2048, 4095, -1, 10**10, 2**31])
def test_upstream_context_window_outside_the_usable_range_is_treated_as_unknown(value):
    """区间外的窗口必须变成 None（未知），而不是被写进库。

    `context_window=1024` 时 `build_budget` 扣掉系统提示词（约 1572 token）与工具 schema 后
    `limit_tokens = max(..., 0) = 0`，该模型下每轮对话都判超限；`2**31` 则溢出 PG `INTEGER`，
    asyncpg 抛 `DataError`（不是 `IntegrityError`）→ 同步接口 500。两种都不该由上游的脏数据决定。
    """
    from app.services.model_service.provider_sync import _usable_context_window

    assert _usable_context_window(value, model_id="vendor/model") is None


@pytest.mark.parametrize("value", [4096, 128_000, 10_000_000])
def test_upstream_context_window_inside_the_range_is_kept(value):
    """反向约束：区间内的值原样保留，不能因为「防守」把所有窗口都清成未知。"""
    from app.services.model_service.provider_sync import _usable_context_window

    assert _usable_context_window(value, model_id="vendor/model") == value


@pytest.mark.parametrize("value", [0, -1, 1023, 10_000_001, 2**31])
def test_upstream_output_tokens_outside_the_usable_range_is_treated_as_unknown(value):
    """输出上限与窗口同一套边界：0/负值会让模型被当成不能输出，2**31 溢出 PG INTEGER。"""
    from app.services.model_service.provider_sync import _usable_max_output_tokens

    assert _usable_max_output_tokens(value, model_id="vendor/model") is None


@pytest.mark.parametrize("value", [1024, 8192, 10_000_000])
def test_upstream_output_tokens_inside_the_range_is_kept(value):
    from app.services.model_service.provider_sync import _usable_max_output_tokens

    assert _usable_max_output_tokens(value, model_id="vendor/model") == value


def test_upstream_context_window_must_satisfy_the_manual_input_bounds():
    """同步与手填共用同一对边界：两处各写一份，就会出现「后台填 1024 被拒、同步写 1024 进库」。"""
    from app.schemas.admin import MAX_CONTEXT_WINDOW, MIN_CONTEXT_WINDOW
    from app.services.model_service.provider_sync import (
        MAX_CONTEXT_WINDOW as SYNC_MAX,
    )
    from app.services.model_service.provider_sync import (
        MIN_CONTEXT_WINDOW as SYNC_MIN,
    )

    assert (MIN_CONTEXT_WINDOW, MAX_CONTEXT_WINDOW) == (SYNC_MIN, SYNC_MAX)


@pytest.mark.parametrize("value", [1, 1024, 2048, 4095])
def test_manual_context_window_below_4096_is_rejected_by_the_schema(value):
    """1024 必须被 422 拒掉：它是本轮修复的核心——低于 4096 的窗口等于「这个模型永远不可用」。"""
    from pydantic import ValidationError

    from app.schemas.admin import ModelCreate, ModelUpdate

    with pytest.raises(ValidationError):
        ModelCreate(model_id="openai/x", context_window=value)
    with pytest.raises(ValidationError):
        ModelUpdate(context_window=value)

    # 4096 正好是能够用的下界（系统提示词 + 工具 schema + 回答预留之后仍为正）
    assert ModelCreate(model_id="openai/x", context_window=4096).context_window == 4096


def test_sync_merge_ignores_an_unusable_upstream_window():
    """上游报 1 时既不改掉手填值，也不把库写成 1024：两种情况都只当「上游没说」。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    manual = _manual_row(context_window=200000)
    _merge_upstream_entry(manual, _entry({"id": "vendor/model", "context_window": 1}), description_field="x")
    assert manual.context_window == 200000

    # 新行（没有手填值）遇到同样的脏数据：保持 None，而不是变成 1024
    blank = _manual_row(context_window=None, max_output_tokens=None)
    _merge_upstream_entry(blank, _entry({"id": "vendor/model", "context_window": 2048}), description_field="x")
    assert blank.context_window is None


def test_upstream_display_name_fields_match_the_parser():
    """`provider_sync.UPSTREAM_DISPLAY_NAME_FIELDS` 必须与解析器认可的字段逐字一致。

    两处漂移的症状是「上游明明给了展示名，同步却不更新」（或反过来覆盖手填值），
    而解析器在 `upstream.py`，判断在 `provider_sync.py`，不锁一句就会静默分叉。
    """
    from app.services.model_service import upstream
    from app.services.model_service.provider_sync import UPSTREAM_DISPLAY_NAME_FIELDS

    assert set(UPSTREAM_DISPLAY_NAME_FIELDS) == set(upstream._DISPLAY_NAME_KEYS) | set(  # noqa: SLF001
        upstream._DISPLAY_FALLBACK_KEYS  # noqa: SLF001
    )


# ---------------------------------------------------------------------
# 上游模型列表无上限防护：字节 / 条目数 / 单条字段
#
# 阈值常量都 monkeypatch 成小值，不分配大对象。假客户端走 httpx 的 `client.stream`
# 形状（`get_bounded_json` 的流式路径）；`consumed` 记录已吐出的块数，用来断言超限时
# 在中途中止、没有把整包读完。
# ---------------------------------------------------------------------


class _FakeStreamResponse:
    def __init__(self, chunks, *, status_code=200):  # noqa: ANN001, ANN202 - 替身不需要注解
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = {}
        self.consumed = 0

    async def aiter_bytes(self):  # noqa: ANN202
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


class _FakeStreamContext:
    def __init__(self, response):  # noqa: ANN001 - 替身不需要注解
        self._response = response

    async def __aenter__(self):  # noqa: ANN202
        return self._response

    async def __aexit__(self, *_exc):  # noqa: ANN001, ANN202
        return False


class _FakeStreamingClient:
    """按 httpx `AsyncClient.stream(...)` 的形状替身：每次调用取下一份预设响应。"""

    def __init__(self, responses):  # noqa: ANN001 - 替身不需要注解
        self._responses = list(responses)
        self.calls = []

    def stream(self, method, url, **kwargs):  # noqa: ANN001, ANN202 - 同上
        self.calls.append((method, url, kwargs))
        return _FakeStreamContext(self._responses.pop(0))


def _stream_payload_response(payload, *, status_code=200):  # noqa: ANN001, ANN202
    return _FakeStreamResponse([json.dumps(payload).encode("utf-8")], status_code=status_code)


class _FakeSessionCtx:
    """只当事务边界：计数进入/commit，用来断言「抛错时没有写库」。"""

    def __init__(self) -> None:
        self.entered = False
        self.commits = 0

    async def __aenter__(self):  # noqa: ANN202
        self.entered = True
        return self

    async def __aexit__(self, *_exc):  # noqa: ANN001, ANN202
        return False

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


def _provider_stub():  # noqa: ANN202 - ProviderModel 替身不需要注解
    from app.db import ModelProvider

    return ModelProvider(
        id=uuid.uuid4(),
        name="上游网关",
        slug="upstream",
        base_url="https://upstream.example/v1",
        api_key="sk-test",
        auth_style="bearer",
        extra_headers={},
        enabled=True,
    )


def _bare_entry(model_id: str, **overrides) -> UpstreamModel:  # noqa: ANN003 - 替身不需要注解
    """绕过解析层手工构造的条目：写库路径的最后一道上限就靠它验证。"""
    fields = {
        "model_id": model_id,
        "display_name": None,
        "description": None,
        "owned_by": "vendor",
        "reasoning": None,
        "raw": {"id": model_id},
    }
    fields.update(overrides)
    return UpstreamModel(**fields)  # noqa: ANN001 - 同上


async def _noop_async(*_args, **_kwargs):  # noqa: ANN001, ANN202
    return None


async def test_sync_fetch_over_byte_limit_aborts_without_writing(monkeypatch, caplog):
    """响应体超过字节上限 → 抛既有 `ProviderFetchError`、不重试、不写库。

    上限 monkeypatch 成 32 字节：三块各 20 字节的正文在第二块就越界，`consumed=2` 证明是
    流式中途中止而不是先整包读入再截断；调用次数为 1 证明响应过大不走网络错误的重试路径。
    """
    from app.services.model_service.errors import ProviderFetchError

    monkeypatch.setattr(upstream, "MAX_UPSTREAM_RESPONSE_BYTES", 32)
    provider = _provider_stub()
    response = _FakeStreamResponse([b"x" * 20, b"y" * 20, b"z" * 20])
    client = _FakeStreamingClient([response])
    session = _FakeSessionCtx()
    inserted: list[dict] = []

    async def fake_insert(_session, **kwargs):  # noqa: ANN001, ANN202
        inserted.append(kwargs)

    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)
    monkeypatch.setattr(provider_sync, "reject_private_target", _noop_async)
    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: session)
    monkeypatch.setattr(provider_sync.provider_repo, "insert_model", fake_insert)

    async def fake_get_provider(_provider_id):  # noqa: ANN001, ANN202
        return provider

    monkeypatch.setattr(provider_sync, "get_provider", fake_get_provider)

    with (
        caplog.at_level(logging.WARNING, logger="app.services.model_service"),
        pytest.raises(ProviderFetchError) as excinfo,
    ):
        await provider_sync.sync_provider_models(provider.id)

    assert "响应过大" in str(excinfo.value)
    assert response.consumed == 2  # 第二块越界即中止，第三块没有被读入
    assert len(client.calls) == 1  # 响应过大不重试
    assert inserted == [] and session.entered is False and session.commits == 0
    assert "响应过大" in caplog.text
    assert "upstream.example" in caplog.text


async def test_sync_fetch_small_streamed_response_is_unchanged(monkeypatch):
    """正常小响应经流式路径解析：id、鉴权头与超时参数与改版前一致。"""
    provider = _provider_stub()
    client = _FakeStreamingClient(
        [_stream_payload_response({"data": [{"id": "a/one"}, {"id": "b/two", "description": "二号"}]})]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)
    monkeypatch.setattr(provider_sync, "reject_private_target", _noop_async)

    entries = await provider_sync._fetch_remote_models(provider)  # noqa: SLF001

    assert [entry.model_id for entry in entries] == ["a/one", "b/two"]
    assert entries[1].description == "二号"
    method, url, kwargs = client.calls[0]
    assert method == "GET"
    assert url == "https://upstream.example/v1/models"
    assert kwargs["headers"] == {"Authorization": "Bearer sk-test"}
    assert kwargs["params"] is None
    assert kwargs["timeout"] == provider_sync.PROVIDER_SYNC_TIMEOUT_SECONDS


def test_entry_count_limit_stops_at_cap_and_keeps_collected(monkeypatch, caplog):
    """条目数超上限 → 收集在上限处停住、已收集全部保留（不整批作废），`source` 进告警行。"""
    monkeypatch.setattr(upstream, "MAX_UPSTREAM_MODEL_ENTRIES", 3)
    payload = {"data": [{"id": f"v/m{i}"} for i in range(5)]}

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = parse_upstream_models(payload, "x", source="provider_id=p1 url=https://up.example/v1/models")

    assert [entry.model_id for entry in entries] == ["v/m0", "v/m1", "v/m2"]
    assert "超过数量上限" in caplog.text
    assert "provider_id=p1" in caplog.text
    assert "已收集=3" in caplog.text


async def test_sync_entry_count_limit_is_cumulative_across_pages(monkeypatch, caplog):
    """跨页累计同样钉住：第二页在上限处截断并停止拉后续页，游标参数本身不改。"""
    from app.services.model_service.provider_sync import _collect_upstream_entries

    monkeypatch.setattr(upstream, "MAX_UPSTREAM_MODEL_ENTRIES", 3)
    provider = _provider_stub()
    client = _FakeStreamingClient(
        [
            _stream_payload_response(
                {"data": [{"id": "a/one"}, {"id": "b/two"}], "has_more": True, "last_id": "b/two"}
            ),
            _stream_payload_response({"data": [{"id": "c/three"}, {"id": "d/four"}]}),
        ]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert [entry.model_id for entry in entries] == ["a/one", "b/two", "c/three"]
    assert len(client.calls) == 2
    assert client.calls[1][2]["params"] == {"after_id": "b/two"}  # 分页游标形状不变
    assert "累计超过数量上限" in caplog.text
    assert "upstream.example" in caplog.text


# ---------------------------------------------------------------------
# 分页停滞检测与跨页去重
#
# 上游无视分页参数恒回同一页时，不该靠 SYNC_MAX_PAGES 兜底把同一页重复计入几十次：
# 签名（下一页参数 ∨ 本页条目 id 序列）与上一轮相同即停。links.next 形状在本仓只经
# `next_page_offset` 取其 offset 参数（见 upstream.next_page_offset），没有逐字跟随
# next URL 的路径，故「links.next 恒定」等价于「offset 参数恒定」。
# ---------------------------------------------------------------------


async def test_sync_cursor_stall_stops_when_upstream_ignores_after_id(monkeypatch, caplog):
    """游标式：上游无视 after_id 恒回同一页（last_id 每轮不变）→ 第二轮即停滞，不打满页数上限。"""
    from app.services.model_service.provider_sync import _collect_upstream_entries

    provider = _provider_stub()
    payload = {"data": [{"id": "a/one"}, {"id": "b/two"}], "has_more": True, "last_id": "b/two"}
    client = _FakeStreamingClient([_stream_payload_response(payload) for _ in range(20)])
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert len(client.calls) == 2  # 远小于 20 页上限：停滞在第二轮就被检出
    assert client.calls[1][2]["params"] == {"after_id": "b/two"}
    assert [entry.model_id for entry in entries] == ["a/one", "b/two"]
    assert "分页停滞" in caplog.text
    assert "upstream.example" in caplog.text
    assert "已收集=2" in caplog.text


async def test_sync_offset_stall_stops_when_upstream_ignores_offset(monkeypatch, caplog):
    """offset 式：上游无视 offset 恒回第一页、但 links.next 里的 offset 逐轮递增。

    本地 offset 必然前进，单看下一页参数永远检不出停滞——靠本页条目 id 序列与上一页
    完全相同这一兜底信号在第二轮停下。
    """
    from app.services.model_service.provider_sync import _collect_upstream_entries

    provider = _provider_stub()
    client = _FakeStreamingClient(
        [
            _stream_payload_response(
                {
                    "data": [{"id": "a/one"}, {"id": "b/two"}],
                    "links": {"next": f"/v1/models?offset={(index + 1) * 2}"},
                }
            )
            for index in range(20)
        ]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert len(client.calls) == 2
    assert client.calls[1][2]["params"] == {"offset": "2"}  # offset 确实在前进，参数签名扫不出停滞
    assert [entry.model_id for entry in entries] == ["a/one", "b/two"]
    assert "分页停滞" in caplog.text
    assert "本页条目序列与上一页相同" in caplog.text
    assert "已收集=2" in caplog.text


async def test_sync_links_next_stall_stops_when_next_offset_never_advances(monkeypatch, caplog):
    """links.next 式：next 链接恒为同一 offset（本仓该形状只取 offset 参数）→ 参数签名停滞。"""
    from app.services.model_service.provider_sync import _collect_upstream_entries

    provider = _provider_stub()
    payload = {
        "data": [{"id": "a/one"}, {"id": "b/two"}],
        "links": {"next": "/v1/models?offset=2"},
    }
    client = _FakeStreamingClient([_stream_payload_response(payload) for _ in range(20)])
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert len(client.calls) == 2
    assert client.calls[1][2]["params"] == {"offset": "2"}
    assert [entry.model_id for entry in entries] == ["a/one", "b/two"]
    assert "分页停滞" in caplog.text
    assert "下一页参数与上一轮相同" in caplog.text
    assert "已收集=2" in caplog.text


async def test_sync_normal_three_pages_are_all_collected(monkeypatch, caplog):
    """回归：三页互不相同、游标正常前进 → 三页全拉，条目与计数正确，不误报停滞。"""
    from app.services.model_service.provider_sync import _collect_upstream_entries

    provider = _provider_stub()
    client = _FakeStreamingClient(
        [
            _stream_payload_response(
                {"data": [{"id": "a/one"}, {"id": "b/two"}], "has_more": True, "last_id": "b/two"}
            ),
            _stream_payload_response(
                {"data": [{"id": "c/three"}, {"id": "d/four"}], "has_more": True, "last_id": "d/four"}
            ),
            _stream_payload_response({"data": [{"id": "e/five"}]}),
        ]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert len(client.calls) == 3
    assert client.calls[0][2]["params"] is None
    assert client.calls[1][2]["params"] == {"after_id": "b/two"}
    assert client.calls[2][2]["params"] == {"after_id": "d/four"}
    assert [entry.model_id for entry in entries] == ["a/one", "b/two", "c/three", "d/four", "e/five"]
    assert "分页停滞" not in caplog.text


async def test_sync_overlapping_pages_continue_and_dedupe(monkeypatch, caplog):
    """回归兼容：游标持续前进但页间有重复 id → 不误判停滞，拉完且按 model_id 去重计数。

    三页原始 8 条、去重后 5 条；相邻两页的 id 序列并不完全相同，故停滞检测不触发。
    """
    from app.services.model_service.provider_sync import _collect_upstream_entries

    provider = _provider_stub()
    client = _FakeStreamingClient(
        [
            _stream_payload_response(
                {
                    "data": [{"id": "a/one"}, {"id": "b/two"}, {"id": "c/three"}],
                    "has_more": True,
                    "last_id": "c/three",
                }
            ),
            _stream_payload_response(
                {
                    "data": [{"id": "b/two"}, {"id": "c/three"}, {"id": "d/four"}],
                    "has_more": True,
                    "last_id": "d/four",
                }
            ),
            _stream_payload_response({"data": [{"id": "d/four"}, {"id": "e/five"}]}),
        ]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert len(client.calls) == 3
    assert [entry.model_id for entry in entries] == ["a/one", "b/two", "c/three", "d/four", "e/five"]
    assert "分页停滞" not in caplog.text


async def test_sync_entry_cap_counts_only_deduped_entries(monkeypatch, caplog):
    """去重口径与条目上限一致：重叠条目不占上限名额，上限只被首见的新条目耗尽。

    上限钉成 3：第一页 a/b 入册 2 条，第二页与之重叠的 b 不占名额、c 补满到 3 条，
    第三页的新条目 d 才在上限处截断（原始计数口径下第二页就会被截错位）。
    """
    from app.services.model_service.provider_sync import _collect_upstream_entries

    monkeypatch.setattr(upstream, "MAX_UPSTREAM_MODEL_ENTRIES", 3)
    provider = _provider_stub()
    client = _FakeStreamingClient(
        [
            _stream_payload_response(
                {"data": [{"id": "a/one"}, {"id": "b/two"}], "has_more": True, "last_id": "b/two"}
            ),
            _stream_payload_response(
                {"data": [{"id": "b/two"}, {"id": "c/three"}], "has_more": True, "last_id": "c/three"}
            ),
            _stream_payload_response({"data": [{"id": "d/four"}]}),
        ]
    )
    monkeypatch.setattr(provider_sync, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = await _collect_upstream_entries(provider, provider.base_url + "/models", {})

    assert [entry.model_id for entry in entries] == ["a/one", "b/two", "c/three"]
    assert len(client.calls) == 3
    assert "累计超过数量上限" in caplog.text
    assert "已收集=3" in caplog.text
    assert "分页停滞" not in caplog.text


def test_long_description_is_truncated_and_entry_kept(monkeypatch, caplog):
    """单条 `description` 超长 → 截断到上限长度，条目本身保留。"""
    monkeypatch.setattr(upstream, "MAX_MODEL_DESCRIPTION_CHARS", 5)
    payload = {"data": [{"id": "a/one", "description": "abcdefghij"}]}

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = parse_upstream_models(payload, "x", source="provider_id=p1")

    assert len(entries) == 1
    assert entries[0].description == "abcde"
    assert "截断超长模型描述" in caplog.text
    assert "a/one" in caplog.text


def test_raw_over_limit_skips_the_whole_entry(monkeypatch, caplog):
    """`raw` 序列化超限 → 整条跳过（与超长 `model_id` 的先例一致），其余条目照常。"""
    monkeypatch.setattr(upstream, "MAX_MODEL_RAW_BYTES", 20)
    payload = {"data": [{"id": "a/one", "blob": "x" * 100}, {"id": "b/two"}]}

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        entries = parse_upstream_models(payload, "x", source="provider_id=p1")

    assert [entry.model_id for entry in entries] == ["b/two"]
    assert "raw 超过字节上限" in caplog.text
    assert "a/one" in caplog.text


def test_sync_merge_truncates_long_description_bypassing_the_parser(monkeypatch, caplog):
    """合并写库路径过同一道描述上限：绕过解析层构造的条目也不能把超长描述灌进已有行。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    monkeypatch.setattr(upstream, "MAX_MODEL_DESCRIPTION_CHARS", 5)
    row = _manual_row()
    entry = _bare_entry(
        "vendor/model",
        description="abcdefghij",
        raw={"id": "vendor/model", "description": "abcdefghij"},
    )

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        _merge_upstream_entry(row, entry, description_field="description")

    assert row.description == "abcde"
    assert "截断超长模型描述" in caplog.text


def test_sync_merge_skips_whole_entry_when_raw_over_limit(monkeypatch, caplog):
    """合并路径的 `raw` 防线：超限条目整条不合并，手填的展示名/描述/思考能力全部保留。"""
    from app.services.model_service.provider_sync import _merge_upstream_entry

    monkeypatch.setattr(upstream, "MAX_MODEL_RAW_BYTES", 20)
    row = _manual_row()
    entry = _bare_entry(
        "vendor/model",
        display_name="上游新名字",
        description="上游新描述",
        reasoning=False,
        raw={"id": "vendor/model", "display_name": "上游新名字", "description": "上游新描述", "blob": "x" * 100},
    )

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        _merge_upstream_entry(row, entry, description_field="description")

    assert row.display_name == "手填的名字"
    assert row.description == "手填的描述"
    assert row.reasoning is True
    assert row.raw is None
    assert "raw 超过字节上限" in caplog.text


async def test_sync_insert_skips_raw_over_limit_and_truncates_description(monkeypatch):
    """同步插入路径同一道防线：`raw` 超限的条目不新增（不计数），超长描述截断后落库。"""
    monkeypatch.setattr(upstream, "MAX_MODEL_RAW_BYTES", 20)
    monkeypatch.setattr(upstream, "MAX_MODEL_DESCRIPTION_CHARS", 5)
    provider = _provider_stub()
    entries = [
        _bare_entry("bad/one", description="x", raw={"id": "bad/one", "blob": "x" * 100}),
        _bare_entry("good/two", description="abcdefghij"),
    ]
    inserted: list[dict] = []
    session = _FakeSessionCtx()

    async def fake_insert(_session, **kwargs):  # noqa: ANN001, ANN202
        inserted.append(kwargs)

    async def fake_list(_session, _provider_id):  # noqa: ANN001, ANN202
        return []

    async def fake_get_provider(_provider_id):  # noqa: ANN001, ANN202
        return provider

    async def fake_fetch_remote(_provider):  # noqa: ANN001, ANN202
        return entries

    monkeypatch.setattr(provider_sync, "get_provider", fake_get_provider)
    monkeypatch.setattr(provider_sync, "_fetch_remote_models", fake_fetch_remote)
    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: session)
    monkeypatch.setattr(provider_sync.provider_repo, "list_provider_models", fake_list)
    monkeypatch.setattr(provider_sync.provider_repo, "insert_model", fake_insert)
    monkeypatch.setattr(provider_sync, "_log_provider_write", _noop_async)

    total, created, updated = await provider_sync.sync_provider_models(provider.id)

    assert (total, created, updated) == (2, 1, 0)
    assert [row["model_id"] for row in inserted] == ["good/two"]
    assert inserted[0]["description"] == "abcde"
    assert session.commits == 1


async def test_gateway_response_over_byte_limit_falls_back(monkeypatch, caplog):
    """网关兜底路径同款无界读取已封：响应过大 → 中途中止并回落兜底模型，而不是整包读入。"""
    monkeypatch.setattr(upstream, "MAX_UPSTREAM_RESPONSE_BYTES", 16)
    monkeypatch.setattr(settings, "litellm_api_base", "https://upstream.example/v1")
    response = _FakeStreamResponse([b"x" * 10, b"y" * 10, b"z" * 10])
    client = _FakeStreamingClient([response])
    monkeypatch.setattr(gateway_module, "get_http_client", lambda: client)

    with caplog.at_level(logging.WARNING, logger="app.services.model_service"):
        result, is_fallback = await gateway_module._fetch_from_gateway("a/one")  # noqa: SLF001

    assert is_fallback is True
    assert [model.id for model in result.models] == ["a/one"]
    assert result.models[0].reasoning is False  # 兜底不伪造思考能力，与既有契约一致
    assert response.consumed == 2
    assert "响应过大" in caplog.text
    assert "upstream.example" in caplog.text


async def test_gateway_small_streamed_response_parses_normally(monkeypatch):
    """网关正常小响应经流式限长读取后语义不变：模型、默认标记与原来一致。"""
    monkeypatch.setattr(settings, "litellm_api_base", "https://upstream.example/v1")
    client = _FakeStreamingClient([_stream_payload_response({"data": [{"id": "a/one"}]})])
    monkeypatch.setattr(gateway_module, "get_http_client", lambda: client)

    result, is_fallback = await gateway_module._fetch_from_gateway("a/one")  # noqa: SLF001

    assert is_fallback is False
    assert [model.id for model in result.models] == ["a/one"]
    assert result.default_model == "a/one"
    assert result.models[0].is_default is True


# ---------------------------------------------------------------------
# 全局默认模型：并发切换必须串行化
# ---------------------------------------------------------------------


class _DefaultSwitchSession(_FakeSessionCtx):
    """默认模型写路径替身：记录 execute，`bind` 用来声明数据库方言。"""

    def __init__(self, *, dialect: str = "postgresql") -> None:
        super().__init__()
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
        self.executed: list = []
        self.added: list = []
        self.model: object | None = None
        self.is_default_at_execute: list[bool | None] = []

    async def execute(self, statement):  # noqa: ANN001, ANN202
        self.executed.append(statement)
        self.is_default_at_execute.append(getattr(self.model, "is_default", None))
        return None

    def add(self, row) -> None:  # noqa: ANN001
        self.added.append(row)

    async def get(self, *_args):  # noqa: ANN002, ANN202
        return self.model


async def test_clear_default_model_takes_postgres_advisory_lock_before_clearing():
    """Postgres 上要先取事务级锁再清默认：否则两个并发请求都清 0 行再各自设默认，会留下两条默认。"""
    session = _DefaultSwitchSession()

    await provider_repo.clear_default_model(session)

    assert len(session.executed) == 2
    lock_sql = str(session.executed[0])
    assert "pg_advisory_xact_lock" in lock_sql
    assert "hashtext('provider_model:default')" in lock_sql
    clear_sql = str(session.executed[1])
    assert "UPDATE provider_model" in clear_sql
    assert session.executed[1].compile().params["is_default"] is False


async def test_clear_default_model_skips_advisory_lock_off_postgres():
    """SQLite 没有 advisory lock：只发清默认的 UPDATE，单测/本地 sqlite 不被不存在的函数打断。"""
    session = _DefaultSwitchSession(dialect="sqlite")

    await provider_repo.clear_default_model(session)

    assert len(session.executed) == 1
    assert "pg_advisory_xact_lock" not in str(session.executed[0])
    assert session.executed[0].compile().params["is_default"] is False


async def test_update_model_default_switch_takes_lock_before_clear_and_set(monkeypatch):
    """设默认的写路径必须在清旧默认、置 `is_default=True` 之前先拿到锁（锁覆盖整段切换）。"""
    model = SimpleNamespace(
        id=uuid.uuid4(),
        model_id="vendor/model",
        display_name="模型",
        description=None,
        reasoning=None,
        supported_reasoning_levels=[],
        context_window=None,
        max_output_tokens=None,
        enabled=True,
        is_default=False,
        min_role="user",
        supports_vision=None,
    )
    session = _DefaultSwitchSession()
    session.model = model
    monkeypatch.setattr(provider_sync, "async_session_maker", lambda: session)
    monkeypatch.setattr(provider_sync, "_log_provider_write", _noop_async)

    result = await provider_sync.update_provider_model(model.id, is_default=True)

    assert result is model
    assert len(session.executed) == 2
    assert "pg_advisory_xact_lock" in str(session.executed[0])
    assert session.is_default_at_execute == [False, False], "取锁与清旧默认必须发生在设默认之前"
    assert model.is_default is True
    assert session.commits == 1
