"""客户端回放历史 → pydantic-ai 消息序列的转换与校验。

服务端无状态、历史每轮由客户端全量回放，所以这里是唯一能拦住非法序列的地方；
`InvalidChatHistory` 的文案会原样回给用户，不能与通用的 `ValidationError` 混为一类。
"""

import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelResponsePart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    UserContent,
    UserPromptPart,
)

from app.schemas.chat import ChatMessage
from app.services.attachments import KIND_IMAGE, ResolvedAttachment

logger = logging.getLogger(__name__)


class InvalidChatHistory(ValueError):
    """`convert_chat_history` 的校验失败。

    只有本异常的 message 可外泄：`ValidationError` 也是 `ValueError`，按后者分类会漏内部细节。
    """


def chat_history_chars(messages: list[ChatMessage]) -> int:
    """一份历史的总字符数，口径与入口的 `MAX_HISTORY_CHARS` 预算逐字一致。

    `content` + `thinking` + 每个工具调用的 `args`/`tool_call_id`/`tool_name` 全计入：
    只算正文时，填满 id 与工具名就能让真实 prompt 多出几十万字符而总预算不动
    （见 `app/schemas/chat.py:_check_history_budget` 的同一段注释）。两条历史来源
    （客户端回放与服务端重建）共用这一份口径、在同一个入口点判定。
    """
    return sum(
        len(message.content)
        + len(message.thinking or "")
        + sum(len(call.args) + len(call.tool_call_id) + len(call.tool_name) for call in message.tool_calls)
        for message in messages
    )


def convert_chat_history(
    messages: list[ChatMessage],
    *,
    resuming: bool = False,
    attachments: Mapping[uuid.UUID, ResolvedAttachment] | None = None,
) -> tuple[str | list[UserContent] | None, list[ModelMessage]]:
    """把前端历史转成 PydanticAI 的 (prompt, message_history)；校验失败抛 `InvalidChatHistory`（文案可外泄）。

    `prompt` 只在续跑时为 `None` 而非 `""`：空串会产出一条 content 为空的 user 消息，Anthropic 系直接 400。
    工具调用必须与正文同放一个 `ModelResponse`，拆成两条会被判序列非法。

    `attachments` 是本轮引用到的附件内容（服务层已按 `(id, user_id)` 校验并读出）。图片变成
    `BinaryContent`，文本按文件名包成文本块内联。**缺任何一条都报错**：静默丢掉附件会让
    用户以为图发上去了而模型根本没看到。
    """
    if not messages:
        raise InvalidChatHistory("消息列表不能为空")

    # 首条必须是 user：序列以 ModelRequest 开头且 request/response 交替；公开函数自己兜一道。
    if messages[0].role != "user":
        raise InvalidChatHistory("首条消息必须是 user 消息")

    # 严格交替：连续同角色在装配层会被合并/丢弃，模型看到的上下文与用户以为的不一致。
    for index in range(1, len(messages)):
        if messages[index].role == messages[index - 1].role:
            raise InvalidChatHistory(
                f"消息必须以 user 与 assistant 交替出现：第 {index} 条与第 {index + 1} 条都是 "
                f"{messages[index].role} 消息"
            )

    if resuming:
        # 续跑：末条是带工具调用的 assistant，没有新的用户提问；`None` 而非 `""` 见 docstring。
        current_prompt: str | list[UserContent] | None = None
        replay = messages
        last = messages[-1]
        if last.role != "assistant" or not last.tool_calls:
            raise InvalidChatHistory("续跑审批时最后一条必须是带工具调用的 assistant 消息")
    else:
        last_msg = messages[-1]
        if last_msg.role != "user" or (not last_msg.content.strip() and not last_msg.attachments):
            raise InvalidChatHistory("最后一条消息必须是内容非空的 user 消息")
        current_prompt = _user_content(last_msg, attachments)
        replay = messages[:-1]

    converted_history: list[ModelMessage] = []

    for msg in replay:
        if msg.role == "user":
            content = _user_content(msg, attachments)
            if content is not None:
                converted_history.append(ModelRequest(parts=[UserPromptPart(content=content)]))
        else:
            parts: list[ModelResponsePart] = []
            if msg.thinking:
                parts.append(ThinkingPart(content=msg.thinking))
            if msg.content:
                parts.append(TextPart(content=msg.content))
            # 入参解析失败时跳过这条调用而非整轮失败：历史由客户端回放，一条坏 JSON 不该让会话不可用。
            for call in msg.tool_calls:
                arguments = _parse_tool_args(call.args, call.tool_call_id)
                if arguments is None:
                    continue
                parts.append(
                    ToolCallPart(
                        tool_name=call.tool_name,
                        args=arguments,
                        tool_call_id=call.tool_call_id,
                    )
                )
            if parts:
                converted_history.append(ModelResponse(parts=parts))

    return current_prompt, converted_history


def _user_content(
    msg: ChatMessage,
    attachments: Mapping[uuid.UUID, ResolvedAttachment] | None,
) -> str | list[UserContent] | None:
    """一条 user 消息的正文：纯文本，或「文本块 + 图片二进制」的序列。

    文本附件的包装用可读分隔符而不是 XML 标签：文件名来自用户，`<`/`&` 会破坏标签结构，
    而提示模型「这是附件内容」只需要一对明确的开头/结尾。
    """
    if not msg.attachments:
        return msg.content or None

    if attachments is None:
        raise InvalidChatHistory("附件不可用，请重新上传后再发送")

    texts: list[str] = [msg.content] if msg.content.strip() else []
    binaries: list[UserContent] = []
    for ref in msg.attachments:
        attachment = attachments.get(ref.id)
        if attachment is None:
            raise InvalidChatHistory(f"附件 {ref.id} 不存在或已失效，请重新上传后再发送")
        if attachment.kind == KIND_IMAGE:
            if not attachment.data:
                raise InvalidChatHistory(f"图片附件 {attachment.filename} 内容为空")
            binaries.append(
                BinaryContent(
                    data=attachment.data,
                    media_type=attachment.content_type,
                    identifier=str(attachment.id),
                )
            )
        else:
            texts.append(
                f"【附件：{attachment.filename}】\n{attachment.text or ''}\n【附件结束：{attachment.filename}】"
            )

    parts: list[UserContent] = []
    joined = "\n\n".join(texts).strip()
    if joined:
        parts.append(joined)
    parts.extend(binaries)
    if not parts:
        raise InvalidChatHistory("消息没有任何可发送的内容")
    # 单段文本仍然交回 str：pydantic-ai 对 str 的缓存与日志处理比单元素列表更直接。
    if len(parts) == 1 and isinstance(parts[0], str):
        return parts[0]
    return parts


def _parse_tool_args(args_text: str, tool_call_id: str) -> dict[str, Any] | str | None:
    """解析客户端回放的工具入参；解析报错返回 `None`，调用方跳过这条调用。

    只记 WARNING 不抛：回放的历史可能是几天前存的，一条坏记录不该让整轮 500。
    """
    text = (args_text or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        logger.warning("工具调用入参不是合法 JSON，已跳过 (tool_call_id=%s)", tool_call_id)
        return None
    if isinstance(parsed, dict):
        return parsed
    # 非对象（数组/字符串/数字）原样交出：pydantic-ai 会当作未解析的 JSON 文本再校验。
    return text
