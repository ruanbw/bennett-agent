"""服务端历史重建（灰度，`CHAT_SERVER_HISTORY_ENABLED`，默认关）：从 sync 副本的 `message` 行
按 `(conversation_id, seq)` 重建 `ChatMessage` 列表，复用既有 `convert_chat_history`。

方案骨架见 `docs/design/architecture-review-2026-12.md` §4.3：`session_id` 即 conversation id，
按 seq 重建即可；前置条件是 local-first 的未同步尾部——客户端带 `sync_head`，相等才用服务端
副本，不等退回回放。本模块只落地「重建路径」这一跳，不动 sync 的写路径与发号。

判定顺序（`load_server_history`，逐条短路，任一不成立都返回 `None` 回落回放）：

1. 开关关、`sync_head` 缺失、没有登录身份或没有 `session_id`：不查库。
2. **用户级** head 不等：`sync_head` 的定义与 sync pull 的游标数字部分同源——它是
   `sync_counter.version`（`sync_service._head_version`），每用户一行、跨该用户全部会话，
   不是会话级水位。会话内的 `seq_counter` 只是发号计数、客户端无从知晓它与服务端是否一致，
   拿它当判据既对不齐 pull 的水位、也证明不了「客户端已拉到服务端的一切」。用户级相等保证
   客户端已经消费了服务端产生过的全部行（包括本会话），服务端副本才不缺任何已拉取的行；
   别的设备只要动过任何会话，head 就前进、这里自动回落——保守的方向正是我们要的。
3. 会话在服务端不存在、或不归当前用户、或是墓碑：回落。归属用 `(id, user_id)` 双查，
   与 pull 的归属过滤同一口径；别人的 id 与「不存在」不作区分，不向调用方泄漏存在性。
4. 副本形状无法无歧义地适配成回放等价的 `ChatMessage` 列表（见 `adapt_sync_rows` 的回落清单）：
   整批回落，绝不半用一份不一致的历史。

`sync_head` 是客户端可填的整数游标：它的唯一作用是触发上面的路径选择。填错只会让 head
不等而回落回放，不构成越权面——真正的归属判定永远是第 3 步的服务端双查，消息行查询也
额外带 `user_id` 过滤（复合外键之外再查一层，与 pull 同口径）。

未同步尾部怎么处理（local-first 的关键一环）：本轮的新提示词在发送瞬间只存在于客户端
（`createPendingExchange` 本地落库、sync push 是事后触发），服务端副本里还没有它。所以
普通（非续跑）请求若服务端副本以 assistant 结尾，重建只用请求体**末一条** user 消息补上
当前提示词，但请求体除末条外的前缀必须与重建后的形状逐字一致（长度与全字段相等）：
`saveFinal` 的 push 有防抖，上一轮（如 U2/A2）可能已落本地却未同步，只补末条会把它们
静默丢掉，前缀对不上就整批回落。若副本已以相同的 user 消息结尾（提示词已同步过、例如
发送失败后重试），同样要求请求体整段与副本一致才直接用副本、不重复追加；两者都对不上
（副本尾部是另一条 user）说明两边已经分叉，整批回落。审批续跑则要求副本末行正是那条
待审批的 assistant 行，用它 `payload.approval.toolCalls` 合成与客户端回放逐字同形的末条
消息（原正文按回放口径丢弃）。

一期范围（诚实收窄，不是最终形态）：

- 窗口先对适配后的行按前端 `slice(-limit)` 取最近 30 条（`SERVER_HISTORY_WINDOW`，与前端
  `HISTORY_LIMIT` 同值）再 `_shape`，与 `loadContextMessages` 的 `slice → shape` 同序；
  若反过来先 shape 再切窗，窗口内的空白 user / 相邻同角色被整理掉后不足 30 条，会往回
  多补 1–2 条旧行。全量重建 + 服务端窗口管理是二期的事。
- 不复制前端的字符裁剪（单条截断 / 总量丢最旧 / 附件预算裁剪）：适配中超出 `ChatMessage`
  自身字段上限的行直接整批回落回放，让既有裁剪路径继续兜底。重建结果按 `chat_history_chars`
  的同一口径（`content` + `thinking` + 工具调用三字段）超过 `MAX_HISTORY_CHARS` 时也整批
  回落：客户端回放已被前端裁剪到 380k 以内、能过入口校验，不能把一份合法回放替换成
  超限的副本、让 `stream_chat_events` 入口报非回落的 StreamError。最终历史入口按同口径
  的复查（与来源无关）仍是最后一道。
- 附件引用总数超过 `attachment_max_per_request` 时整批回落（前端回放有自己的预算裁剪，
  比在服务端复刻一份「丢旧附件」逻辑更安全）。
"""

import logging
import re
import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from app.config import settings
from app.db import Conversation, Message, async_session_maker
from app.schemas.chat import MAX_HISTORY_CHARS, AttachmentRef, ChatMessage, ReplayedToolCall
from app.services.chat_history import chat_history_chars
from app.services.sync_service import _head_version

logger = logging.getLogger(__name__)

#: 重建窗口的行数，与前端 `HISTORY_LIMIT`（`client-frontend/src/lib/constants.ts`）同值：
#: 客户端回放本来就只取最近 30 条记录，服务端副本若取全量，同一会话在两种来源下会给模型
#: 完全不同的上下文（尤其长会话会直接撞 `MAX_HISTORY_CHARS` 被拒）。窗口必须先切再整理
#: 形状（同前端 `slice(-limit)` → `shapeContextMessages`）：反过来先 shape 时，窗口里的
#: 空白 user / 相邻同角色会先被丢掉／合并，条数不足 30，切窗就会多补 1–2 条旧行。
#: 多取 2 行是给续跑先剔掉末行待审批 assistant 后仍能切满 30 行留的余量。
SERVER_HISTORY_WINDOW = 30
_FETCH_ROWS = SERVER_HISTORY_WINDOW + 2

#: 正文结尾系统提示块的形状，与前端 `message-copy.ts` 的读取端同一枚正则：
#: `\n\n> ⚠️ **标签**: 细节` 或 `\n\n> ⚠️ **标签**`（一段 = 一行）。服务端副本存的是本地
#: 落库的原文（含追加给用户看的失败提示），回放时客户端会把它剥掉——重建必须剥同样的部分，
#: 否则模型会看到「上一轮的我」用人类口吻写的一句告警。
_TRAILING_NOTICE_RE = re.compile(r"\n\n> ⚠️ \*\*[^*\n]+\*\*(?:: [^\n]*)?$")


def _strip_notices(text: str) -> str:
    out = text
    while True:
        stripped = _TRAILING_NOTICE_RE.sub("", out)
        if stripped == out:
            return out
        out = stripped


def _render_clarification(raw: Any) -> str | None:
    """把 payload 的 clarification 渲染成回放文本，与前端 `renderClarification` 逐字一致。

    字段缺失/类型不对按前端 `sanitizeMessagePayload` 的口径整块丢弃（返回 None），
    随后走空助手占位文本——不是回落整批，因为前端在拉取时也只是丢这个字段。
    """
    if not isinstance(raw, dict):
        return None
    question = raw.get("question")
    options = raw.get("options")
    if not isinstance(question, str) or not isinstance(options, list):
        return None
    if not all(isinstance(option, str) for option in options):
        return None
    lines = [question]
    if options:
        lines.append("")
        lines.append("可选项：")
        for index, option in enumerate(options):
            lines.append(f"{index + 1}. {option}")
    lines.append("")
    lines.append("（用户下一条消息是对该问题的回答。）")
    return "\n".join(lines)


def _approval_tool_calls(payload: dict[str, Any]) -> list[ReplayedToolCall] | None:
    """副本末行的 `payload.approval.toolCalls` → 续跑末条消息的工具调用（线上 snake_case 形状）。

    与前端 `sanitizeApproval` 同一严格度：任一条缺 `toolCallId`/`toolName`/`argsText` 就整块
    不可用（返回 None 回落）——少一条调用的审批框比没有审批框更危险，这条纪律不能在服务端
    变宽松。调用的参数文本原样透传，审批回执验签的对象就是它。
    """
    approval = payload.get("approval")
    if not isinstance(approval, dict):
        return None
    calls = approval.get("toolCalls")
    if not isinstance(calls, list) or not calls:
        return None
    mapped: list[ReplayedToolCall] = []
    seen: set[str] = set()
    for item in calls:
        if not isinstance(item, dict):
            return None
        call_id = item.get("toolCallId")
        tool_name = item.get("toolName")
        args_text = item.get("argsText")
        if not isinstance(call_id, str) or not call_id or not isinstance(tool_name, str) or not tool_name:
            return None
        if not isinstance(args_text, str):
            return None
        if call_id in seen:
            return None
        seen.add(call_id)
        try:
            mapped.append(ReplayedToolCall(tool_call_id=call_id, tool_name=tool_name, args=args_text))
        except ValidationError:
            return None
    return mapped


def _adapt_attachments(raw: Any, *, role: str) -> list[AttachmentRef] | None:
    """payload 的附件引用 → `AttachmentRef` 列表（只取 id，其余元数据以服务端附件行为准）。

    与前端 `sanitizeAttachments` 同口径：数组逐项保留能安全作请求 id 的条目（UUID 形状），
    其余跳过；整个字段不是数组则是形状损坏，返回 None 整批回落。
    """
    if raw is None:
        return []
    if role != "user":
        # assistant 行上的 attachments 残留按前端 `toReplayable` 的口径直接忽略、不回放。
        return []
    if not isinstance(raw, list):
        return None
    refs: list[AttachmentRef] = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        ref_id = item.get("id")
        if not isinstance(ref_id, str):
            continue
        try:
            parsed = uuid.UUID(ref_id)
        except ValueError:
            continue
        refs.append(AttachmentRef(id=parsed))
    return refs


def _empty_assistant_text(payload: dict[str, Any]) -> str:
    """空正文 assistant 的占位文本，与前端 `renderEmptyAssistant` 的优先序逐字一致。"""
    approval = payload.get("approval")
    if isinstance(approval, dict) and approval.get("toolCalls"):
        return "（本轮工具调用待审批，未执行）"
    if payload.get("stopped") is True:
        return "（本轮已停止，未产生回答）"
    if payload.get("error"):
        return "（本轮请求失败，未产生回答）"
    if payload.get("toolCalls"):
        return "（本轮只执行了工具调用，未产生正文回答）"
    return "（本轮未产生回答）"


def _adapt_row(role: Any, payload: Any) -> ChatMessage | None:
    """一行 sync 副本 → 回放等价的 `ChatMessage`；形状对不上回放语义返回 None（整批回落）。

    镜像前端 `toReplayable` 的三条刻意取舍，逐条写明免得将来有人「顺手对齐」成不一致：

    - **不带 thinking**：思考链只用于展示，回放从不发送（长度不可控，超限会永久卡住重试）；
    - **不带已执行工具轨迹**（`payload.toolCalls`）：那是给界面看的执行记录，回放不发，
      发了会变成「有调用、无结果」的悬空调用，正是审批判定要避开的形状。只有续跑末条的
      待审批调用例外，它走 `approval.toolCalls` 合成（见 `_approval_tool_calls`）；
    - assistant 正文先剥结尾系统提示，剥完为空才用澄清渲染/占位文本，保证交替形状不被
      空占位破坏（与前端同一理由）。
    """
    if role not in ("user", "assistant") or not isinstance(payload, dict):
        return None
    content = payload.get("content", "")
    if not isinstance(content, str):
        return None
    if role == "user":
        refs = _adapt_attachments(payload.get("attachments"), role=role)
        if refs is None:
            return None
        try:
            return ChatMessage(role="user", content=content, attachments=refs)
        except ValidationError:
            return None
    body = _strip_notices(content)
    if not body.strip():
        rendered = _render_clarification(payload.get("clarification"))
        body = rendered if rendered is not None else _empty_assistant_text(payload)
    try:
        return ChatMessage(role="assistant", content=body)
    except ValidationError:
        return None


def _join_contents(left: str, right: str) -> str:
    """同角色相邻合并时的正文拼接，与前端 `joinContents` 同口径（两侧 trim、中间空行）。"""
    a = left.strip()
    b = right.strip()
    if not a:
        return b
    if not b:
        return a
    return f"{a}\n\n{b}"


def _shape(messages: list[ChatMessage]) -> list[ChatMessage]:
    """把适配后的序列整理成与前端 `shapeContextMessages` 同形的列表。

    丢空白 user（附件-only 的保留）、合并相邻同角色（正文合并、附件与工具调用拼接，
    与前端「合并本身不吞数据」同一纪律）、丢开头的非 user。末条形态不在这里处理：
    普通请求与续跑的末条规则不同，由 `adapt_sync_rows` 按模式收尾。
    """
    out: list[ChatMessage] = []
    for message in messages:
        if message.role == "user" and not message.content.strip() and not message.attachments:
            continue
        last = out[-1] if out else None
        if last is not None and last.role == message.role:
            merged = last.model_copy(
                update={
                    "content": _join_contents(last.content, message.content),
                    "tool_calls": [*last.tool_calls, *message.tool_calls],
                    "attachments": [*last.attachments, *message.attachments],
                }
            )
            out[-1] = merged
            continue
        out.append(message)
    while out and out[0].role != "user":
        out.pop(0)
    return out


def _window(messages: list[ChatMessage]) -> list[ChatMessage]:
    """在 `_shape` 之前按前端 `slice(-limit)` 的次序取最近 `SERVER_HISTORY_WINDOW` 条。"""
    windowed = messages[-SERVER_HISTORY_WINDOW:]
    while windowed and windowed[0].role != "user":
        windowed = windowed[1:]
    return windowed


def _same_user_tail(server_tail: ChatMessage, request_tail: ChatMessage) -> bool:
    """副本末条 user 与请求体末条 user 是否同一条提示词（正文 + 附件 id 序列一致）。"""
    return (
        server_tail.role == "user"
        and server_tail.content == request_tail.content
        and [ref.id for ref in server_tail.attachments] == [ref.id for ref in request_tail.attachments]
    )


def adapt_sync_rows(
    rows: Sequence[Any],
    *,
    request_messages: Sequence[ChatMessage],
    approvals: dict[str, bool] | None,
) -> list[ChatMessage] | None:
    """sync 行（调用方已按 `seq` 升序传入；seq 空洞——墓碑删除过的中间行、块发号留下的
    空号——按升序自然跳过，不补位）→ 回放等价的 `ChatMessage` 列表；任一行形状不可适配、
    或尾部规则对不上时返回 `None`，由调用方整批回落到客户端回放。

    纯函数（不碰库）：DB 取行在 `load_server_history`，这里只做 payload ↔ ChatMessage 的
    形状适配与末条收尾，所以等价性可以逐项单测锁定。`request_messages` 只在普通模式下
    用到（未同步尾部的当前提示词，其前缀还须与副本重建的形状逐字一致）；续跑模式下完全
    不用它定历史，末条调用以副本 `approval.toolCalls` 为准、并要求与 `approvals` 的键集合
    完全一致。
    """
    resuming = bool(approvals)
    base_rows: Sequence[Any] = rows
    synthetic: ChatMessage | None = None

    if resuming:
        if not rows:
            return None
        last_row = rows[-1]
        if getattr(last_row, "role", None) != "assistant":
            return None
        last_payload = getattr(last_row, "payload", None)
        if not isinstance(last_payload, dict):
            return None
        calls = _approval_tool_calls(last_payload)
        if calls is None or {call.tool_call_id for call in calls} != set(approvals or {}):
            return None
        # 续跑的末条按回放口径合成：正文恒为空串，只带工具调用（原 assistant 行的正文
        # 与已执行轨迹不进续跑历史，否则悬空判定与回执验签的对象都会变样）。
        synthetic = ChatMessage(role="assistant", content="", tool_calls=calls)
        base_rows = rows[:-1]

    adapted: list[ChatMessage] = []
    for row in base_rows:
        message = _adapt_row(getattr(row, "role", None), getattr(row, "payload", None))
        if message is None:
            return None
        adapted.append(message)

    # 先切窗再整理形状（同前端 slice(-limit) → shapeContextMessages 的先后）：若先 _shape
    # 再 _window，窗口里的相邻同角色被合并后条数不足 30，窗口会往回多补旧行。
    adapted = _window(adapted)
    shaped = _shape(adapted)

    if resuming:
        if synthetic is None:  # 上面已保证续跑分支必赋值，这里是防御同形返回
            return None
        if shaped and shaped[-1].role == "assistant":
            # 副本在待审批行之前还有一条 assistant（占位行被同步过的异常形状）：
            # 合成条会与它相邻同角色，回落回放而不是发一份必然非法的历史。
            return None
        result = [*shaped, synthetic]
        # 合成条缺失或开头被丢成非 user 开头都意味着形状已坏，回落比硬发更安全。
        if not result or result[-1] is not synthetic and result[-1] != synthetic:
            return None
        if result[0].role != "user":
            return None
    else:
        if not request_messages or request_messages[-1].role != "user":
            return None
        tail = request_messages[-1]
        if shaped and shaped[-1].role == "assistant":
            # 常见路径：当前提示词尚未同步（本地尾部），只借请求体末条补它，
            # 历史前缀（占请求体绝大部分的那段）以服务端副本为准。前缀必须与
            # 重建形状逐字一致，才证明两边只差这一条：saveFinal 的 push 有防抖，
            # 上一轮（如 U2/A2）可能已落本地却未同步，只补末条会静默丢掉整轮。
            if list(request_messages[:-1]) != shaped:
                return None
            shaped = [*shaped, tail.model_copy(deep=True)]
        elif shaped and _same_user_tail(shaped[-1], tail):
            # 提示词已在副本里（同步后重试等），副本即完整——同样要求请求体整段
            # 与副本一致，不只比末条。
            if list(request_messages) != shaped:
                return None
        else:
            # 副本为空、或副本尾部 user 与请求末条不是同一条：两边已分叉，回落。
            return None
        result = shaped
        if not result or result[-1].role != "user":
            return None

    total_refs = sum(len(message.attachments) for message in result)
    if total_refs > settings.attachment_max_per_request:
        return None
    # 客户端回放已被前端裁剪到 380k 以内、能过入口校验：未裁剪的副本若按同一口径
    # 超过 MAX_HISTORY_CHARS，整批回落，不能把一份合法回放换成被入口拒掉的超限历史。
    if chat_history_chars(result) > MAX_HISTORY_CHARS:
        return None
    return result


async def load_server_history(
    *,
    user_id: uuid.UUID | None,
    session_id: str | None,
    sync_head: int | None,
    request_messages: Sequence[ChatMessage],
    approvals: dict[str, bool] | None,
    session_factory: Any = None,  # noqa: ANN401 - async_session_maker 或其替身
) -> list[ChatMessage] | None:
    """判定能否用服务端副本重建历史；能则返回重建列表，不能返回 `None`（调用方回落回放）。

    判定顺序见模块 docstring。查库异常不吞：由调用方决定回落还是一起失败
    （回落路径本身也要读附件元数据，库不可用时硬报错与回落同样失败）。
    """
    if not settings.chat_server_history_enabled:
        return None
    if sync_head is None or user_id is None or not session_id:
        return None

    factory = session_factory if session_factory is not None else async_session_maker
    async with factory() as session:
        # 用户级 head 与 pull 游标同源（`_head_version` 即 `sync_counter.version`）；
        # 不等意味着客户端没拉全服务端的行（或填了错游标），副本可能缺行，回落。
        if await _head_version(session, user_id) != sync_head:
            return None

        owned = await session.scalar(
            select(Conversation.id).where(
                Conversation.id == session_id,
                Conversation.user_id == user_id,
                Conversation.deleted.is_(False),
            )
        )
        if owned is None:
            return None

        # 取最近的窗口行再反成升序：全量取 5000 行对每轮对话都是浪费，
        # 而结果最终只用最近 `SERVER_HISTORY_WINDOW` 条（见模块 docstring）。
        recent = list(
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == session_id, Message.user_id == user_id)
                    .order_by(Message.seq.desc())
                    .limit(_FETCH_ROWS)
                )
            )
            .scalars()
            .all()
        )
    recent.reverse()
    return adapt_sync_rows(recent, request_messages=request_messages, approvals=approvals)
