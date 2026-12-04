"""模型目录的开放策略：同步只「抄目录」，不「对全体用户开放」。

要钉住的一条规则是**新模型默认不启用**。反例很具体：管理员给 OpenRouter 加个提供商、点一次
同步，几百个模型（含按 token 计价的高价项）立刻对每个登录用户可用，烧的是服务端 key。
「开放整个目录」必须是一次独立决定，所以这里有两条显式路径——同步时带 `enable_new=true`，
或在模型列表里批量启用（`PATCH /providers/{id}/models`）。

这些用例只测契约（端点把参数怎么传下去、返回什么），需要数据库的部分见
`tests/test_sync_integration.py` 的同类断言。
"""

from __future__ import annotations

import uuid

import pytest

from app.api import admin as admin_api
from app.schemas.admin import ModelBulkUpdate
from app.services import model_service
from tests.test_admin_users import make_user


@pytest.fixture
def provider_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def forced_provider(monkeypatch, provider_id):
    """`_require_provider` 换成桩：这些用例关心的是参数透传，不是行是否存在。"""

    async def fake_require(_provider_id: uuid.UUID) -> object:
        return object()

    monkeypatch.setattr(admin_api, "_require_provider", fake_require)
    return provider_id


def _spy_sync(monkeypatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    async def fake_sync(provider_id: uuid.UUID, *, enable_new: bool = False, actor=None):  # noqa: ANN001
        calls.append({"provider_id": provider_id, "enable_new": enable_new, "actor": actor})
        return (5, 3, 2)

    monkeypatch.setattr(model_service, "sync_provider_models", fake_sync)
    return calls


async def test_sync_does_not_enable_new_models_by_default(monkeypatch, provider_id):
    """默认值就是这道闸：漏传 `enable_new` 时必须是「不启用」，而不是靠自己记得传 false。"""
    calls = _spy_sync(monkeypatch)

    result = await admin_api.sync_provider(provider_id, admin=make_user("admin"))

    assert calls[0]["enable_new"] is False
    assert (result.fetched, result.created, result.updated) == (5, 3, 2)
    assert result.created_enabled == 0, "新模型默认不启用，回报的启用数必须是 0"


async def test_sync_can_open_the_catalog_explicitly(monkeypatch, provider_id):
    """要一次开放就直说——这仍然是一次显式调用，而不是同步的副作用。"""
    calls = _spy_sync(monkeypatch)

    result = await admin_api.sync_provider(provider_id, enable_new=True, admin=make_user("admin"))

    assert calls[0]["enable_new"] is True
    assert result.created_enabled == 3


async def test_bulk_update_passes_the_decision_through(monkeypatch, forced_provider):
    """批量启用/停用是「开放整个目录」的另一条显式路径。"""
    calls: list[dict[str, object]] = []

    async def fake_set(provider_id: uuid.UUID, *, enabled: bool, actor=None):  # noqa: ANN001
        calls.append({"provider_id": provider_id, "enabled": enabled, "actor": actor})
        return 7

    monkeypatch.setattr(model_service, "set_provider_models_enabled", fake_set)
    admin = make_user("admin")

    enabled = await admin_api.bulk_update_provider_models(
        forced_provider,
        ModelBulkUpdate(enabled=True),
        admin=admin,
    )
    disabled = await admin_api.bulk_update_provider_models(
        forced_provider,
        ModelBulkUpdate(enabled=False),
        admin=admin,
    )

    assert [call["enabled"] for call in calls] == [True, False]
    assert calls[0]["actor"] == admin.id, "批量改整个目录必须留痕到操作人"
    assert (enabled.updated, disabled.updated) == (7, 7)


async def test_bulk_update_rejects_unknown_provider(monkeypatch):
    """不存在的提供商按 404 处理，而不是「更新了 0 行」——后者看起来像成功。"""
    from fastapi import HTTPException

    async def fake_require(_provider_id: uuid.UUID) -> None:
        raise HTTPException(status_code=404, detail="提供商不存在")

    monkeypatch.setattr(admin_api, "_require_provider", fake_require)

    with pytest.raises(HTTPException) as excinfo:
        await admin_api.bulk_update_provider_models(
            uuid.uuid4(),
            ModelBulkUpdate(enabled=True),
            admin=make_user("admin"),
        )

    assert excinfo.value.status_code == 404
