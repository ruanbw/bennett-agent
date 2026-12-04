"""就绪探针（`/health/ready`）的契约：并发、有预算、`disabled` 不算失败。

这一层被 `docker-compose` 与编排器当作「要不要给这台实例发流量」的唯一判据，所以三件事
都必须用用例锁住，而不是靠读代码：

1. **四项并发**。串行时最坏耗时是四项相加，而对象存储的读超时是 60s×3 次重试——探针自己
   的 `timeoutSeconds` 会先到，运维看到的是「探针超时」，不是「存储慢」。
2. **每项有预算**。一项挂住不能把整个探针拖死，超时记 `unavailable` 而不是「健康」。
3. **`disabled` 算通过**。没启用的依赖（例如没开沙箱时的对象存储）若在 `required` 里被判失败，
   整站会永久 503，而响应体里写着 `disabled`——看起来像「没启用」，不像故障。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import ops
from app.config import settings


@pytest.fixture
def ready_client():
    app = FastAPI()
    app.include_router(ops.router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _stub_dependencies(monkeypatch):
    """默认四项都健康；各用例按需覆盖其中一项，避免测试依赖真实 DB/Redis/S3。"""

    async def _ok() -> dict[str, object]:
        return {"status": "ok"}

    async def _redis(timeout: float = 2.0) -> dict[str, object]:  # noqa: ARG001
        return {"status": "ok"}

    monkeypatch.setattr(ops, "_database_health", _ok)
    monkeypatch.setattr(ops, "redis_health_detail", _redis)
    monkeypatch.setattr(ops, "_storage_health", _ok)
    monkeypatch.setattr(ops, "_provider_keys_health", _ok)
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database")


def test_checks_run_concurrently(ready_client, monkeypatch):
    """并发不是「差不多就行」：串行会让最坏耗时变成四倍，而预算只按一项给。"""
    in_flight = 0
    peak = 0

    async def _slow() -> dict[str, object]:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return {"status": "ok"}

    monkeypatch.setattr(ops, "_database_health", _slow)
    monkeypatch.setattr(ops, "_storage_health", _slow)
    monkeypatch.setattr(ops, "_provider_keys_health", _slow)

    async def _slow_redis(timeout: float = 2.0) -> dict[str, object]:  # noqa: ARG001
        return await _slow()

    monkeypatch.setattr(ops, "redis_health_detail", _slow_redis)

    assert ready_client.get("/health/ready").status_code == 200
    assert peak == 4, "四项检查必须同时在飞；串行时 peak 会是 1"


def test_a_hung_check_is_bounded_by_the_budget(ready_client, monkeypatch):
    """一项挂住只让那一项记超时，探针本身必须返回。"""
    monkeypatch.setattr(ops, "READY_CHECK_TIMEOUT_SECONDS", 0.05)

    async def _hang() -> dict[str, object]:
        await asyncio.sleep(5)
        return {"status": "ok"}

    monkeypatch.setattr(ops, "_storage_health", _hang)
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database")

    response = ready_client.get("/health/ready")

    assert response.status_code == 200, "非必需依赖超时只降级，不该把实例摘流"
    body = response.json()
    assert body["storage"] == {"status": "unavailable", "reason": "timeout"}
    assert body["database"] == {"status": "ok"}
    assert body["status"] == "degraded"


def test_a_hung_required_check_reports_timeout_not_health(ready_client, monkeypatch):
    """必需依赖超时必须 503，且原因写 timeout——「没答上来」不等于「没问题」。"""
    monkeypatch.setattr(ops, "READY_CHECK_TIMEOUT_SECONDS", 0.05)

    async def _hang() -> dict[str, object]:
        await asyncio.sleep(5)
        return {"status": "ok"}

    monkeypatch.setattr(ops, "_database_health", _hang)

    response = ready_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["database"]["reason"] == "timeout"


def test_disabled_dependency_does_not_fail_when_listed_as_required(ready_client, monkeypatch):
    """`disabled` 是「这一档没启用」，不是故障：写进 required 也不该让整站 503。"""
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database,storage")

    async def _disabled() -> dict[str, object]:
        return {"status": "disabled"}

    monkeypatch.setattr(ops, "_storage_health", _disabled)

    response = ready_client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["storage"] == {"status": "disabled"}


def test_unavailable_dependency_still_fails_when_required(ready_client, monkeypatch):
    """上一条的对照组：真不可用仍然要 503，别把 `disabled` 的豁免扩成「什么都不拦」。"""
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database,storage")

    async def _down() -> dict[str, object]:
        return {"status": "unavailable", "reason": "not_configured"}

    monkeypatch.setattr(ops, "_storage_health", _down)

    response = ready_client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_required_set_is_reported_back(ready_client, monkeypatch):
    """把判定依据回显出去：出现 503 时运维第一件事是确认「这台机器把什么当必需」。"""
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database,redis")

    assert ready_client.get("/health/ready").json()["required"] == ["database", "redis"]


def test_unknown_required_names_are_ignored(ready_client, monkeypatch):
    """写错一个词不该让实例永远 503，但也不能静默当成「不用检查」。"""
    monkeypatch.setattr(settings, "readiness_required_dependencies", "database,databse")

    body = ready_client.get("/health/ready").json()

    assert body["required"] == ["database"]
    assert body["status"] == "ready"
