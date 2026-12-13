"""HTTP 中间件：请求体大小上限、登录 CSRF 守卫、安全响应头。

Starlette 默认不限制请求体大小，而 body 校验发生在 Pydantic 解析之后，且注册完全开放——
不在这里挡，任何人都能用超大 body 把单进程内存打满（H-02）。
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlsplit

from app.services.metrics import REQUEST_BODY_TOO_LARGE_TOTAL, metrics

logger = logging.getLogger(__name__)


#: 请求体超限时抛出的内部异常；只在本模块内用于中断读取。
class _BodyTooLarge(Exception):
    pass


def _declared_content_length(scope: dict[str, Any]) -> int | None:
    """解析 `Content-Length`；缺失或非法返回 None（非法值交给上层框架处理）。"""
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


async def _send_413(send: Any) -> None:
    # 正常路径的 413 也要计数：否则 `request_body_too_large_total` 只在「响应已开始、只能断连」
    # 那一支增长，超限突发时面板上看不出真正的量级（那一支在线上几乎不发生）。
    metrics.increment(REQUEST_BODY_TOO_LARGE_TOTAL, phase="before_response_started")
    body = json.dumps({"detail": "请求体过大，已拒绝"}, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class MaxBodySizeMiddleware:
    """限制单个 HTTP 请求体大小；超限返回 413。

    纯 ASGI 实现而非 `BaseHTTPMiddleware`：后者多包一层 task，且对 SSE 这类流式响应有
    已知的缓冲/取消问题，不适合 `/api/chat`。
    """

    def __init__(self, app: Any, *, max_bytes: int | None = None) -> None:
        """`max_bytes=None` 表示「每次请求现读 `settings.max_request_body_bytes`」。

        默认就是这样接的：上限是可以在线调整的配置项，而中间件在 `create_app()`（导入期）就构造好了——
        把值拷进实例等于把这一项钉死在进程启动的那一刻，后台改了不生效，重启也未必赶得上装配顺序。
        """
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("max_bytes 必须 >= 1")
        self.app = app
        self.max_bytes = max_bytes

    @property
    def limit(self) -> int:
        """当前生效的上限。显式传入的值优先（测试要固定阈值，不受部署配置影响）。"""
        if self.max_bytes is not None:
            return self.max_bytes
        from app.config import settings

        return settings.max_request_body_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        limit = self.limit
        declared = _declared_content_length(scope)
        if declared is not None and declared > limit:
            await _send_413(send)
            return

        received = 0
        response_started = False

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # 抛到本中间件的 try/except，应用不会把它当正常输入继续处理。
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            # 只有响应尚未开始时才能补 413；已开始写说明 body 是响应中途读的（本服务无此
            # 端点），此时只能让连接按异常关闭。
            if not response_started:
                await _send_413(send)
                return
            # 静默断连等于「客户端看到半截响应就没了、服务端零线索」：既没法定位是哪个端点
            # 在读 body，也没法和网络抖动区分。响应已经发出，413 补不了，至少留下日志与指标。
            logger.warning(
                "请求体超过上限 %d 字节，但响应已开始：只能关闭连接（path=%s）",
                limit,
                scope.get("path", ""),
            )
            metrics.increment(REQUEST_BODY_TOO_LARGE_TOTAL, phase="after_response_started")


# ---------------------------------------------------------------------
# 跨站请求守卫（登录 CSRF）
# ---------------------------------------------------------------------

#: 不改变服务端状态的方法，不需要 Origin 校验。
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def _header(scope: dict[str, Any], name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _origin_of(url: str) -> str | None:
    """把 URL 归一化成 `scheme://host[:port]`；非 http(s) 返回 None。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _host_of(url: str) -> str | None:
    origin = _origin_of(url)
    if origin is None:
        return None
    return urlsplit(origin).netloc


def _forbidden() -> tuple[int, bytes]:
    body = json.dumps({"detail": "跨站请求被拒绝"}, ensure_ascii=False).encode("utf-8")
    return 403, body


class OriginGuardMiddleware:
    """拒绝浏览器发起的跨站状态变更请求（`/api/*` 的非安全方法）。

    SameSite=Lax 只限制是否携带已有 cookie，不阻止跨站顶层表单 POST 写入新会话 cookie——受害者会被
    静默登入攻击者账号（M-01）。来源取自 CORS_ALLOWED_ORIGINS；都没有时只拒 cross-site。

    `*` 只影响 CORS 响应头（浏览器侧的可读性），**不**在这里短路：两者目标不同——CORS 控的是
    「页面能不能读响应」，本中间件控的是「请求能不能改变服务端状态」。任意源都要放行时必须显式开
    `csrf_allow_any_origin`，否则写方法仍要求 Origin 同 host 或命中显式列表。
    """

    def __init__(self, app: Any, *, allowed_origins: list[str], allow_any_origin: bool = False) -> None:
        self.app = app
        self.allowed_origins = {origin.rstrip("/").lower() for origin in allowed_origins}
        self.allow_any_origin = allow_any_origin

    def _allowed(self, origin: str, request_host: str | None) -> bool:
        candidate = origin.rstrip("/").lower()
        # `null`（沙箱 iframe / data: 页面）永远拒绝，即使开了任意源：它拿不到真实来源信息。
        if not candidate or candidate == "null":
            return False
        if self.allow_any_origin:
            return True
        if candidate in self.allowed_origins:
            return True
        candidate_host = _host_of(candidate)
        return bool(candidate_host and request_host and candidate_host == request_host.lower())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("method", "GET").upper() in _SAFE_METHODS or not scope.get("path", "").startswith("/api"):
            await self.app(scope, receive, send)
            return

        request_host = _header(scope, b"host")
        origin = _header(scope, b"origin")
        referer = _header(scope, b"referer")
        sec_fetch_site = (_header(scope, b"sec-fetch-site") or "").strip().lower()

        if origin is not None:
            candidate_origin = origin
            allowed = self._allowed(origin, request_host)
            reason = "origin_not_allowed"
        elif referer is not None:
            # Referer 的 path/query 可能带令牌或邮箱，只记归一化后的 scheme://host。
            candidate_origin = _origin_of(referer)
            allowed = bool(candidate_origin and self._allowed(candidate_origin, request_host))
            reason = "referer_not_allowed"
        else:
            candidate_origin = None
            allowed = sec_fetch_site != "cross-site"
            reason = "sec_fetch_site_cross_site"

        if not allowed:
            # 拒绝路径必须留痕：反代改写 Host 或漏配来源时，生产所有写请求 403 而服务端零线索，
            # 真实跨站探测也看不见。不记 cookie（日志会进集中式日志系统）。
            logger.warning(
                "跨站请求被拒绝：reason=%s origin=%s host=%s path=%s",
                reason,
                candidate_origin,
                request_host,
                scope.get("path", ""),
            )
            metrics.increment("csrf_rejected_total", reason=reason)
            status_code, body = _forbidden()
            await send(
                {
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------------
# 安全响应头 / 缓存策略
# ---------------------------------------------------------------------

#: 所有响应都带的基线头：`nosniff` 阻止浏览器把错误页/上游内容按 HTML 猜类型，
#: `X-Frame-Options` 防点击劫持（`/docs` 这类页面也需要）。
#: CSP 只发 Report-Only：策略按 API 响应语境取最保守的 `default-src 'none'` 起步，
#: 但基线头作用于全部 HTTP 响应；强制版 `Content-Security-Policy` 会拦截请求，若后端
#: 发出页面（如 `/docs`）或同源部署形态变化就可能误伤，先只收集违规报告、不拦截。
_BASE_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy-report-only", b"default-src 'none'; frame-ancestors 'none'; base-uri 'none'"),
)

#: 只在 cookie 标了 Secure（即部署确实走 HTTPS）时追加。`max-age` 取一年：太短起不到
#: 「首次明文请求之后全部强制 HTTPS」的作用，太长又会让回退 HTTPS 的部署难以恢复。
_HSTS_HEADER: tuple[bytes, bytes] = (b"strict-transport-security", b"max-age=31536000")


class SecurityHeadersMiddleware:
    """给 `/api/*` 响应加安全头，且默认 `Cache-Control: no-store`。

    `/api/auth/me`、`/api/admin/users` 的响应含账号与角色信息：没有显式 Cache-Control 时，
    浏览器与中间缓存会把带 cookie 的 GET 留在本地（共享电脑）。已有值不覆盖。

    `hsts` 由 `settings.auth_cookie_secure` 驱动：HSTS 只在真走 HTTPS 时有意义，也给
    「用户手敲 http://」与中间人换证书两类问题兜底。不写 `includeSubDomains`——域范围
    属于部署侧决策，写死会把无关子域一起锁死，事后无法回退。
    """

    def __init__(self, app: Any, *, hsts: bool = False) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        is_api = scope.get("path", "").startswith("/api")

        async def wrapped_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {name.lower() for name, _value in headers}
                for name, value in _BASE_SECURITY_HEADERS:
                    if name not in existing:
                        headers.append((name, value))
                if is_api and b"cache-control" not in existing:
                    headers.append((b"cache-control", b"no-store"))
                if self.hsts and _HSTS_HEADER[0] not in existing:
                    headers.append(_HSTS_HEADER)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, wrapped_send)
