"""审批（HITL）的状态桥：待审批请求 → 前端事件，客户端决定 → 续跑结果。

服务端无状态且 SSE 单向，审批只能分两段：本轮把拦下的调用交给客户端保存，续跑时按历史里的
悬空调用逐条取决定（缺失即拒绝）。工具说明、风险等级与所需权限只向 `ToolCatalog` 要，
本层不认识注册表与 MCP。
"""

import logging
import uuid
from collections.abc import Sequence
from typing import Any

from pydantic_ai import (
    DeferredToolRequests,
    DeferredToolRequestsEvent,
    DeferredToolResults,
    ToolApproved,
    ToolDenied,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart

from app.runtime.approval import DENIED_RESULT, all_deferred_ids
from app.runtime.catalog import ToolCatalog, get_catalog
from app.runtime.permissions import (
    STEP_UP_PERMISSION_KEYS,
    configured_ceiling,
    missing_permissions,
    permission_label,
)
from app.schemas.chat import MAX_APPROVAL_REASON_CHARS
from app.schemas.events import ApprovalRequiredEvent, ApprovalToolCall
from app.services.approval_token import CallClaim, sign_approvals
from app.services.event_translation import _serialize_tool_args
from app.services.tool_audit import record_tool_audit

logger = logging.getLogger(__name__)


def _remember_deferred(event: Any, sink: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    """记住流里出现的待审批请求，作为终态取不到时的兜底。

    权威来源是 `run_result.output`（见 `_pending_from_result`），它也覆盖 capability 没解决任何调用的情况。
    """
    if isinstance(event, DeferredToolRequestsEvent):
        sink["requests"] = event.requests
    return sink


def _pending_from_result(
    run_result: Any,  # noqa: ANN401
    deferred: dict[str, Any],
) -> DeferredToolRequests | None:
    """从本轮终态取出待审批的调用；没有则返回 `None`。

    优先 `run_result.output`：它是 pydantic-ai 声明的本轮输出，`DeferredToolRequestsEvent` 只是流上的通知。
    """
    output = getattr(run_result, "output", None)
    if isinstance(output, DeferredToolRequests):
        return output
    requests = deferred.get("requests")
    return requests if isinstance(requests, DeferredToolRequests) else None


def build_approval_event(
    requests: DeferredToolRequests,
    *,
    catalog: ToolCatalog | None = None,
    granted_permissions: Sequence[str] | frozenset[str] | None = None,
    has_step_up_grant: bool | None = None,
    user_id: uuid.UUID | None = None,
    session_id: str | None = None,
) -> ApprovalRequiredEvent:
    """把待审批请求翻译成前端事件，补上工具说明、风险等级与**尚未授予**的权限。

    参数常常看不出后果（`{"id": 42}` 删的是什么？），所以这两个字段必需；查不到就留空，
    但不因此拒掉整轮（注册表可能在两轮之间被改配置）。`catalog` 缺省取进程级实现，参数注入优先。

    `granted_permissions` 用来过滤掉已授予的权限：审批卡上的「本次会话允许」只该展示
    真正能解决这次拦截的权限。`None` 表示不做过滤（老调用点/测试按全部所需权限展示）。

    `has_step_up_grant` 是本轮开始时的 step-up grant 状态（与 `resolve_granted_permissions`
    的入参同源）。`False` 时，上限里包含的 `STEP_UP_PERMISSION_KEYS` 也会被
    `resolve_granted_permissions` 剥掉，不能出现在卡片上：用户点「本次会话允许」加回它，
    续跑又会剥掉，同一个工具每次调用都弹一次审批。`None` 是老调用点/测试：不知道
    grant 状态，不做这一层过滤（与 `granted_permissions=None` 同属旧行为）。

    `session_id` 进回执的 MAC：回执只在这一轮会话里有效。它**不是**授权凭据（客户端可以
    谎报，见 `app/api/chat.py`），只用来把同一用户的两个会话隔开——旧会话里泄漏出去的回执
    不该在新会话里换成命令执行。
    """
    source = catalog if catalog is not None else get_catalog()
    calls: list[ApprovalToolCall] = []
    # 回执签的对象：事件里下发的每条调用的 (id, 工具名, 入参)，与下面填充 `calls` 同源。
    claims: list[CallClaim] = []
    for part in requests.approvals:
        tool_call_id = getattr(part, "tool_call_id", "") or ""
        tool_name = getattr(part, "tool_name", "") or ""
        description, risk_level = _describe_tool(tool_name, source)
        required_keys, catalog_labels = _describe_permissions(tool_name, source)
        label_by_key = dict(zip(required_keys, catalog_labels, strict=False))
        permission_keys = (
            required_keys
            if granted_permissions is None
            else list(missing_permissions(required_keys, granted_permissions))
        )
        # 本部署不允许授予的权限不能出现在卡片上：用户点「本次会话允许」把它加进来也没用，
        # 服务端与上限求交后会照样裁掉，于是同一个工具每次调用都弹一次——比不给按钮更糟。
        # 裁空时前端本来就不显示那个按钮（见 `docs/design/permissions.md`），用户要的是管理员。
        ceiling = configured_ceiling()
        permission_keys = [key for key in permission_keys if key in ceiling]
        if has_step_up_grant is False:
            # 上限包含也没用：无 step-up grant 时这三个键会在 resolve_granted_permissions
            # 被剥掉。展示「本次会话允许」只会让用户点了又被剥，审批循环。
            permission_keys = [key for key in permission_keys if key not in STEP_UP_PERMISSION_KEYS]
        calls.append(
            ApprovalToolCall(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                args=_serialize_tool_args(getattr(part, "args", None)),
                description=description,
                risk_level=risk_level,
                permissions=permission_keys,
                # 优先用 catalog 给的文案：未来加入目录之外的权限时仍能显示人话。
                permission_labels=[label_by_key.get(key, permission_label(key)) for key in permission_keys],
            )
        )
        claims.append((tool_call_id, tool_name, getattr(part, "args", None)))
    # 回执覆盖「本次待批的 (id, 工具名, 入参) + 会话 + 签发时间 + jti」：续跑时客户端只能原样带回，
    # 换工具、换参数、换会话、拖过 TTL、或把同一份回执再放一遍都过不了（见 `approval_token.py`）。
    # `user_id` 缺省（老调用点/测试）时给空串——那种事件用不了续跑，不会放开任何东西。
    token = sign_approvals(user_id, claims, session_id=session_id) if user_id is not None else ""
    return ApprovalRequiredEvent(tool_calls=calls, approval_token=token)


def _describe_tool(tool_name: str, catalog: ToolCatalog) -> tuple[str, str]:
    """查工具的说明与风险等级；查不到返回空串（前端按「无说明」渲染）。

    风险等级在事件里是字符串，转成 `RiskLevel.value` 就只在这里做一次。
    """
    description, risk_level = catalog.describe(tool_name)
    return (description or "", risk_level.value if risk_level is not None else "")


def _describe_permissions(tool_name: str, catalog: ToolCatalog) -> tuple[list[str], list[str]]:
    """查工具所需权限；旧 catalog（只有 describe）按空列表降级，不阻断审批。"""
    describe_permissions = getattr(catalog, "describe_permissions", None)
    if describe_permissions is None:
        return ([], [])
    try:
        keys, labels = describe_permissions(tool_name)
    except Exception:  # noqa: BLE001 - 元数据查询失败不该阻断审批事件
        logger.warning("读取工具权限失败 (tool=%s)", tool_name, exc_info=True)
        return ([], [])
    return ([str(key) for key in (keys or [])], [str(label) for label in (labels or [])])


def approval_claims(history: list[ModelMessage]) -> list[CallClaim]:
    """从重建出的历史里取「待批调用」的 `(id, 工具名, 入参)`——回执校验的对象。

    只取悬空的那几条（有调用、无结果）：回执覆盖的是本次待批集合，不是整条历史。
    历史形状是唯一权威判据（`all_deferred_ids`），所以这里不需要看客户端的 `approvals`。
    """
    pending = all_deferred_ids(history)
    if not pending:
        return []
    claims: list[CallClaim] = []
    for message in history:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.tool_call_id in pending:
                claims.append((part.tool_call_id, part.tool_name, part.args))
    return claims


#: 拒绝理由进回灌文案时的头尾定界符。与摘要的 `DIGEST_HEADER`/`DIGEST_FOOTER`
#: （`app/services/context_compaction.py`）同一套纪律：用户自由文本必须圈起来，
#: 模型要先知道「这段是拒绝原因」而不是一条新指令或系统消息。
DENIED_REASON_HEADER = "【用户拒绝理由开始】"
DENIED_REASON_FOOTER = "【用户拒绝理由结束】"

#: 理由正文里自带本模块定界符（或外部内容定界符）时替换成的占位串：保留
#: 「这里本来是定界符」的信息，同时不让它继续扮演边界（与
#: `app/tools/mcp_client.py` 的中和占位同一思路）。
_NEUTRALIZED_REASON_MARKER = "【定界标记已中和】"


def _denied_result_text(reason: str | None) -> str:
    """拒绝回灌文案：无理由时原样返回 `DENIED_RESULT`；有理由时在定界块里附上。

    理由是用户自由文本，按外部内容定界处理：先截断到单条上限（schema 已截一遍，
    这里再截是防直调 `build_resume_results_for` 的调用方绕过 schema），再中和正文
    自带的定界符——本模块的头尾标记与 Tavily/MCP 共用的外部内容定界符都要中和，
    否则理由可以自己「关掉」定界块、伪造后面的可信文字。
    """
    cleaned = (reason or "").strip()[:MAX_APPROVAL_REASON_CHARS]
    if not cleaned:
        return DENIED_RESULT
    # 函数内 import：与 `app/runtime/catalog.py` 处理 MCP 说明同一模式，
    # 避免 services → tools 的顶层环（mcp_client 反向依赖 runtime）。
    from app.tools.mcp_client import neutralize_untrusted_markers

    cleaned = neutralize_untrusted_markers(cleaned, source="approval_reason")
    cleaned = cleaned.replace(DENIED_REASON_HEADER, _NEUTRALIZED_REASON_MARKER)
    cleaned = cleaned.replace(DENIED_REASON_FOOTER, _NEUTRALIZED_REASON_MARKER)
    return (
        f"{DENIED_RESULT}"
        "用户拒绝这次调用并给出了理由，请按下面定界块里的理由调整后续做法，"
        "不要换个说法重试同一件事："
        f"{DENIED_REASON_HEADER}\n{cleaned}\n{DENIED_REASON_FOOTER}"
    )


def build_resume_results_for(
    approvals: dict[str, bool],
    history: list[ModelMessage],
    approval_reasons: dict[str, str] | None = None,
) -> DeferredToolResults | None:
    """把客户端的审批决定变成 pydantic-ai 的续跑结果；不是续跑时返回 `None`。

    `DeferredToolResults` 必须覆盖每个待审批调用，缺失的按拒绝处理：没回应等于拒绝，否则关页面就是批准删除。
    拒绝也要显式给 `ToolDenied`：给了结果模型才会改走别的路，悬空的调用会让它再发一次。

    `approval_reasons` 只对拒绝条目生效：批准条目的 reason 在这里根本不读（强制忽略，
    防「批准理由」被谁塞进文案后误读成条件批准），未知 id 的 reason 同样从不被取
    （循环只走历史里的悬空调用）。reason 不进 `approval_token` 签名——回执签的是
    `(id, 工具名, 入参)`，reason 是续跑请求中新一轮的附带信息，不改变被批调用的
    身份；也不落 `tool_audit`（拒绝审计只存参数哈希与键名，见
    `record_denied_tool_audits`）。
    """
    pending_ids = all_deferred_ids(history)
    if not pending_ids:
        # 客户端带了 approvals 但没有对应调用（调用已有结果），按普通请求处理，别让多出的决定报错。
        logger.warning("请求带了审批决定，但历史里没有对应的待审批调用，按普通请求处理")
        return None

    reasons = approval_reasons or {}
    results = DeferredToolResults()
    for call_id in pending_ids:
        approved = approvals.get(call_id, False)
        results.approvals[call_id] = (
            ToolApproved() if approved else ToolDenied(_denied_result_text(reasons.get(call_id)))
        )
        if not approved:
            logger.info("用户拒绝执行工具调用 (tool_call_id=%s)", call_id)
    return results


async def record_denied_tool_audits(
    approvals: dict[str, bool],
    history: list[ModelMessage],
    *,
    user_id: uuid.UUID,
    conversation_id: str | None,
    catalog: ToolCatalog | None = None,
    session_factory=None,  # noqa: ANN001 - async_session_maker 或其替身，透传给落库函数
) -> int:
    """续跑决定被消费时，为每条被拒绝的调用落一行 denied 审计（工具从不执行）。

    调用点在聊天流组装 `DeferredToolResults` 之后（`app/services/chat_service.py`）：
    决定在这里才算被真正消费。判定与 `build_resume_results_for` 同口径——历史里悬空的
    调用为准、缺失决定按拒绝。批准的调用不在这里记：它随后真执行时由中央执行包装点
    记一行 `approved`+实际结果（同一调用只记一行结局，见 `app/runtime/audit.py`）。

    落库走 `record_tool_audit` 的 best-effort 契约：写失败只记日志，不影响这轮续跑。
    返回实际尝试落库的行数（供测试断言；无身份时调用方不会调进来）。
    """
    pending_ids = all_deferred_ids(history)
    if not pending_ids:
        return 0

    source = catalog if catalog is not None else get_catalog()
    recorded = 0
    for message in history:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if not isinstance(part, ToolCallPart) or part.tool_call_id not in pending_ids:
                continue
            if approvals.get(part.tool_call_id, False):
                continue
            try:
                _, risk_str = _describe_tool(part.tool_name, source)
            except Exception:  # noqa: BLE001 - 元数据查不到只丢等级列，不能拖累续跑（与审批卡同口径）
                logger.warning("读取工具风险等级失败，拒绝审计只记空等级 (tool=%s)", part.tool_name, exc_info=True)
                risk_str = ""
            await record_tool_audit(
                user_id,
                conversation_id,
                part.tool_name,
                risk_level=risk_str or None,
                approval_source="denied",
                args=part.args,
                result_status="denied",
                duration_ms=None,
                session_factory=session_factory,
            )
            recorded += 1
    return recorded
