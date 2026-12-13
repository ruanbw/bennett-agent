"""工具运行时的三个 ContextVar 作用域：缓存的用户归属、沙箱的身份归属与工具审计归属。

三者都是「服务端注入、绝不出现在工具参数里」的隐式上下文——模型手里没有可伪造的句柄，
越权与跨用户访问在构造上不可达。合在一个模块是因为职责同源：谁在跑这轮工具。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

# ---------------------------------------------------------------------
# 工具缓存：Tavily 结果缓存是进程级的，key 只有 `(query, max_results)` 时，注入进网页内容的
# 指令会在他人上下文存续到 TTL 结束（I-03）。这里用 ContextVar 按用户 id 隔离；测试无作用域时为空串。
# ---------------------------------------------------------------------
_CACHE_SCOPE: ContextVar[str] = ContextVar("tool_cache_scope", default="")


def current_cache_scope() -> str:
    return _CACHE_SCOPE.get()


@contextmanager
def cache_scope(scope: str | None) -> Iterator[None]:
    token = _CACHE_SCOPE.set((scope or "").strip())
    try:
        yield
    finally:
        _CACHE_SCOPE.reset(token)


# ---------------------------------------------------------------------
# 沙箱：这轮对话该用谁的、哪台执行环境。
# ---------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class SandboxScope:
    """一轮对话的执行环境归属。不可变：作用域一旦注入就不该被下游改写。"""

    user_id: uuid.UUID
    session_id: str


_SANDBOX_SCOPE: ContextVar[SandboxScope | None] = ContextVar("sandbox_scope", default=None)


def current_sandbox_scope() -> SandboxScope | None:
    """当前一轮对话的执行环境归属；不在对话轮内、或没有会话时为 None。"""
    return _SANDBOX_SCOPE.get()


@contextmanager
def sandbox_scope(user_id: uuid.UUID | None, session_id: str | None) -> Iterator[None]:
    """给一轮对话打上执行环境归属。
    `user_id` 缺失或 `session_id` 为空都算「没有作用域」：空 session 会让所有无会话的调用方挤到同一台机器。
    """
    session = (session_id or "").strip()
    scope = SandboxScope(user_id=user_id, session_id=session) if user_id is not None and session else None
    token = _SANDBOX_SCOPE.set(scope)
    try:
        yield
    finally:
        _SANDBOX_SCOPE.reset(token)


# ---------------------------------------------------------------------
# 工具审计：这轮工具执行记到谁名下（user 必填、conversation 可空）。
# ---------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ToolAuditScope:
    """一轮对话的审计归属。不可变：作用域一旦注入就不该被下游改写。"""

    user_id: uuid.UUID
    conversation_id: str | None


_TOOL_AUDIT_SCOPE: ContextVar[ToolAuditScope | None] = ContextVar("tool_audit_scope", default=None)


def current_tool_audit_scope() -> ToolAuditScope | None:
    """当前一轮对话的审计归属；不在对话轮内、或没有登录身份时为 None。"""
    return _TOOL_AUDIT_SCOPE.get()


@contextmanager
def tool_audit_scope(user_id: uuid.UUID | None, conversation_id: str | None) -> Iterator[None]:
    """给一轮对话打上审计归属。

    与 `sandbox_scope` 不同：这里只要求 `user_id`——审计行必须能归到具体用户，
    但会话可以缺失（没带 `session_id` 的轮次照样记，只是 conversation 为空）。
    `user_id` 缺失时没有作用域：不为无身份的调用编一个假用户（与用量账本同口径）。
    """
    conversation = (conversation_id or "").strip() or None
    scope = ToolAuditScope(user_id=user_id, conversation_id=conversation) if user_id is not None else None
    token = _TOOL_AUDIT_SCOPE.set(scope)
    try:
        yield
    finally:
        _TOOL_AUDIT_SCOPE.reset(token)


def resolve_audit_identity() -> tuple[uuid.UUID | None, str | None]:
    """解析当前上下文的审计归属 `(user_id, conversation_id)`，供中央执行点与闸门落库用。

    优先级：显式审计作用域（聊天流每轮注入）> 沙箱作用域（两者齐备时）> 缓存作用域
    （只有用户 id 字符串、没有会话时，如客户端没带 session_id 的轮次）。
    三者都没有（测试直调钩子、非 HTTP 调用方）时返回 `(None, None)`，调用方按「无身份
    不落库」跳过——与用量账本同一口径，不编假用户。
    """
    audit_scope = current_tool_audit_scope()
    if audit_scope is not None:
        return audit_scope.user_id, audit_scope.conversation_id

    sandbox = current_sandbox_scope()
    if sandbox is not None:
        return sandbox.user_id, sandbox.session_id

    raw = current_cache_scope().strip()
    if raw:
        try:
            return uuid.UUID(raw), None
        except ValueError:
            return None, None
    return None, None


__all__ = [
    "SandboxScope",
    "ToolAuditScope",
    "cache_scope",
    "current_cache_scope",
    "current_sandbox_scope",
    "current_tool_audit_scope",
    "resolve_audit_identity",
    "sandbox_scope",
    "tool_audit_scope",
]
