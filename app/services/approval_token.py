"""审批回执的签名：证明「这一组待批工具调用是本服务端发出去的」。

服务端无状态、SSE 单向，审批只能靠客户端回放：下发 `approval_required`，客户端决定后
带着同一个 `tool_call_id` 续跑。问题在于**回放的内容完全由客户端决定**——`POST /api/chat`
带上一条自己编的 assistant 消息（含 `tool_calls`）+ `approvals{id: true}`，闸门看到
`ctx.tool_call_approved is True` 就直接放行，`permissions` 与「每次询问」的选择完全不参与判定。
UI 上的确认框因此只是「客户端自证」：改过的客户端或页面里的 XSS 可以静默执行
`sandbox_reset`、MCP 工具、任何 `DANGEROUS` 调用。

所以下发审批请求时附一枚 HMAC 回执，覆盖 `user_id` 与本次待批的 id 集合；续跑必须带回
同一枚。伪造 id 集合算不出这个值；拿旧回执去批准新 id 也过不了（集合变了，MAC 就变了）。

为什么不用过期时间：id 由上游/模型侧生成，一次对话内唯一，旧回执只能重批它自己覆盖的
那几条调用，重批是幂等的。加时间窗只会制造「挂着审批卡去吃个饭，回来就失败」。
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Iterable

from app.config import settings

#: 回执版本前缀：将来换算法时靠它区分，而不是让旧回执在无提示的情况下验签失败。
_TOKEN_VERSION = "v1"


def _message(user_id: uuid.UUID | str, tool_call_ids: Iterable[str]) -> bytes:
    """MAC 的输入：版本 + 用户 + 排序后的 id 集合。

    必须排序：`approvals` 是 dict，客户端的键顺序不该影响验签结果。
    """
    joined = ",".join(sorted(str(call_id) for call_id in tool_call_ids))
    return f"{_TOKEN_VERSION}:{user_id}:{joined}".encode()


def _mac(user_id: uuid.UUID | str, tool_call_ids: Iterable[str]) -> str:
    return hmac.new(
        settings.auth_secret.encode(),
        _message(user_id, tool_call_ids),
        hashlib.sha256,
    ).hexdigest()


def sign_approvals(user_id: uuid.UUID | str, tool_call_ids: Iterable[str]) -> str:
    """给一组待批调用签发回执（放进 `approval_required` 事件）。"""
    ids = list(tool_call_ids)
    return f"{_TOKEN_VERSION}.{_mac(user_id, ids)}"


def verify_approvals(user_id: uuid.UUID | str, tool_call_ids: Iterable[str], token: str | None) -> bool:
    """校验续跑带回的回执；`None`/空/版本不符一律失败（失败关闭，不放行）。"""
    if not token:
        return False
    version, _, signature = token.partition(".")
    if version != _TOKEN_VERSION or not signature:
        return False
    return hmac.compare_digest(signature, _mac(user_id, tool_call_ids))
