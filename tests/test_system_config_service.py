"""系统配置落库路径的行为锁：快照基线、upsert、密钥不驻留明文。

`set_value` / `snapshot` 会改模块级缓存与 `settings` 单例，这里用 monkeypatch 换掉整个
字典对象，避免测试之间互相污染。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.config import settings
from app.config.system_config import SPEC_BY_KEY
from app.services import system_config_service as service


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakeSession:
    def __init__(self) -> None:
        self.statements = []
        self.committed = False

    async def execute(self, statement):
        self.statements.append(statement)
        return _Result(datetime.now(timezone.utc))

    async def commit(self) -> None:
        self.committed = True

    async def get(self, _model, _key):  # noqa: ANN001, ANN202
        return None


@pytest.fixture(autouse=True)
def _reset_service_state(monkeypatch):
    for name in ("_OVERRIDES", "_VALUES", "_SECRET_HINTS", "_UPDATED_AT", "_UPDATED_BY"):
        monkeypatch.setattr(service, name, {})
    monkeypatch.setattr(service, "_BASELINE", {})
    monkeypatch.setattr(service, "_LOADED_AT", 0.0)


def test_snapshot_uses_the_startup_baseline_not_the_factory_default(monkeypatch):
    """`.env` 配了值但库里没有覆盖时，后台必须显示生效值，而不是代码默认。"""
    spec = SPEC_BY_KEY["MODEL_UPSTREAM_TIMEOUT"]
    monkeypatch.setattr(settings, spec.field, 300.0)
    monkeypatch.setattr(service, "_BASELINE", {spec.field: 300.0})

    record = service.snapshot(spec)

    assert record["value"] == 300.0
    assert record["is_overridden"] is False


async def test_set_value_uses_upsert_and_keeps_secret_out_of_plaintext_cache(monkeypatch):
    spec = SPEC_BY_KEY["TAVILY_API_KEY"]
    monkeypatch.setattr(settings, spec.field, settings.tavily_api_key)
    session = _FakeSession()

    record = await service.set_value(session, spec.key, "tvly-test-secret", "admin@example.com")

    sql = str(session.statements[0])
    assert "ON CONFLICT" in sql
    assert session.committed is True
    # 密钥明文不留在进程级缓存里；响应只给掩码。
    assert spec.key not in service._VALUES
    assert service._SECRET_HINTS[spec.key]
    assert "tvly-test-secret" not in service._SECRET_HINTS[spec.key]
    assert record["value"] is None


async def test_set_value_applies_a_non_secret_value_immediately(monkeypatch):
    spec = SPEC_BY_KEY["CHAT_RATE_LIMIT_PER_MINUTE"]
    monkeypatch.setattr(settings, spec.field, settings.chat_rate_limit_per_minute)
    session = _FakeSession()

    record = await service.set_value(session, spec.key, "12", "admin@example.com")

    assert settings.chat_rate_limit_per_minute == 12
    assert service._VALUES[spec.key] == 12
    assert record["value"] == 12


async def test_model_description_field_change_and_clear_reset_gateway_models_cache(monkeypatch):
    """改/清 `MODEL_DESCRIPTION_FIELD` 后，网关 300 秒的模型列表缓存不能还留着按旧字段解析的结果。"""
    import time

    from app.services.model_service import gateway

    spec = SPEC_BY_KEY["MODEL_DESCRIPTION_FIELD"]
    monkeypatch.setattr(settings, spec.field, "magpie_label")
    monkeypatch.setattr(service, "_BASELINE", {spec.field: "magpie_label"})
    session = _FakeSession()

    monkeypatch.setattr(gateway, "_success_cache", (time.monotonic(), object()))
    monkeypatch.setattr(gateway, "_fallback_cache", (time.monotonic(), object()))
    await service.set_value(session, spec.key, "label", "admin@example.com")

    assert settings.model_description_field == "label"
    assert gateway._success_cache is None
    assert gateway._fallback_cache is None

    monkeypatch.setattr(gateway, "_success_cache", (time.monotonic(), object()))
    monkeypatch.setattr(gateway, "_fallback_cache", (time.monotonic(), object()))
    await service.clear_value(session, spec.key)

    assert settings.model_description_field == "magpie_label"
    assert gateway._success_cache is None
    assert gateway._fallback_cache is None


async def test_unrelated_setting_does_not_reset_gateway_models_cache(monkeypatch):
    import time

    from app.services.model_service import gateway

    spec = SPEC_BY_KEY["CHAT_RATE_LIMIT_PER_MINUTE"]
    monkeypatch.setattr(settings, spec.field, settings.chat_rate_limit_per_minute)
    sentinel = (time.monotonic(), object())
    monkeypatch.setattr(gateway, "_success_cache", sentinel)

    await service.set_value(_FakeSession(), spec.key, "12", "admin@example.com")

    assert gateway._success_cache is sentinel


async def test_load_and_apply_resets_gateway_cache_when_description_field_changes(monkeypatch):
    """别的实例改了配置（本进程经刷新读到）同样要丢掉按旧描述字段解析的网关缓存。"""
    import time
    from types import SimpleNamespace

    from app.services.model_service import gateway

    spec = SPEC_BY_KEY["MODEL_DESCRIPTION_FIELD"]
    monkeypatch.setattr(settings, spec.field, "magpie_label")
    monkeypatch.setattr(service, "_BASELINE", {spec.field: "magpie_label"})
    monkeypatch.setattr(gateway, "_success_cache", (time.monotonic(), object()))

    class _ScalarsResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _LoadSession:
        async def scalars(self, _statement):  # noqa: ANN001, ANN202
            return _ScalarsResult(
                [SimpleNamespace(key=spec.db_key, value="label", updated_at=datetime.now(timezone.utc))]
            )

    await service.load_and_apply(_LoadSession())

    assert settings.model_description_field == "label"
    assert gateway._success_cache is None
