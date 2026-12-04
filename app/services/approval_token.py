"""审批回执的签名：证明「这一组待批工具调用（连同入参）是本服务端发出去的」。

服务端无状态、SSE 单向，审批只能靠客户端回放：下发 `approval_required`，客户端决定后
带着同一个 `tool_call_id` 续跑。问题在于**回放的内容完全由客户端决定**——`POST /api/chat`
带上一条自己编的 assistant 消息（含 `tool_calls`）+ `approvals{id: true}`，闸门看到
`ctx.tool_call_approved is True` 就无条件放行。

回执要签的东西决定了它能挡什么：

- 只签 id 集合（本模块此前的做法）挡的是「凭空编一个 id」。它挡不住更省事的那条路——
  拿一条**真实**批准过的 id，把历史里那条调用的 `tool_name` 和 `args` 换掉再续跑：
  签名没变、id 没变，执行的是另一个工具、另一份入参。
- 所以签的是 `(id, 工具名, 规范化入参)` 三元组。入参必须签，且**不能只签摘要之外的
  摘要之摘要**：审批卡上给用户看的就是这些字段，签它们才能兑现「用户看到什么就执行什么」。

入参先规范化（`canonical_args`）再进 MAC：客户端回放的是 JSON 文本，`{"a":1}` 与
`{"a": 1}` 是同一个调用，不该因此判成伪造。规范化用 `sort_keys` + 紧凑分隔符，只有一种写法。

**这层挡不住本机客户端被攻陷**：`permissions` 同样是客户端在请求体里声明的
（`app/runtime/permissions.py:resolve_granted_permissions`），一个改过的客户端直接声明全部
权限就够了，根本不需要伪造审批。所以本模块的定位是「让审批卡确实对应那一次调用」——
防模型被诱导、防历史被篡改，不防本机 XSS。真正的安全边界仍是工具自己的输入校验。

为什么不用过期时间：id 由上游/模型侧生成，一次对话内唯一，旧回执只能重批它自己覆盖的
那几条调用，重批是幂等的。加时间窗只会制造「挂着审批卡去吃个饭，回来就失败」。
（代价是没有单次使用语义：同一份回执可以续跑两次。当前实现里两次续跑本来就是两次独立
请求，靠 `all_deferred_ids` 在有结果后不再要求审批来收敛，不靠回执。）
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Iterable
from typing import Any

from app.config import settings

#: 回执版本前缀：将来换算法时靠它区分，而不是让旧回执在无提示的情况下验签失败。
#: `v2` 起 MAC 输入含工具名与入参；`v1`（只含 id 集合）签出的回执一律失效，见下方 `_message`。
_TOKEN_VERSION = "v2"

#: 一次待批调用的签名对象：`(tool_call_id, 工具名, 入参)`。入参可以是解析后的对象，也可以是
#: 客户端回放的 JSON 文本——两种都先过 `canonical_args`。
CallClaim = tuple[str, str, Any]


def canonical_args(args: Any) -> str:  # noqa: ANN401 - 入参形状由模型决定，只能在运行时判断
    """把工具入参压成唯一写法，供 MAC 比较。

    两端来源不同：签发时是 `ToolCallPart.args`（模型生成的对象），校验时是客户端回放的
    JSON 文本再解析出来的对象。同一个调用必须算出同一个字符串，否则合法续跑也会被判伪造。
    """
    if isinstance(args, bytes | bytearray):
        return json.dumps(args.decode("utf-8", "replace"), ensure_ascii=False, separators=(",", ":"))
    if isinstance(args, str):
        # 客户端回放的是 JSON 文本；能解析就先解析，`{"a":1}` 与 `{"a": 1}` 是同一个调用。
        try:
            args = json.loads(args)
        except ValueError:
            # 不是 JSON（历史里可能存过裸字符串）：按原字符串签，仍然是确定的。
            return json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        # 不可序列化（模型偶尔给出奇怪对象）：退化成 repr，先保证确定性，不让签发直接失败。
        return repr(args)


def _message(user_id: uuid.UUID | str, claims: Iterable[CallClaim]) -> bytes:
    """MAC 的输入：版本 + 用户 + 排序后的 `[id, 工具名, 规范化入参]` 列表。

    排序是为了让 `approvals` 的键顺序不影响验签；整体再 `json.dumps`（`sort_keys`、紧凑
    分隔符）是为了让字段边界明确——逗号拼接会让 `{"a,b"}` 与 `{"a","b"}` 算出同一串字节。
    """
    ordered = sorted((str(call_id), str(tool_name), canonical_args(args)) for call_id, tool_name, args in claims)
    payload = {
        "v": _TOKEN_VERSION,
        "u": str(user_id),
        "calls": [[call_id, tool_name, canonical] for call_id, tool_name, canonical in ordered],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _mac(user_id: uuid.UUID | str, claims: Iterable[CallClaim]) -> str:
    return hmac.new(
        settings.auth_secret.encode(),
        _message(user_id, claims),
        hashlib.sha256,
    ).hexdigest()


def sign_approvals(user_id: uuid.UUID | str, claims: Iterable[CallClaim]) -> str:
    """给一组待批调用签发回执（放进 `approval_required` 事件）。"""
    return f"{_TOKEN_VERSION}.{_mac(user_id, list(claims))}"


def verify_approvals(user_id: uuid.UUID | str, claims: Iterable[CallClaim], token: str | None) -> bool:
    """校验续跑带回的回执；`None`/空/版本不符/内容不符一律失败（失败关闭，不放行）。"""
    if not token:
        return False
    version, _, signature = token.partition(".")
    if version != _TOKEN_VERSION or not signature:
        return False
    return hmac.compare_digest(signature, _mac(user_id, list(claims)))
