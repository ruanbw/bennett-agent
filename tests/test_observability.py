"""可观测性的行为锁。

三条东西要钉住：

1. **请求 ID 的传播**：它必须同时出现在响应头与该请求的全部日志行里，否则「报障
   时给个编号」这件事在运维侧接不上；
2. **指标口径**：错误率必须能被算出来（成功的轮次与失败的轮次落在同一组标签下），
   且标签基数有界（否则指标自己会变成内存泄漏）；
3. **健康检查的两层语义**：liveness 不碰数据库（否则数据库抖动会触发重启风暴），
   readiness 必须碰（否则进程假活着一直在 500）。
"""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.observability import (
    RequestIdFilter,
    new_request_id,
    sanitize_request_id,
)
from app.services.metrics import MAX_SERIES_PER_METRIC, MetricsRegistry


# ---------------------------------------------------------------------
# 请求 ID
# ---------------------------------------------------------------------
def test_new_request_id_is_short_hex():
    request_id = new_request_id()

    assert len(request_id) == 12
    assert all(char in "0123456789abcdef" for char in request_id)


def test_two_request_ids_differ():
    assert new_request_id() != new_request_id()


@pytest.mark.parametrize(
    "raw",
    ["abc-123", "req.42_x", "A" * 64],
)
def test_valid_incoming_request_id_is_kept(raw):
    """网关/客户端已经带了 ID 时不再生成新的：链路里应当只有一个 ID。"""
    assert sanitize_request_id(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "A" * 65,  # 超长
        "bad\nvalue",  # 换行会伪造一条日志行
        "带中文",  # 非 ASCII
        "has space",
    ],
)
def test_invalid_incoming_request_id_is_rejected(raw):
    assert sanitize_request_id(raw) is None


def test_filter_fills_placeholder_outside_request():
    """不在请求上下文里时给 `-` 而不是空串：日志格式的空缺会让列错位。"""
    record = logging.LogRecord(
        name="t", level=logging.INFO, pathname=__file__, lineno=1, msg="m", args=(), exc_info=None
    )

    RequestIdFilter().filter(record)

    assert getattr(record, "request_id", None) == "-"


def test_filter_uses_context_value_inside_request():
    token = _set_request_id("abc123")
    try:
        record = logging.LogRecord(
            name="t", level=logging.INFO, pathname=__file__, lineno=1, msg="m", args=(), exc_info=None
        )
        RequestIdFilter().filter(record)

        assert getattr(record, "request_id", None) == "abc123"
    finally:
        _reset_request_id(token)


def _set_request_id(value: str):  # noqa: ANN202
    from app.observability import _request_id

    return _request_id.set(value)


def _reset_request_id(token) -> None:  # noqa: ANN001
    from app.observability import _request_id

    _request_id.reset(token)


# ---------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------
def test_counter_accumulates_per_label_set():
    registry = MetricsRegistry()

    registry.increment("t_total", model="a")
    registry.increment("t_total", model="a", amount=2)
    registry.increment("t_total", model="b")

    assert registry.counter_value("t_total", model="a") == 3.0
    assert registry.counter_value("t_total", model="b") == 1.0
    assert registry.counter_value("t_total", model="c") == 0.0


def test_label_order_does_not_create_new_series():
    """标签顺序不同必须是同一条序列，否则每个调用点的关键字顺序都会凭空多一条。"""
    registry = MetricsRegistry()

    registry.increment("t_total", a="1", b="2")
    registry.increment("t_total", b="2", a="1")

    samples = registry.snapshot()
    assert len(samples) == 1
    assert samples[0].value == 2.0


def test_histogram_buckets_are_cumulative():
    """Prometheus 的 `le` 是累计语义；写成非累计，分位数会算错。"""
    registry = MetricsRegistry()
    for value in (0.001, 0.05, 0.3, 5.0):
        registry.observe("d_seconds", value)

    sample = registry.snapshot()[0]

    assert sample.buckets is not None, "计数器型指标不该出现在直方图断言里"
    bounds = {bound: count for bound, count in sample.buckets}
    assert bounds[0.005] == 1  # 只有 0.001 落在这里
    assert bounds[0.1] == 2  # 累计：0.001 + 0.05
    assert bounds[1.0] == 3
    assert bounds[float("inf")] == 4
    assert sample.count == 4


def test_histogram_overflow_goes_to_inf_bucket():
    registry = MetricsRegistry()
    registry.observe("d_seconds", 999.0)

    sample = registry.snapshot()[0]

    assert sample.buckets is not None
    assert sample.buckets[-1] == (float("inf"), 1)
    assert sample.count == 1


def test_negative_observation_is_clamped():
    """时钟回拨能产生负耗时；记成负数会让求和与分位数全错。"""
    registry = MetricsRegistry()
    registry.observe("d_seconds", -1.0)

    sample = registry.snapshot()[0]
    assert sample.sum_seconds == 0.0
    assert sample.count == 1


def test_series_cardinality_is_capped():
    """高基数标签会变成内存泄漏——上限必须真的生效，而不是只在注释里。"""
    registry = MetricsRegistry()
    for index in range(MAX_SERIES_PER_METRIC + 20):
        registry.increment("t_total", id=str(index))

    assert len(registry.snapshot()) == MAX_SERIES_PER_METRIC


def test_dropped_samples_are_counted_per_metric():
    """丢弃必须留痕：`_dropped` 原先只在内存里累加、从不外露，于是「指标少了一截」
    在监控上完全看不出来。这里锁住「能读到数量」这个前提。"""
    registry = MetricsRegistry()
    for index in range(MAX_SERIES_PER_METRIC + 7):
        registry.increment("t_total", id=str(index))
    registry.observe("d_seconds", 0.1, id="only-one")

    assert registry.dropped_counts() == {"t_total": 7}


def test_dropped_counts_returns_a_copy():
    """返回副本：导出端点在锁外遍历，遍历一个正在被写入的内部 dict 会抛 RuntimeError。"""
    registry = MetricsRegistry()
    for index in range(MAX_SERIES_PER_METRIC + 1):
        registry.increment("t_total", id=str(index))

    snapshot = registry.dropped_counts()
    snapshot["t_total"] = 999

    assert registry.dropped_counts() == {"t_total": 1}


def test_reset_clears_everything():
    registry = MetricsRegistry()
    registry.increment("t_total", a="1")
    registry.observe("d_seconds", 0.1)

    registry.reset()

    assert registry.snapshot() == []


def test_snapshot_is_sorted_for_stable_output():
    """输出顺序稳定，断言（与 diff 审阅）才有意义。"""
    registry = MetricsRegistry()
    registry.increment("b_total", x="1")
    registry.increment("a_total", x="1")

    assert [sample.name for sample in registry.snapshot()] == ["a_total", "b_total"]


# ---------------------------------------------------------------------
# HTTP 指标的方法标签
# ---------------------------------------------------------------------
def _metrics_client() -> TestClient:
    """带 `HttpMetricsMiddleware` 的最小应用：方法标签的行为只有过一遍中间件才能断言。"""
    from app.observability import HttpMetricsMiddleware

    app = FastAPI()
    app.add_middleware(HttpMetricsMiddleware)

    @app.api_route(
        "/api/thing",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    )
    async def thing() -> dict[str, str]:
        return {"ok": "1"}

    return TestClient(app)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("GET", "GET"),
        ("get", "GET"),
        ("PROPFIND", "<other>"),  # 合法 token，但不是本服务的方法
        ("X-FLOOD-001", "<other>"),
        ("", "<other>"),
        (None, "<other>"),
    ],
)
def test_method_label_is_whitelisted(raw, expected):
    """请求行里的 method 由客户端随便填（h11 只要求它是一个 token），所以标签必须过白名单。"""
    from app.observability import _method_label

    scope = {} if raw is None else {"method": raw}

    assert _method_label(scope) == expected


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_standard_methods_keep_their_own_label(method):
    """白名单内的标准方法必须原样保留：看板按 method 拆分口径不能变。"""
    from app.services.metrics import HTTP_REQUESTS_TOTAL, metrics

    metrics.reset()
    try:
        _metrics_client().request(method, "/api/thing")

        assert metrics.counter_value(HTTP_REQUESTS_TOTAL, method=method, route="/api/thing", status="2xx") == 1.0
    finally:
        metrics.reset()


def test_nonstandard_methods_are_folded_into_one_label():
    """免登录发约 `MAX_SERIES_PER_METRIC` 个不同 method 就能吃满额度，此后真实流量的样本
    被永久静默丢弃（「错误率突然归零」比「错误率升高」难发现得多）。归一成一个固定标签
    之后，标签基数与方法集合一起封顶。"""
    from app.observability import _OTHER_METHOD
    from app.services.metrics import HTTP_REQUEST_DURATION, HTTP_REQUESTS_TOTAL, metrics

    metrics.reset()
    try:
        client = _metrics_client()
        for index in range(MAX_SERIES_PER_METRIC + 20):
            client.request(f"X-FLOOD-{index:03d}", "/api/thing")

        http_samples = [
            sample for sample in metrics.snapshot() if sample.name in {HTTP_REQUESTS_TOTAL, HTTP_REQUEST_DURATION}
        ]
        # 无论打多少种 method，方法标签只有一个取值，且序列数远小于上限
        assert {sample.labels.get("method") for sample in http_samples} == {_OTHER_METHOD}
        assert len(http_samples) <= 2

        counted = sum(
            sample.value or 0.0
            for sample in http_samples
            if sample.name == HTTP_REQUESTS_TOTAL and sample.labels.get("method") == _OTHER_METHOD
        )
        assert counted == float(MAX_SERIES_PER_METRIC + 20), "归一后的样本必须照常计数，不能连真实流量一起丢"
    finally:
        metrics.reset()


# ---------------------------------------------------------------------
# 运维端点
# ---------------------------------------------------------------------
@pytest.fixture
def ops_client():
    from app.api.ops import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_health_does_not_touch_the_database(monkeypatch, ops_client):
    """liveness 不能碰数据库：数据库抖动时触发重启只会把在途请求一起丢掉。"""
    from app.api import ops

    class _ExplodingEngine:
        """一旦被访问就炸——`/health` 不该碰数据库。"""

        def __getattr__(self, name):  # noqa: ANN001
            raise AssertionError(f"liveness 不该访问数据库（用到了 engine.{name}）")

    monkeypatch.setattr(ops, "engine", _ExplodingEngine())

    response = ops_client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_reports_version(ops_client):
    response = ops_client.get("/health")

    assert response.json()["version"]


def test_metrics_endpoint_is_hidden_by_default(monkeypatch, ops_client):
    """默认关闭：多开一个免认证端点就多一分侦察面。

    返回 404 而不是 403——「不存在」比「存在但你不能看」泄露的信息更少。
    """
    monkeypatch.setattr(settings, "metrics_enabled", False)

    assert ops_client.get("/api/metrics").status_code == 404


def test_metrics_endpoint_renders_prometheus_text(monkeypatch, ops_client):
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.increment("test_counter_total", route="/api/x", status="2xx")
    metrics.observe("test_duration_seconds", 0.3, route="/api/x")

    response = ops_client.get("/api/metrics")

    assert response.status_code == 200
    body = response.text
    assert 'test_counter_total{route="/api/x",status="2xx"} 1' in body
    assert "# TYPE test_counter_total counter" in body
    assert "# TYPE test_duration_seconds histogram" in body
    assert 'test_duration_seconds_bucket{le="0.5",route="/api/x"} 1' in body
    assert "test_duration_seconds_count" in body
    metrics.reset()


def test_metrics_endpoint_escapes_quotes_in_label_values(monkeypatch, ops_client):
    """标签值里的引号/反斜杠必须转义，否则整份 exposition 会解析失败。"""
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.increment("test_total", route='we"ird\\path')

    body = ops_client.get("/api/metrics").text

    assert 'route="we\\"ird\\\\path"' in body
    metrics.reset()


def test_metrics_output_has_no_labels_suffix_for_empty_labels(monkeypatch, ops_client):
    """无标签时输出 `name 1` 而不是 `name{} 1`：两种都合法，但后者会让 grep 变麻烦。"""
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.increment("bare_total")

    body = ops_client.get("/api/metrics").text

    assert "bare_total 1" in body
    assert "bare_total{}" not in body
    metrics.reset()


def test_metrics_type_line_is_emitted_once_per_metric_name(monkeypatch, ops_client):
    """同名指标有多个标签组合时，`# TYPE` 只能有一行且在所有样本之前。

    exposition 规范里 `# TYPE` 是**指标级**元数据；逐条样本各写一行，Prometheus 抓取时
    会报 `duplicate metrics` 并丢弃整份响应——也就是「监控看起来配好了，其实一条都没入库」。
    默认指标里 `http_requests_total` 天生就有 method×route×status 多个组合，这不是边角情况。
    """
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.increment("dup_total", route="/api/a")
    metrics.increment("dup_total", route="/api/b")

    body = ops_client.get("/api/metrics").text
    lines = body.splitlines()

    type_lines = [line for line in lines if line.startswith("# TYPE dup_total ")]
    assert type_lines == ["# TYPE dup_total counter"]

    type_index = lines.index(type_lines[0])
    sample_indexes = [index for index, line in enumerate(lines) if line.startswith("dup_total{")]
    assert len(sample_indexes) == 2
    assert all(type_index < index for index in sample_indexes)
    metrics.reset()


def test_metrics_endpoint_exports_dropped_series_count(monkeypatch, ops_client):
    """额度打满后必须能看出「丢了多少」：`_dropped` 原先从不外露，指标永久变少却没有任何信号。

    这条计数器直接由注册表渲染、不走 `increment`——否则它自己也要占一条序列，满额时
    它连「自己被丢了」都记不下来。
    """
    from app.services.metrics import METRICS_SERIES_DROPPED_TOTAL, metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    for index in range(MAX_SERIES_PER_METRIC + 3):
        metrics.increment("flooded_total", id=str(index))

    body = ops_client.get("/api/metrics").text

    assert f"# TYPE {METRICS_SERIES_DROPPED_TOTAL} counter" in body
    assert f'{METRICS_SERIES_DROPPED_TOTAL}{{metric="flooded_total"}} 3' in body
    metrics.reset()


def test_metrics_endpoint_omits_dropped_series_when_nothing_was_dropped(monkeypatch, ops_client):
    """只输出非零项：一堆 `... 0` 会让看板与 grep 都变成噪声。"""
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.increment("fine_total")

    body = ops_client.get("/api/metrics").text

    assert "metrics_series_dropped_total" not in body
    metrics.reset()


def test_metrics_histogram_type_line_is_emitted_once_per_metric_name(monkeypatch, ops_client):
    """直方图同理：多标签组合下 TYPE 只有一行，且先于 `_bucket` 样本。"""
    from app.services.metrics import metrics

    monkeypatch.setattr(settings, "metrics_enabled", True)
    metrics.reset()
    metrics.observe("dup_seconds", 0.3, route="/api/a")
    metrics.observe("dup_seconds", 0.7, route="/api/b")

    lines = ops_client.get("/api/metrics").text.splitlines()

    type_lines = [line for line in lines if line.startswith("# TYPE dup_seconds ")]
    assert type_lines == ["# TYPE dup_seconds histogram"]
    assert lines.index(type_lines[0]) < next(
        index for index, line in enumerate(lines) if line.startswith("dup_seconds_bucket")
    )
    metrics.reset()


def test_ops_routes_are_not_in_openapi():
    """/health 与 /api/metrics 不该出现在 API 文档里：它们是运维端点，不是业务契约。"""
    from app.server import create_app

    spec = create_app().openapi()

    assert "/health" not in spec["paths"]
    assert "/health/ready" not in spec["paths"]
    assert "/api/metrics" not in spec["paths"]


def test_default_buckets_cover_the_real_stream_budget():
    """桶上界必须盖住单轮对话的真实总时长预算，否则长流全落 `+Inf`、p95 不可读。

    这条曾经真的坏过：桶上界是 60 秒，而注释里写着「`TOTAL_STREAM_BUDGET_SECONDS`
    是 120」——真实值是 600。两处都错，于是 60~600 秒的样本一个都进不了任何桶，
    首字延迟的分位数在长流场景下静默失真。
    """
    from app.services.chat_service import TOTAL_STREAM_BUDGET_SECONDS
    from app.services.metrics import DEFAULT_BUCKETS

    assert list(DEFAULT_BUCKETS) == sorted(DEFAULT_BUCKETS), "桶必须递增"
    assert DEFAULT_BUCKETS[-1] >= TOTAL_STREAM_BUDGET_SECONDS, (
        f"桶上界 {DEFAULT_BUCKETS[-1]} 小于单轮预算 {TOTAL_STREAM_BUDGET_SECONDS}：长流会落进 +Inf"
    )


def test_unhandled_error_reports_the_same_request_id_as_the_header_and_logs():
    """500 的 `error_id` 必须能拿去搜日志——这是「报障时给个编号」的全部意义。

    这条路径踩过的坑：中间件只设 ContextVar，而处理器挂在最外层 `ServerErrorMiddleware`，
    跑到时 ContextVar 已被 `finally` 复位，于是每个 500 都带 `error_id="-"`，
    `-` 在日志里一条也搜不到。修法是中间件同时写 `scope["state"]`。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.observability import REQUEST_ID_HEADER, RequestContextMiddleware
    from app.server import _install_unhandled_error_handler

    app = FastAPI()
    _install_unhandled_error_handler(app)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/boom")

    assert response.status_code == 500
    error_id = response.json()["error_id"]
    assert error_id != "-", "500 拿回了占位编号：scope['state'] 没被写入"
    assert response.headers[REQUEST_ID_HEADER] == error_id, "响应头与错误体必须是同一个编号"


def test_client_supplied_request_id_still_reaches_the_error_handler():
    """合法的外来 ID 要保留到 500 响应里：反代/网关通常是它先分配 ID。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.observability import REQUEST_ID_HEADER, RequestContextMiddleware
    from app.server import _install_unhandled_error_handler

    app = FastAPI()
    _install_unhandled_error_handler(app)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/boom", headers={REQUEST_ID_HEADER: "abc123def456"})

    assert response.json()["error_id"] == "abc123def456"


def test_unhandled_exception_is_counted_as_5xx_not_none():
    """未捕获异常由最外层 ServerErrorMiddleware 回 500，不经过 metrics 的 send_wrapper。

    旧行为把它记成 `none`（「响应前就断开」），5xx 错误率恒为 0，值班的人会去查网络。
    """
    from app.observability import HttpMetricsMiddleware
    from app.services.metrics import HTTP_REQUESTS_TOTAL, metrics

    app = FastAPI()
    app.add_middleware(HttpMetricsMiddleware)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    metrics.reset()
    try:
        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/boom")

        assert response.status_code == 500
        assert metrics.counter_value(HTTP_REQUESTS_TOTAL, method="GET", route="/boom", status="5xx") == 1.0
        assert metrics.counter_value(HTTP_REQUESTS_TOTAL, method="GET", route="/boom", status="none") == 0.0
    finally:
        metrics.reset()


def test_500_keeps_cors_and_security_headers_for_cross_origin_clients():
    """500 由最外层 ServerErrorMiddleware 生成时会绕过 CORS 与安全头。

    跨域部署下浏览器把它变成 `Failed to fetch`：前端分不清 500 与断网，也读不到
    `error_id`。异常捕获必须在 CORS 内侧。
    """
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.testclient import TestClient

    from app.middleware import SecurityHeadersMiddleware
    from app.observability import REQUEST_ID_HEADER, RequestContextMiddleware
    from app.server import UnhandledErrorMiddleware

    app = FastAPI()
    # 注册顺序：后注册的更外层；Unhandled 在 CORS 内侧。
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://app.test"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/api/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/api/boom", headers={"Origin": "https://app.test"})

    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == "https://app.test"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers[REQUEST_ID_HEADER] == response.json()["error_id"]
