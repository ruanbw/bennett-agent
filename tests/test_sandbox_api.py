"""沙箱客户端契约：两份 `SESSION_ID_PATTERN` 必须逐字一致。

`app/schemas/chat.py` 与 `app/schemas/sandbox.py` 各持一份常量（各属其请求契约，不共用模块），
分叉的后果是「聊天能用、环境永远不续命」：聊天收下 `sess_xxx`，心跳与状态查询却 422，
前端拿不到状态就只能一直显示「正在开机」，而机器早已被空闲回收。
"""

from app.schemas import chat as chat_schemas
from app.schemas import sandbox as sandbox_schemas


def test_session_id_pattern_is_identical_to_the_chat_contract():
    assert sandbox_schemas.MAX_SESSION_ID_CHARS == chat_schemas.MAX_SESSION_ID_CHARS
    assert sandbox_schemas.SESSION_ID_PATTERN == chat_schemas.SESSION_ID_PATTERN
