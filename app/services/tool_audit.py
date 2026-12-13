"""工具审计服务：把一次工具调用的执行/审批结局落一行 `tool_audit`，并提供管理端查询形状。

落库是 **best-effort**（契约与 `usage_ledger.record_turn_usage` 同口径）：独立 session
插入并 commit，吞掉一切数据库异常只记日志，唯一例外是 `CancelledError` 必须原样上抛。
审计写失败绝不能让一次工具执行或一轮对话失败——它自己失败时只丢这一行。

隐私契约（与 `docs/design/security.md` 的日志脱敏一节同一条线）：参数只存哈希与键名，
绝不存值、绝不存命令正文、绝不存工具输出。

- `args_hash`：规范化入参的 sha256 hex（64 字符）。规范化方式：能解析成 JSON 的先解析、
  再按键排序紧凑编码（`sort_keys` + `separators=(",", ":")`，与 `approval_token.canonical_args`
  同一思路）；解析失败用原始文本的 UTF-8 字节。键序不同、空白不同但语义相同的入参
  得到同一哈希；任一值不同则哈希不同。
- `arg_keys`：顶层参数键名列表（排序后）。非对象入参（纯文本、数组）没有键名，存空列表。

哈希只防回放比对（审计行之间能否认出「同一份参数」），不替代 `approval_token` 的 MAC
签名：签名证明的是「这组调用是服务端发出去的」，哈希不证明任何东西的来源，它只是把
入参压成一段可比对但不可还原的摘要。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from app.db import ToolAudit, async_session_maker
from app.db.models.tool_audit import APPROVAL_SOURCES, RESULT_STATUSES
from app.runtime.scopes import resolve_audit_identity

logger = logging.getLogger(__name__)


def _canonical_text(value: Any) -> str:  # noqa: ANN401 - 入参形状由调用方决定，这里只做规范化
    """规范化入参的文本形态：JSON 键排序紧凑编码；不可序列化对象退回 `str()`。

    `default=str` 是给校验后的入参里可能出现的非 JSON 值（如日期、枚举）兜底的：
    它们进不了 JSON 就用字符串形态进哈希——同一进程里同一对象得到同一摘要即可，
    跨进程一致性不是审计哈希的承诺（它只做同一部署内的比对）。
    """
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _normalized_args(args: Any) -> tuple[Any, list[str]]:  # noqa: ANN401
    """把入参归一成 `(规范化对象或原始文本, 顶层键名)`。

    - `None` 按空对象处理（无参工具的入参就是 `{}`，两种写法该是同一份调用）；
    - dict / Mapping：键名取顶层键（强制转字符串排序），对象原样进规范化编码；
    - str：先试解析 JSON——解析成对象/数组/标量时用解析后的值（键序无关），
      解析失败返回原始文本本身，由调用方直接哈希原文；
    - 有 `model_dump` 的对象（pydantic 校验后的入参模型）：用其数据形态；
    - 其余对象：原样交给规范化编码的 `default=str` 兜底，键名为空。
    """
    if args is None:
        return {}, []
    if isinstance(args, Mapping):
        return dict(args), sorted(str(key) for key in args)
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except (TypeError, ValueError):
            return args, []
        if isinstance(parsed, Mapping):
            return dict(parsed), sorted(str(key) for key in parsed)
        return parsed, []
    model_dump = getattr(args, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
        except Exception:  # noqa: BLE001 - 归一化失败不该挡住执行；退回原对象走 str 兜底
            return args, []
        if isinstance(dumped, Mapping):
            return dict(dumped), sorted(str(key) for key in dumped)
        return dumped, []
    return args, []


def extract_arg_keys(args: Any) -> list[str]:  # noqa: ANN401
    """入参的顶层键名（排序后）；非对象入参返回空列表。只出键名，绝不带值。"""
    _, keys = _normalized_args(args)
    return keys


def hash_tool_args(args: Any) -> str:  # noqa: ANN401
    """规范化入参的 sha256 hex（64 字符）：JSON 键排序后编码，解析失败用原始文本哈希。

    键序无关（`{"a":1,"b":2}` 与 `{"b":2,"a":1}` 同哈希）、值不同则哈希不同。
    字符串入参先解析再规范化，所以 JSON 文本与等价 dict 得到同一哈希；
    非 JSON 文本直接哈希原文 UTF-8 字节。
    """
    normalized, _ = _normalized_args(args)
    return hashlib.sha256(_payload_bytes(normalized)).hexdigest()


def _payload_bytes(normalized: Any) -> bytes:  # noqa: ANN401
    """规范化对象进哈希的字节：原始文本走 UTF-8，其余走 canonical 编码（见 `hash_tool_args`）。"""
    if isinstance(normalized, str):
        return normalized.encode("utf-8")
    return _canonical_text(normalized).encode("utf-8")


def summarize_tool_args(args: Any) -> tuple[str, list[str]]:  # noqa: ANN401
    """一次归一化同时得出 `(args_hash, arg_keys)`，落库路径用这一份避免解析两遍。"""
    normalized, keys = _normalized_args(args)
    return hashlib.sha256(_payload_bytes(normalized)).hexdigest(), keys


#: 来源 × 结果的合法组合，与表上的 CHECK（`ck_tool_audit_source_result`）同源：
#: service 层先挡一道（写错组合直接跳过并告警），库层 CHECK 是最后一道。
_VALID_SOURCE_RESULTS = frozenset(
    {
        ("preauthorized", "success"),
        ("preauthorized", "error"),
        ("approved", "success"),
        ("approved", "error"),
        ("denied", "denied"),
        ("deferred", "deferred"),
    }
)


async def record_tool_audit(
    user_id: uuid.UUID | None,
    conversation_id: str | None,
    tool_name: str,
    *,
    risk_level: str | None = None,
    approval_source: str,
    args: Any = None,  # noqa: ANN401 - 只进哈希与键名提取，不落原文（见模块 docstring）
    result_status: str,
    duration_ms: int | None = None,
    session_factory=None,  # noqa: ANN001 - async_session_maker 或其替身，须返回异步上下文管理器
) -> None:
    """把一次调用结局落一行审计。**best-effort：失败只记日志，绝不外抛。**

    契约要点（与 `record_turn_usage` 同口径）：
    - 开独立 session 插入并 commit；审计写失败（库抖动、约束冲突）不能让工具执行或
      对话轮次失败。唯一例外是 `CancelledError`，必须原样上抛。
    - `user_id` 为 `None`（测试或非 HTTP 调用方）直接跳过：审计行必须能归到具体用户，
      为它编一个假用户比不记更糟（删用户级联也删不掉假行）。
    - 来源 × 结果组合不合法时跳过并告警（库层 CHECK 是兜底，这里先挡明显写错的调用方）；
      合法组合见 `_VALID_SOURCE_RESULTS`。
    - 日志只带工具名、来源、结果与标识，绝不带入参值。
    """
    if user_id is None:
        logger.debug("无登录身份，工具调用不落审计 (tool=%s, source=%s)", tool_name, approval_source)
        return
    if approval_source not in APPROVAL_SOURCES or result_status not in RESULT_STATUSES:
        logger.warning(
            "工具审计的来源/结果不在允许集合内，跳过落库 (tool=%s, source=%s, result=%s)",
            tool_name,
            approval_source,
            result_status,
        )
        return
    if (approval_source, result_status) not in _VALID_SOURCE_RESULTS:
        logger.warning(
            "工具审计的来源×结果组合不合法，跳过落库 (tool=%s, source=%s, result=%s)",
            tool_name,
            approval_source,
            result_status,
        )
        return

    factory = session_factory if session_factory is not None else async_session_maker
    try:
        args_hash, arg_keys = summarize_tool_args(args)
        async with factory() as session:
            session.add(
                ToolAudit(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    tool_name=tool_name,
                    risk_level=risk_level,
                    approval_source=approval_source,
                    args_hash=args_hash,
                    arg_keys=arg_keys,
                    result_status=result_status,
                    duration_ms=max(0, int(duration_ms)) if duration_ms is not None else None,
                )
            )
            await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - best-effort 契约：见 docstring，落库失败不影响执行
        logger.exception(
            "工具审计落库失败，本次调用不受影响 (user_id=%s, tool=%s, source=%s, result=%s)",
            user_id,
            tool_name,
            approval_source,
            result_status,
        )


async def record_scoped_tool_audit(
    *,
    tool_name: str,
    risk_level: str | None = None,
    approval_source: str,
    args: Any = None,  # noqa: ANN401
    result_status: str,
    duration_ms: int | None = None,
    session_factory=None,  # noqa: ANN001
) -> None:
    """按当前上下文作用域落一行审计：身份解析收敛在 `resolve_audit_identity` 一处。

    runtime 的闸门与执行包装点没有显式 user 参数，只能从 ContextVar 作用域取
    （聊天流每轮注入的审计作用域优先，其次沙箱作用域、缓存作用域）；解析不到身份时
    `record_tool_audit` 按无用户口径直接跳过。
    """
    user_id, conversation_id = resolve_audit_identity()
    await record_tool_audit(
        user_id,
        conversation_id,
        tool_name,
        risk_level=risk_level,
        approval_source=approval_source,
        args=args,
        result_status=result_status,
        duration_ms=duration_ms,
        session_factory=session_factory,
    )
