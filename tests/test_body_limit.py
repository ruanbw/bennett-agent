"""请求体上限中间件（H-02 回归锁）。

Starlette/uvicorn 默认不限制 body；同步接口的单条 payload 校验发生在 JSON 解析之后，
因此必须在 ASGI 层先挡住超大请求。直接用 ASGI 调用测试，不引入 HTTP 客户端。
"""

import logging

import pytest

from app import server
from app.config import settings
from app.middleware import MaxBodySizeMiddleware
from app.services.metrics import REQUEST_BODY_TOO_LARGE_TOTAL, metrics


class _Received(Exception):
    """记录 body 已被读取，用于断言「Content-Length 超限时根本没读 body」。"""


def _scope(content_length: int | None = None) -> dict:
    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("ascii")))
    return {"type": "http", "method": "POST", "path": "/api/sync/push", "headers": headers}


async def _run(app, scope, messages):  # noqa: ANN001
    sent: list[dict] = []

    async def receive():
        if not messages:
            return {"type": "http.disconnect"}
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _status(sent: list[dict]) -> int:
    return next(message["status"] for message in sent if message["type"] == "http.response.start")


async def test_declared_content_length_over_limit_is_rejected_without_reading_body():
    called = {"app": False, "read": False}

    async def inner(scope, receive, send):  # noqa: ANN001
        called["app"] = True
        await receive()
        called["read"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = MaxBodySizeMiddleware(inner, max_bytes=1024)
    sent = await _run(
        app,
        _scope(content_length=2048),
        [{"type": "http.request", "body": b"x" * 2048, "more_body": False}],
    )

    assert _status(sent) == 413
    assert called == {"app": False, "read": False}


async def test_chunked_body_over_limit_aborts_with_413():
    """没有 Content-Length 时也必须边读边限制，而不是读完再说。"""

    async def inner(scope, receive, send):  # noqa: ANN001
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = MaxBodySizeMiddleware(inner, max_bytes=100)
    sent = await _run(
        app,
        _scope(),
        [
            {"type": "http.request", "body": b"x" * 60, "more_body": True},
            {"type": "http.request", "body": b"x" * 60, "more_body": True},
        ],
    )

    assert _status(sent) == 413


async def test_normal_413_is_counted():
    """正常路径的 413 也要进指标，否则超限突发时面板只看得到「几乎不发生」的那一支。"""
    before = metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="before_response_started")

    async def inner(scope, receive, send):  # noqa: ANN001
        raise AssertionError("超限请求不该进应用")

    app = MaxBodySizeMiddleware(inner, max_bytes=10)
    sent = await _run(app, _scope(content_length=2048), [])

    assert _status(sent) == 413
    assert metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="before_response_started") == before + 1


async def test_body_too_large_after_the_response_started_is_logged_and_counted(caplog):
    """响应已经开始时补不了 413（只能断开连接），但不能静默吞掉。

    无日志无指标时，现场只剩「客户端看到半截响应就没了」，既分不清是超限、是网络抖动，也不知道
    是哪个端点在响应中途读 body——这条分支本身就不该存在，一旦出现必须有人能看见。
    """
    before = metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="after_response_started")

    async def inner(scope, receive, send):  # noqa: ANN001
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            message = await receive()
            if not message.get("more_body"):
                break

    app = MaxBodySizeMiddleware(inner, max_bytes=100)

    with caplog.at_level(logging.WARNING, logger="app.middleware"):
        sent = await _run(
            app,
            _scope(),
            [
                {"type": "http.request", "body": b"x" * 60, "more_body": True},
                {"type": "http.request", "body": b"x" * 60, "more_body": False},
            ],
        )

    assert _status(sent) == 200, "响应已经发出，不能再补 413"
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("响应已开始" in message for message in warnings)
    assert metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="after_response_started") == before + 1


async def test_body_within_limit_reaches_the_application():
    async def inner(scope, receive, send):  # noqa: ANN001
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    app = MaxBodySizeMiddleware(inner, max_bytes=1024)
    sent = await _run(
        app,
        _scope(content_length=5),
        [{"type": "http.request", "body": b"hello", "more_body": False}],
    )

    assert _status(sent) == 200
    assert sent[-1]["body"] == b"hello"


def test_app_is_wired_without_freezing_the_limit_at_import_time():
    """create_app 必须挂上中间件，且**不把上限拷进实例**。

    上限是可在线调整的系统配置（数据库是权威），而这个中间件在 `create_app()`（导入期）就构造好了。
    构造时传死 `max_bytes`，等于把这一项钉在进程启动那一刻：后台改了不生效，重启也赶不上装配顺序。
    所以这里断言「没传参 + 现读 settings」，而不是断言构造参数等于当时的配置值。
    """
    app = server.create_app()
    middleware = [entry for entry in app.user_middleware if entry.cls is MaxBodySizeMiddleware]
    assert middleware, "未注册 MaxBodySizeMiddleware"
    assert "max_bytes" not in middleware[0].kwargs, "上限不能在这里写死：它要跟着运行期配置走"


def test_middleware_limit_follows_the_live_setting():
    """改 `settings.max_request_body_bytes` 之后，已构造好的中间件下次请求就用新值。"""
    middleware = MaxBodySizeMiddleware(lambda *_: None)  # type: ignore[arg-type]
    original = settings.max_request_body_bytes
    try:
        settings.max_request_body_bytes = 1234
        assert middleware.limit == 1234
    finally:
        settings.max_request_body_bytes = original
    # 显式传入的值仍然优先：测试要固定阈值时不必改全局配置
    assert MaxBodySizeMiddleware(lambda *_: None, max_bytes=99).limit == 99  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["chunked", "understated-content-length"])
async def test_over_limit_body_is_413_through_the_full_middleware_stack(monkeypatch, mode):
    """完整中间件栈里超限也是 413，不能被内侧的 UnhandledErrorMiddleware 吞成 500。

    `UnhandledErrorMiddleware` 注册在 `MaxBodySizeMiddleware` 内侧：路由读 body 时
    `limited_receive` 抛出的 `_BodyTooLarge` 会先经过它。原来的裸 `except Exception`
    把它当未处理异常回 500，`request_body_too_large_total` 也不计数。这里用
    `create_app()` 的真实中间件顺序加一条只读原始 body 的临时路由走通整条链路；
    `chunked` 没有 Content-Length，`understated-content-length` 声明的值小于实际上限。
    """
    import httpx
    from fastapi import Request

    app = server.create_app()

    @app.post("/api/_test_body_limit_probe")
    async def read_body(request: Request) -> dict[str, bool]:
        await request.body()
        return {"ok": True}

    monkeypatch.setattr(settings, "max_request_body_bytes", 100)
    before = metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="before_response_started")

    async def chunks():
        yield b"x" * 60
        yield b"x" * 60

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        if mode == "chunked":
            response = await client.post("/api/_test_body_limit_probe", content=chunks())
        else:
            response = await client.post(
                "/api/_test_body_limit_probe", content=b"x" * 120, headers={"content-length": "10"}
            )

    assert response.status_code == 413, response.text
    assert response.json()["detail"] == "请求体过大，已拒绝"
    assert metrics.counter_value(REQUEST_BODY_TOO_LARGE_TOTAL, phase="before_response_started") == before + 1
