"""per-model 角色 ACL（`min_role`）与视觉能力（`supports_vision`）的零基础设施用例。

覆盖四件事，每件都落在最贴近现有替身模式的那一层测试，不连真库：
- 清单/解析按角色等级过滤（纯函数 `_visible_model_rows` + 用替身行驱动 `_public_models`/`resolve_chat_model`）；
- 显式请求无权模型走 `forbidden` 快照并在对话流里给明确文案，未知模型仍走原来的「已停用或不存在」；
- 带图片 + `supports_vision=False` 在调上游（`build_agent`）前被拒；`None`（未知）与无图不拦截；
- 管理端 schema 拒绝三档之外的 `min_role`。

`resolve_chat_model` 的行来源靠替换 `registry.enabled_model_rows`/`async_session_maker` 替身，
`stream_chat_events` 靠替换附件解析与 `build_agent` 替身——与 `test_chat_service.py` 同一套路。
"""

import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.roles import Role
from app.schemas.admin import ModelCreate, ModelRead, ModelUpdate
from app.schemas.chat import AttachmentRef, ChatMessage
from app.services import chat_service
from app.services.attachments import ResolvedAttachment
from app.services.model_service import ChatModelSnapshot, registry
from app.services.model_service.errors import InvalidModelStateError
from app.services.model_service.provider_sync import _validate_min_role
from app.services.model_target import ModelTarget


def _row(model_id, *, min_role="user", supports_vision=None, is_default=False):
    """一行 `(ProviderModel 替身, ModelProvider 替身)`：只填被读路径真正访问的字段。"""
    provider = SimpleNamespace(id=uuid.uuid4(), slug="prov", name="Prov")
    model = SimpleNamespace(
        model_id=model_id,
        display_name=model_id,
        description=None,
        reasoning=None,
        supported_reasoning_levels=[],
        context_window=128_000,
        max_output_tokens=4_096,
        enabled=True,
        is_default=is_default,
        min_role=min_role,
        supports_vision=supports_vision,
    )
    return (model, provider)


def _three_tier_rows():
    return [
        _row("open-model", min_role="user"),
        _row("team-model", min_role="admin"),
        _row("root-model", min_role="superadmin"),
    ]


def _ids(rows):
    return [model.model_id for model, _provider in rows]


# ---------------------------------------------------------------------
# 清单过滤：三档门槛
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("user", ["open-model"]),
        ("admin", ["open-model", "team-model"]),
        ("superadmin", ["open-model", "team-model", "root-model"]),
        (Role.ADMIN, ["open-model", "team-model"]),
        # 无法识别的角色按 Role.parse 的口径降级为最低档，而不是报错或放行全部
        ("bogus", ["open-model"]),
        (None, ["open-model"]),
    ],
)
def test_visible_rows_filter_by_role_level(role, expected):
    assert _ids(registry._visible_model_rows(_three_tier_rows(), role)) == expected


def test_visible_rows_treat_missing_min_role_as_user():
    """旧行/替身没有 `min_role` 属性时按存量语义（全员可用）处理，不因缺列就消失。"""
    model, provider = _row("legacy-model")
    delattr(model, "min_role")
    assert _ids(registry._visible_model_rows([(model, provider)], "user")) == ["legacy-model"]


async def test_public_models_only_lists_visible_and_picks_visible_default(monkeypatch):
    """对外清单不露受限模型；全局默认若是受限模型，普通用户看到的默认是可见行里的第一个。"""
    rows = [
        _row("team-model", min_role="admin", is_default=True),
        _row("open-model", min_role="user"),
    ]

    async def fake_enabled_rows(_session):
        return rows

    monkeypatch.setattr(registry, "enabled_model_rows", fake_enabled_rows)

    user_list = await registry._public_models(object(), role="user")
    assert [item.id for item in user_list.models] == ["prov/open-model"]
    assert user_list.default_model == "prov/open-model"
    assert user_list.models[0].is_default is True

    admin_list = await registry._public_models(object(), role="superadmin")
    assert [item.id for item in admin_list.models] == ["prov/team-model", "prov/open-model"]
    assert admin_list.default_model == "prov/team-model"


# ---------------------------------------------------------------------
# 对话解析：无权拒绝与未知模型分流
# ---------------------------------------------------------------------
class _SessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


def _patch_registry_rows(monkeypatch, rows):
    async def fake_enabled_rows(_session):
        return rows

    async def fake_configured(_session):
        return True

    async def fake_build_target(model, provider):
        return ModelTarget(
            key=registry.make_model_key(provider.slug, model.model_id),
            upstream_model=model.model_id,
            provider_name=provider.name,
            base_url="https://api.example.com/v1",
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
        )

    monkeypatch.setattr(registry, "async_session_maker", lambda: _SessionCtx())
    monkeypatch.setattr(registry, "enabled_model_rows", fake_enabled_rows)
    monkeypatch.setattr(registry, "registry_configured", fake_configured)
    monkeypatch.setattr(registry, "_build_target", fake_build_target)
    monkeypatch.setattr(registry, "_configured_fallback_name", lambda _name: None)


async def test_resolve_chat_model_marks_forbidden_model(monkeypatch):
    """已启用但角色不够：forbidden=True 且无目标；够等级时正常解析并带回 supports_vision。"""
    rows = [
        _row("open-model"),
        _row("team-model", min_role="admin", supports_vision=False),
    ]
    _patch_registry_rows(monkeypatch, rows)

    # 不传 role 即默认最小权限 user（无用户上下文内部调用的口径）
    denied = await registry.resolve_chat_model("prov/team-model")
    assert denied.forbidden is True
    assert denied.target is None
    assert denied.known_ids == frozenset({"prov/open-model"})

    allowed = await registry.resolve_chat_model("prov/team-model", role="admin")
    assert allowed.forbidden is False
    assert allowed.target is not None
    assert allowed.supports_vision is False

    aliased = await registry.resolve_chat_model("prov/team-model", user_role="superadmin")
    assert aliased.forbidden is False
    assert aliased.target is not None


async def test_resolve_chat_model_unknown_model_keeps_original_path(monkeypatch):
    """未知模型不是「无权」：forbidden=False，仍是 target=None 的原拒绝形状。"""
    _patch_registry_rows(monkeypatch, _three_tier_rows())

    snapshot = await registry.resolve_chat_model("prov/nope", role="superadmin")
    assert snapshot.forbidden is False
    assert snapshot.target is None


async def test_resolve_chat_model_default_skips_invisible_default(monkeypatch):
    """不指定模型时默认只在可见行里选：全局默认是受限模型时普通用户落到可见模型而不是无权快照。"""
    rows = [
        _row("team-model", min_role="admin", is_default=True),
        _row("open-model"),
    ]
    _patch_registry_rows(monkeypatch, rows)

    snapshot = await registry.resolve_chat_model(None, role="user")
    assert snapshot.key == "prov/open-model"
    assert snapshot.forbidden is False
    assert snapshot.target is not None


def _patch_registry_rows_with_shared_provider(monkeypatch, rows):
    """与 `_patch_registry_rows` 同套路，但不屏蔽 `FALLBACK_MODEL_NAME` 解析。"""
    from app.config import settings as app_settings

    async def fake_enabled_rows(_session):
        return rows

    async def fake_configured(_session):
        return True

    async def fake_build_target(model, provider):
        return ModelTarget(
            key=registry.make_model_key(provider.slug, model.model_id),
            upstream_model=model.model_id,
            provider_name=provider.name,
            base_url="https://api.example.com/v1",
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
        )

    monkeypatch.setattr(registry, "async_session_maker", lambda: _SessionCtx())
    monkeypatch.setattr(registry, "enabled_model_rows", fake_enabled_rows)
    monkeypatch.setattr(registry, "registry_configured", fake_configured)
    monkeypatch.setattr(registry, "_build_target", fake_build_target)
    monkeypatch.setattr(app_settings, "fallback_model_name", None)


async def test_db_mode_fallback_resolves_by_route_key_and_bare_model_id(monkeypatch):
    """数据库模式下的 `FALLBACK_MODEL_NAME` 要按路由键（`slug/model_id`）匹配。

    文档与后台说明都把备用模型写成 LiteLLM 路由格式，模型列表展示的也是路由键；
    旧实现拿裸 `model_id` 比较，`openai/gpt-4o-mini` 这种配置永远匹配不到却只打一条告警，
    主模型失败时直接硬失败。裸 `model_id` 的旧写法仍兼容；配成主模型自己的路由键视为不启用。
    """
    from app.config import settings as app_settings

    provider = SimpleNamespace(id=uuid.uuid4(), slug="prov", name="Prov")
    primary_model, fallback_model = _row("gpt-4o", is_default=True)[0], _row("gpt-4o-mini")[0]
    rows = [(primary_model, provider), (fallback_model, provider)]
    _patch_registry_rows_with_shared_provider(monkeypatch, rows)

    monkeypatch.setattr(app_settings, "fallback_model_name", "prov/gpt-4o-mini")
    snapshot = await registry.resolve_chat_model("prov/gpt-4o")
    assert snapshot.target is not None
    assert snapshot.fallback_key == "prov/gpt-4o-mini"
    assert snapshot.target.fallback is not None
    assert snapshot.target.fallback.key == "prov/gpt-4o-mini"
    assert snapshot.fallback_context_window == fallback_model.context_window

    target = await registry.resolve_model_target("prov/gpt-4o")
    assert target is not None and target.fallback is not None
    assert target.fallback.key == "prov/gpt-4o-mini"

    monkeypatch.setattr(app_settings, "fallback_model_name", "gpt-4o-mini")
    bare_snapshot = await registry.resolve_chat_model("prov/gpt-4o")
    assert bare_snapshot.fallback_key == "prov/gpt-4o-mini"

    # 配成主模型自己的路由键：不能把主模型自己包进 FallbackModel（会重复计费且无兜底意义）。
    monkeypatch.setattr(app_settings, "fallback_model_name", "prov/gpt-4o")
    same_snapshot = await registry.resolve_chat_model("prov/gpt-4o")
    assert same_snapshot.fallback_key is None
    assert same_snapshot.target is not None and same_snapshot.target.fallback is None


async def test_resolve_request_model_passes_forbidden_through(monkeypatch):
    """chat 路由层对 forbidden 快照不抛「不在可用列表」的 400，放行给对话流写明确文案。"""
    from fastapi import HTTPException

    import app.api.chat as chat_api

    forbidden_snapshot = ChatModelSnapshot(
        key="prov/team-model",
        target=None,
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=frozenset({"prov/open-model"}),
        registry_managed=True,
        forbidden=True,
    )

    async def fake_resolve(_model, *, role="user"):
        return forbidden_snapshot

    monkeypatch.setattr(chat_api, "resolve_chat_model", fake_resolve)
    snapshot = await chat_api.resolve_request_model("prov/team-model", role="user")
    assert snapshot.forbidden is True

    unknown_snapshot = ChatModelSnapshot(
        key="prov/nope",
        target=None,
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=frozenset({"prov/open-model"}),
        registry_managed=True,
    )

    async def fake_resolve_unknown(_model, *, role="user"):
        return unknown_snapshot

    monkeypatch.setattr(chat_api, "resolve_chat_model", fake_resolve_unknown)
    with pytest.raises(HTTPException) as excinfo:
        await chat_api.resolve_request_model("prov/nope", role="user")
    assert excinfo.value.status_code == 400


# ---------------------------------------------------------------------
# 对话流：forbidden 文案与视觉预检
# ---------------------------------------------------------------------
def _stream_snapshot(*, supports_vision=None, forbidden=False, with_target=True, registry_managed=False):
    return ChatModelSnapshot(
        key="prov/team-model" if forbidden else "prov/open-model",
        target=(
            ModelTarget(
                key="prov/open-model",
                upstream_model="open-model",
                provider_name="Prov",
                base_url="https://api.example.com/v1",
            )
            if with_target
            else None
        ),
        context_window=None,
        max_output_tokens=None,
        fallback_key=None,
        fallback_context_window=None,
        known_ids=None,
        registry_managed=registry_managed,
        supports_vision=supports_vision,
        forbidden=forbidden,
    )


async def _collect_events(snapshot, messages, *, user_id=None):
    return [event async for event in chat_service.stream_chat_events(snapshot, messages, user_id=user_id)]


async def test_forbidden_stream_rejects_with_role_message(monkeypatch):
    """无权模型在对话流里被明确拒绝（不是「已停用或不存在」），且不装配 agent 调上游。"""
    calls: list[object] = []

    def fake_build_agent(*_args, **_kwargs):
        calls.append(object())
        raise AssertionError("无权模型不应走到 build_agent")

    monkeypatch.setattr(chat_service, "build_agent", fake_build_agent)

    snapshot = _stream_snapshot(forbidden=True, with_target=False, registry_managed=True)
    events = await _collect_events(snapshot, [ChatMessage(role="user", content="你好")])

    assert calls == []
    assert len(events) == 1
    assert events[0].type == "error"
    assert events[0].message == "当前角色无权使用该模型，请换用可用模型"
    assert events[0].retryable is False
    assert events[0].code == "model_unavailable"


async def test_unknown_model_stream_keeps_unavailable_message(monkeypatch):
    """未知/已停用模型保持原行为：原 message、原 code，与 forbidden 路径可区分。"""
    monkeypatch.setattr(
        chat_service,
        "build_agent",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应装配 agent")),
    )

    snapshot = _stream_snapshot(with_target=False, registry_managed=True)
    events = await _collect_events(snapshot, [ChatMessage(role="user", content="你好")])

    assert len(events) == 1
    assert events[0].message == "模型已停用或不存在，请刷新模型列表后重试"
    assert events[0].code == "model_unavailable"


def _image_message():
    attachment_id = uuid.uuid4()
    row = SimpleNamespace(
        id=attachment_id,
        kind="image",
        filename="shot.png",
        token_estimate=1600,
        size_bytes=1024,
    )
    message = ChatMessage(
        role="user",
        content="看这张图",
        attachments=[AttachmentRef(id=attachment_id)],
    )
    return attachment_id, row, message


def _patch_attachment_rows(monkeypatch, attachment_id, row):
    async def fake_resolve(_session, _user_id, _ids):
        return {attachment_id: row}

    monkeypatch.setattr(chat_service, "resolve_attachment_rows", fake_resolve)


async def test_vision_precheck_rejects_image_on_non_vision_model(monkeypatch):
    """含图 + supports_vision=False：上游不被调用，收到说清换模型/去图的文案（无误导性 code）。"""
    attachment_id, row, message = _image_message()
    _patch_attachment_rows(monkeypatch, attachment_id, row)

    calls: list[object] = []

    def fake_build_agent(*_args, **_kwargs):
        calls.append(object())
        raise AssertionError("视觉预检拒绝后不应装配 agent")

    monkeypatch.setattr(chat_service, "build_agent", fake_build_agent)

    snapshot = _stream_snapshot(supports_vision=False)
    events = await _collect_events(snapshot, [message], user_id=uuid.uuid4())

    assert calls == []
    assert len(events) == 1
    assert events[0].type == "error"
    assert events[0].message == "当前模型不支持图片，请换支持视觉的模型或去掉图片"
    assert events[0].retryable is False
    assert events[0].code is None


async def test_vision_precheck_allows_unknown_capability(monkeypatch):
    """supports_vision=None（未知）不拦截：图片照常走到装配 agent（用哨兵证明已越过预检）。"""
    attachment_id, row, message = _image_message()
    _patch_attachment_rows(monkeypatch, attachment_id, row)

    async def fake_load(_rows):
        return {
            attachment_id: ResolvedAttachment(
                id=attachment_id,
                filename="shot.png",
                content_type="image/png",
                kind="image",
                size_bytes=1024,
                data=b"png-bytes",
            )
        }

    monkeypatch.setattr(chat_service, "load_attachment_contents", fake_load)

    calls: list[object] = []

    def fake_build_agent(*_args, **_kwargs):
        calls.append(object())
        raise RuntimeError("sentinel: 已越过视觉预检")

    monkeypatch.setattr(chat_service, "build_agent", fake_build_agent)

    snapshot = _stream_snapshot(supports_vision=None)
    events = await _collect_events(snapshot, [message], user_id=uuid.uuid4())

    assert calls, "未知视觉能力应放行到 build_agent，而不是在预检被拒"
    assert all("不支持图片" not in event.message for event in events if event.type == "error")


async def test_vision_precheck_skips_when_no_image(monkeypatch):
    """supports_vision=False 但本轮没有图片附件时不拦截。"""
    calls: list[object] = []

    def fake_build_agent(*_args, **_kwargs):
        calls.append(object())
        raise RuntimeError("sentinel: 已越过视觉预检")

    monkeypatch.setattr(chat_service, "build_agent", fake_build_agent)

    snapshot = _stream_snapshot(supports_vision=False)
    events = await _collect_events(snapshot, [ChatMessage(role="user", content="你好")])

    assert calls, "没有图片时不应被视觉预检拒绝"
    assert all("不支持图片" not in event.message for event in events if event.type == "error")


# ---------------------------------------------------------------------
# 管理端 schema / 服务层校验
# ---------------------------------------------------------------------
@pytest.mark.parametrize("bad_role", ["root", "guest", "admni", ""])
def test_model_create_rejects_unknown_min_role(bad_role):
    with pytest.raises(ValidationError):
        ModelCreate(model_id="x", min_role=bad_role)


@pytest.mark.parametrize("bad_role", ["root", "guest", "admni"])
def test_model_update_rejects_unknown_min_role(bad_role):
    with pytest.raises(ValidationError):
        ModelUpdate(min_role=bad_role)


def test_model_create_defaults_keep_existing_behavior():
    """不传新字段时：min_role=user（全员可用）、supports_vision=None（未知不拦截），与存量语义一致。"""
    created = ModelCreate(model_id="x")
    assert created.min_role == "user"
    assert created.supports_vision is None

    updated = ModelUpdate()
    assert updated.min_role is None  # 不修改
    assert updated.supports_vision is None

    explicit = ModelCreate(model_id="x", min_role="admin", supports_vision=False)
    assert explicit.min_role == "admin"
    assert explicit.supports_vision is False


def test_model_read_defaults_for_legacy_rows():
    """老响应形状的构造不带新字段时读出默认门槛，不因加列而炸。"""
    read = ModelRead(
        id=uuid.uuid4(),
        provider_id=uuid.uuid4(),
        key="prov/x",
        model_id="x",
        display_name="X",
        description=None,
        reasoning=None,
        supported_reasoning_levels=[],
        context_window=None,
        max_output_tokens=None,
        enabled=True,
        is_default=False,
    )
    assert read.min_role == "user"
    assert read.supports_vision is None


def test_service_min_role_validation_rejects_typos():
    """服务层兜底：拼错的门槛抛可映射 400 的错误，而不是被 Role.parse 静默降级成全员可用。"""
    assert _validate_min_role("admin") == "admin"
    with pytest.raises(InvalidModelStateError):
        _validate_min_role("admni")
    with pytest.raises(InvalidModelStateError):
        _validate_min_role(None)
