"""服务端历史重建（灰度默认关，只测灰度路径本身；关时的逐字回放由既有 chat 用例锁）：

- 转换不变量：同一会话的 sync payload 行与前端回放的 `ChatMessage` 经适配/转换后
  得到同一 ModelMessage 序列（含 thinking 被回放口径丢弃、已执行工具轨迹不回放、
  待审批调用合成、附件引用、空助手占位这些前端刻意的取舍）；
- 路径选择：开关 + `sync_head` 与用户级 head 相等 + 会话归属当前用户才重建，
  其余整批回落回放，请求体前缀历史被忽略（以假 agent 捕获的 prompt/history 为证）；
- 上限：最终历史（无论来源）过 `MAX_HISTORY_CHARS` 在编排入口同口径拒绝。

DB 一律用替身 session（零基础设施）：按语句形状分发 head/归属/取行三种查询，
不连 PG。重建查询在真 PG 上的执行未在测试里验证（见回报的未验证项）。
"""

import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ModelRequest, ToolCallPart, UserPromptPart

from app.config import settings
from app.schemas.chat import AttachmentRef, ChatMessage, ChatRequest
from app.services import chat_service, server_history
from app.services.approval_flow import approval_claims, build_resume_results_for
from app.services.attachments import ResolvedAttachment
from app.services.chat_history import convert_chat_history
from tests.test_chat_service import _FakeAgent, _FakeRunResult, _response, _result_event, _stream_snapshot


def row(role, payload, seq=1):
    return SimpleNamespace(role=role, payload=payload, seq=seq)


def describe(history):
    """把 ModelMessage 序列压成可比较形状（含工具调用的 id/名/入参）。"""
    described = []
    for message in history:
        kind = "request" if isinstance(message, ModelRequest) else "response"
        parts = []
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                parts.append(("ToolCallPart", part.tool_call_id, part.tool_name, part.args))
            elif isinstance(part, UserPromptPart):
                parts.append(("UserPromptPart", str(part.content)))
            else:
                parts.append((type(part).__name__, getattr(part, "content", None)))
        described.append((kind, tuple(parts)))
    return described


# ---------------------------------------------------------------------
# 转换不变量：sync payload ↔ 客户端回放
# ---------------------------------------------------------------------
def test_plain_history_rebuilds_to_the_same_model_messages_as_replay():
    attachment_id = uuid.uuid4()
    rows = [
        row(
            "user",
            {
                "content": "第一问",
                "attachments": [
                    {"id": str(attachment_id), "name": "a.png", "contentType": "image/png", "kind": "image", "size": 3}
                ],
            },
            seq=2,
        ),
        # seq 空洞（墓碑删过的中间行/发号空号）按升序自然跳过，不补位。
        row(
            "assistant",
            {
                "content": "第一答",
                "thinking": "回放从不发送的思考链",
                "thinkingMs": 12,
                "toolCalls": [
                    {
                        "toolCallId": "done1",
                        "toolName": "tavily_search",
                        "argsText": "{}",
                        "status": "complete",
                        "result": "结果",
                    }
                ],
                "usage": {"contextTokens": 10},
            },
            seq=5,
        ),
        row("user", {"content": "第二问"}, seq=9),
    ]
    reply = [
        ChatMessage(role="user", content="第一问", attachments=[AttachmentRef(id=attachment_id)]),
        ChatMessage(role="assistant", content="第一答"),
        ChatMessage(role="user", content="第二问"),
    ]

    rebuilt = server_history.adapt_sync_rows(rows, request_messages=reply, approvals=None)

    assert rebuilt is not None
    # 副本里的 thinking 按回放口径丢弃、已执行工具轨迹不进模型历史（镜像 toReplayable），
    # 附件只留 id 引用。
    assert rebuilt[1].thinking is None and rebuilt[1].tool_calls == []
    assert rebuilt[0].attachments == [AttachmentRef(id=attachment_id)]

    attachments = {
        attachment_id: ResolvedAttachment(
            id=attachment_id,
            filename="a.png",
            content_type="image/png",
            kind="image",
            size_bytes=3,
            data=b"png",
        )
    }
    expected_prompt, expected_history = convert_chat_history(reply, attachments=attachments)
    actual_prompt, actual_history = convert_chat_history(rebuilt, attachments=attachments)
    assert actual_prompt == expected_prompt
    assert describe(actual_history) == describe(expected_history)
    assert describe(actual_history)[1] == ("response", (("TextPart", "第一答"),))


def test_rebuilt_history_with_attachment_matches_replay_model_messages():
    attachment_id = uuid.uuid4()
    rows = [
        row("user", {"content": "看图", "attachments": [{"id": str(attachment_id), "kind": "text", "size": 4}]}),
        row("assistant", {"content": "图已阅"}),
        row("user", {"content": "继续"}),
    ]
    reply = [
        ChatMessage(role="user", content="看图", attachments=[AttachmentRef(id=attachment_id)]),
        ChatMessage(role="assistant", content="图已阅"),
        ChatMessage(role="user", content="继续"),
    ]
    rebuilt = server_history.adapt_sync_rows(rows, request_messages=reply, approvals=None)
    assert rebuilt is not None

    attachments = {
        attachment_id: ResolvedAttachment(
            id=attachment_id, filename="n.txt", content_type="text/plain", kind="text", size_bytes=4, text="正文"
        )
    }
    _, expected = convert_chat_history(reply, attachments=attachments)
    _, actual = convert_chat_history(rebuilt, attachments=attachments)
    assert describe(actual) == describe(expected)


def test_empty_assistant_placeholders_match_the_frontend_wording():
    """空正文 assistant 按前端 renderEmptyAssistant 的优先序合成占位文本，不回落。"""
    rows = [
        row("user", {"content": "问"}),
        row("assistant", {"content": "", "stopped": True}),
        row("user", {"content": "再问"}),
    ]
    reply = [
        ChatMessage(role="user", content="问"),
        ChatMessage(role="assistant", content="（本轮已停止，未产生回答）"),
        ChatMessage(role="user", content="再问"),
    ]
    rebuilt = server_history.adapt_sync_rows(rows, request_messages=reply, approvals=None)
    assert rebuilt is not None
    assert rebuilt[1].content == "（本轮已停止，未产生回答）"

    _, expected = convert_chat_history(reply)
    _, actual = convert_chat_history(rebuilt)
    assert describe(actual) == describe(expected)


def test_approval_resume_rebuild_from_the_server_copy_matches_the_replay_synthetic():
    """续跑末条：副本 approval.toolCalls 合成与客户端回放的合成助手消息完全同形，
    且悬空判定/回执 claims/续跑结果都在这份重建历史上成立。"""
    rows = [
        row("user", {"content": "重置沙箱"}, seq=1),
        row(
            "assistant",
            {
                "content": "准备执行",
                "toolCalls": [{"toolCallId": "x", "toolName": "sandbox_reset", "argsText": "{}", "status": "running"}],
                "approval": {
                    "toolCalls": [
                        {
                            "toolCallId": "c1",
                            "toolName": "sandbox_reset",
                            "argsText": '{"reason": "x"}',
                            "description": "重置",
                            "riskLevel": "dangerous",
                        }
                    ],
                    "token": None,
                },
            },
            seq=2,
        ),
    ]
    reply = [
        ChatMessage(role="user", content="重置沙箱"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[{"tool_call_id": "c1", "tool_name": "sandbox_reset", "args": '{"reason": "x"}'}],
        ),
    ]

    rebuilt = server_history.adapt_sync_rows(rows, request_messages=reply, approvals={"c1": True})

    assert rebuilt is not None
    assert rebuilt[-1].content == "" and rebuilt[-1].tool_calls[0].args == '{"reason": "x"}'

    _, expected = convert_chat_history(reply, resuming=True)
    prompt, actual = convert_chat_history(rebuilt, resuming=True)
    assert prompt is None
    assert describe(actual) == describe(expected)

    # 悬空判定与既有两段式同口径：批准走 ToolApproved、缺席走拒绝。
    assert approval_claims(actual) == [("c1", "sandbox_reset", {"reason": "x"})]
    approved = build_resume_results_for({"c1": True}, actual)
    assert approved is not None and set(approved.approvals) == {"c1"}
    assert type(approved.approvals["c1"]).__name__ == "ToolApproved"
    denied = build_resume_results_for({}, actual)
    assert denied is not None and type(denied.approvals["c1"]).__name__ == "ToolDenied"


def test_approval_resume_falls_back_when_the_copy_does_not_cover_the_decisions():
    rows = [
        row("user", {"content": "问"}),
        row(
            "assistant",
            {
                "content": "",
                "approval": {"toolCalls": [{"toolCallId": "c1", "toolName": "t", "argsText": "{}"}]},
            },
        ),
    ]
    reply = [ChatMessage(role="user", content="问")]

    # approvals 里带了副本末行没有的调用：形状对不上，整批回落而不硬拼。
    assert server_history.adapt_sync_rows(rows, request_messages=reply, approvals={"c1": True, "c2": False}) is None
    # 缺 argsText 的条目整块不可用（与前端 sanitizeApproval 同一严格度）。
    bad_rows = [
        row("user", {"content": "问"}),
        row(
            "assistant",
            {"content": "", "approval": {"toolCalls": [{"toolCallId": "c1", "toolName": "t"}]}},
        ),
    ]
    assert server_history.adapt_sync_rows(bad_rows, request_messages=reply, approvals={"c1": True}) is None
    # 待审批行之前还有一条 assistant（同步过占位行的异常形状）：合成条会相邻同角色，回落。
    adjacent_rows = [
        row("user", {"content": "问"}),
        row("assistant", {"content": "前答"}),
        row(
            "assistant",
            {
                "content": "",
                "approval": {"toolCalls": [{"toolCallId": "c1", "toolName": "t", "argsText": "{}"}]},
            },
        ),
    ]
    assert server_history.adapt_sync_rows(adjacent_rows, request_messages=reply, approvals={"c1": True}) is None


def test_normal_tail_rules_append_or_accept_only_the_current_prompt():
    reply = [
        ChatMessage(role="user", content="旧问"),
        ChatMessage(role="assistant", content="旧答"),
        ChatMessage(role="user", content="新问"),
    ]
    # 副本还停在上一轮 assistant（当前提示词是未同步尾部）：只借请求体末条补提示词。
    rows = [row("user", {"content": "旧问"}), row("assistant", {"content": "旧答"})]
    rebuilt = server_history.adapt_sync_rows(rows, request_messages=reply, approvals=None)
    assert rebuilt is not None
    assert [m.content for m in rebuilt] == ["旧问", "旧答", "新问"]

    # 副本已包含当前提示词（同步后重试）：不重复追加。
    rows_synced = [*rows, row("user", {"content": "新问"})]
    rebuilt_synced = server_history.adapt_sync_rows(rows_synced, request_messages=reply, approvals=None)
    assert rebuilt_synced is not None
    assert [m.content for m in rebuilt_synced] == ["旧问", "旧答", "新问"]

    # 副本尾部是另一条 user（两边分叉）：回落。
    rows_diverged = [*rows, row("user", {"content": "另一条"})]
    assert server_history.adapt_sync_rows(rows_diverged, request_messages=reply, approvals=None) is None


def test_unsynced_tail_requires_the_request_prefix_to_match_the_rebuilt_history():
    """saveFinal 的 push 有防抖：上一轮 U2/A2 可能已落本地却未同步，副本只有 [U1,A1]。

    5 条请求 [U1,A1,U2,A2,U3] 与副本只差「末条」的假设不成立，只补 U3 会静默丢掉 U2/A2，
    必须整批回落回放。
    """
    rows = [
        row("user", {"content": "第一问"}, seq=1),
        row("assistant", {"content": "第一答"}, seq=2),
    ]
    request = [
        ChatMessage(role="user", content="第一问"),
        ChatMessage(role="assistant", content="第一答"),
        ChatMessage(role="user", content="第二问"),
        ChatMessage(role="assistant", content="第二答"),
        ChatMessage(role="user", content="第三问"),
    ]
    assert server_history.adapt_sync_rows(rows, request_messages=request, approvals=None) is None

    # 对称分支（副本已以同一条 user 结尾）也不能只比末条：请求整段与副本不一致同样回落。
    synced_rows = [*rows, row("user", {"content": "第三问"}, seq=3)]
    assert server_history.adapt_sync_rows(synced_rows, request_messages=request, approvals=None) is None


def test_window_is_taken_before_shaping_to_match_the_client_replay():
    """客户端先 slice(-30) 再 shape；服务端必须先切窗再 _shape。

    这批 32 行里最后 30 行含 3 条相邻 assistant，shape 会合并成 1 条（30 → 28）。
    先 shape 再切窗的话会多留 m0/m1 这两条旧行（30 条），与客户端的 28 条不一致。
    """
    roles = ["user" if index % 2 == 0 else "assistant" for index in range(32)]
    roles[4] = "assistant"  # 与 m3、m5 连成 3 条相邻 assistant（shape 合并 3→1）
    rows = [row(roles[index], {"content": f"m{index}"}, seq=index + 1) for index in range(32)]

    expected = [("user", "m2"), ("assistant", "m3\n\nm4\n\nm5")]
    expected += [("user" if index % 2 == 0 else "assistant", f"m{index}") for index in range(6, 32)]
    request = [ChatMessage(role=role, content=content) for role, content in expected]
    request.append(ChatMessage(role="user", content="尾问题"))

    rebuilt = server_history.adapt_sync_rows(rows, request_messages=request, approvals=None)
    assert rebuilt is not None
    assert [message.content for message in rebuilt] == [content for _role, content in expected] + ["尾问题"]


def test_malformed_payload_shapes_fall_back_instead_of_guessing():
    reply = [ChatMessage(role="user", content="问")]
    # content 不是字符串：前端记录里 content 恒为字符串，出现别类型是损坏，整批回落。
    assert (
        server_history.adapt_sync_rows([row("user", {"content": 42})], request_messages=reply, approvals=None) is None
    )
    # 单条正文超 ChatMessage 上限（前端回放有截断裁剪兜底）：不硬塞，回落由回放裁剪处理。
    long_rows = [row("user", {"content": "字" * 32_001})]
    assert server_history.adapt_sync_rows(long_rows, request_messages=reply, approvals=None) is None
    # roles 之外的行（库 CHECK 之外的脏数据）：回落。
    assert (
        server_history.adapt_sync_rows([row("system", {"content": "x"})], request_messages=reply, approvals=None)
        is None
    )


def test_over_budget_rebuilt_history_falls_back_to_the_client_replay():
    """重建结果超过 MAX_HISTORY_CHARS 时整批回落，不能拿未裁剪的副本顶掉合法的客户端回放。"""
    big = "字" * 30_000
    rows = []
    request = []
    for index in range(14):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append(row(role, {"content": big}, seq=index + 1))
        request.append(ChatMessage(role=role, content=big))
    request.append(ChatMessage(role="user", content="尾问题"))

    # 14 条 × 30,000 = 42 万字符（单条未超字段上限）→ 超过 40 万预算，回落。
    assert server_history.adapt_sync_rows(rows, request_messages=request, approvals=None) is None

    # 同一形状压到预算内（14 条 × 28,500 + 尾问题 = 399,003）仍正常重建。
    small = "字" * 28_500
    small_rows = [row("user" if i % 2 == 0 else "assistant", {"content": small}, seq=i + 1) for i in range(14)]
    small_request = [ChatMessage(role="user" if i % 2 == 0 else "assistant", content=small) for i in range(14)]
    small_request.append(ChatMessage(role="user", content="尾问题"))
    assert server_history.adapt_sync_rows(small_rows, request_messages=small_request, approvals=None) is not None


# ---------------------------------------------------------------------
# 路径选择（替身 session 驱动 load_server_history 与整条流）
# ---------------------------------------------------------------------
class _FakeSession:
    """按语句里出现的表名分发三种查询：sync_counter 取 head、conversation 取归属、
    message 取行。只服务于本文件的路径选择断言，不模拟 SQL 语义。"""

    def __init__(self, *, head, owned_id, rows):
        self._head = head
        self._owned_id = owned_id
        self._rows = rows
        self.message_queries = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def scalar(self, statement):
        text = str(statement)
        if "sync_counter" in text:
            return self._head
        if "conversation" in text:
            return self._owned_id
        raise AssertionError(f"未预期的 scalar 查询：{text}")

    async def execute(self, statement):
        self.message_queries += 1
        rows = list(reversed(self._rows))  # 查询取最近行后 loader 反成升序
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


SERVER_ROWS = [
    row("user", {"content": "服务端第一问"}, seq=1),
    row("assistant", {"content": "服务端第一答"}, seq=2),
]


async def _load(
    monkeypatch,
    *,
    head,
    owned_id,
    sync_head,
    enabled=True,
    rows=None,
    request=None,
    approvals=None,
    user_id=None,
):
    monkeypatch.setattr(settings, "chat_server_history_enabled", enabled)
    session = _FakeSession(head=head, owned_id=owned_id, rows=SERVER_ROWS if rows is None else rows)
    monkeypatch.setattr(server_history, "async_session_maker", lambda: session)
    result = await server_history.load_server_history(
        user_id=user_id or uuid.uuid4(),
        session_id="sess_abc",
        sync_head=sync_head,
        request_messages=request or [ChatMessage(role="user", content="本轮提示词")],
        approvals=approvals,
    )
    return result, session


async def test_path_selection_matrix(monkeypatch):
    request = [
        # 普通请求的请求体前缀必须与副本重建的形状一致（见 adapt_sync_rows 的尾部规则）。
        ChatMessage(role="user", content="服务端第一问"),
        ChatMessage(role="assistant", content="服务端第一答"),
        ChatMessage(role="user", content="本轮提示词"),
    ]

    rebuilt, _session = await _load(monkeypatch, head=7, owned_id="sess_abc", sync_head=7, request=request)
    assert rebuilt is not None
    assert [m.content for m in rebuilt] == ["服务端第一问", "服务端第一答", "本轮提示词"]

    # head 不等（游标落后/填错）：不查消息行，直接回落。
    missed, session = await _load(monkeypatch, head=8, owned_id="sess_abc", sync_head=7, request=request)
    assert missed is None and session.message_queries == 0

    # 无 sync_head / 开关关：不查库（factory 换成爆炸替身也不能影响判定）。
    for kwargs in ({"sync_head": None}, {"sync_head": 7, "enabled": False}):
        monkeypatch.setattr(settings, "chat_server_history_enabled", kwargs.get("enabled", True))
        monkeypatch.setattr(
            server_history,
            "async_session_maker",
            lambda: (_ for _ in ()).throw(AssertionError("不应查库")),
        )
        assert (
            await server_history.load_server_history(
                user_id=uuid.uuid4(),
                session_id="sess_abc",
                sync_head=kwargs["sync_head"],
                request_messages=request,
                approvals=None,
            )
            is None
        )


async def test_other_users_conversation_falls_back_without_leaking(monkeypatch):
    """别人的 conversation_id + head 相等：归属双查查不到 → 回落，不取消息行、不回任何副本内容。"""
    request = [ChatMessage(role="user", content="本轮提示词")]
    result, session = await _load(monkeypatch, head=7, owned_id=None, sync_head=7, request=request)
    assert result is None
    assert session.message_queries == 0


class _CapturingAgent(_FakeAgent):
    def __init__(self, scripts):
        super().__init__(scripts)
        self.captured = None

    def run_stream_events(self, prompt, **kwargs):
        self.captured = (prompt, kwargs)
        return super().run_stream_events(prompt, **kwargs)


async def _drive(
    monkeypatch,
    messages,
    *,
    sync_head=None,
    enabled=False,
    rows=None,
    head=7,
    owned_id="sess_abc",
    user_id=None,
    approvals=None,
):
    agent = _CapturingAgent([[_result_event(_FakeRunResult([_response()]))]])
    monkeypatch.setattr(chat_service, "build_agent", lambda *_a, **_k: agent)
    monkeypatch.setattr(settings, "chat_server_history_enabled", enabled)
    session = _FakeSession(head=head, owned_id=owned_id, rows=SERVER_ROWS if rows is None else rows)
    monkeypatch.setattr(server_history, "async_session_maker", lambda: session)
    events = [
        event
        async for event in chat_service.stream_chat_events(
            _stream_snapshot(),
            messages,
            user_id=user_id or uuid.uuid4(),
            session_id="sess_abc",
            approvals=approvals,
            sync_head=sync_head,
        )
    ]
    return events, agent, session


async def test_stream_uses_the_server_copy_with_a_consistent_request_prefix(monkeypatch):
    attachment_id = uuid.uuid4()
    seen_attachment_ids = []

    async def fake_resolve(_session, _user_id, ids):
        seen_attachment_ids.extend(ids)
        return {
            attachment_id: SimpleNamespace(
                id=attachment_id, size_bytes=3, kind="image", filename="a.png", token_estimate=1600
            )
        }

    async def fake_load(_rows):
        return {
            attachment_id: ResolvedAttachment(
                id=attachment_id, filename="a.png", content_type="image/png", kind="image", size_bytes=3, data=b"png"
            )
        }

    monkeypatch.setattr(chat_service, "resolve_attachment_rows", fake_resolve)
    monkeypatch.setattr(chat_service, "load_attachment_contents", fake_load)

    rows = [
        row("user", {"content": "服务端带图问", "attachments": [{"id": str(attachment_id), "kind": "image"}]}, seq=1),
        row("assistant", {"content": "服务端答"}, seq=2),
    ]
    request = [
        ChatMessage(role="user", content="服务端带图问", attachments=[AttachmentRef(id=attachment_id)]),
        ChatMessage(role="assistant", content="服务端答"),
        ChatMessage(role="user", content="本轮提示词"),
    ]
    events, agent, _session = await _drive(monkeypatch, request, sync_head=7, enabled=True, rows=rows)

    assert events[-1].type == "done"
    prompt, kwargs = agent.captured
    assert prompt == "本轮提示词"  # 未同步尾部：当前提示词借请求体末条，符合设计
    history_text = str(kwargs["message_history"])
    assert "服务端带图问" in history_text and "服务端答" in history_text
    # 附件按 id 走既有 resolve 入口解析的是副本引用的附件，不是请求体里的。
    assert seen_attachment_ids == [attachment_id]


async def test_stream_falls_back_to_replay_when_disabled_or_head_mismatch(monkeypatch):
    request = [
        ChatMessage(role="user", content="回放第一问"),
        ChatMessage(role="assistant", content="回放第一答"),
        ChatMessage(role="user", content="本轮提示词"),
    ]
    for kwargs in ({"enabled": False, "sync_head": 7}, {"enabled": True, "sync_head": 99}):
        events, agent, _session = await _drive(monkeypatch, request, **kwargs)
        assert events[-1].type == "done"
        prompt, stream_kwargs = agent.captured
        assert prompt == "本轮提示词"
        assert "回放第一问" in str(stream_kwargs["message_history"])


async def test_over_limit_history_is_rejected_on_the_final_history(monkeypatch):
    """总量超 MAX_HISTORY_CHARS：直调入口的回放路径在编排入口同一点被拒（不经 schema）。"""
    big = "字" * 30_000
    rows = []
    request = []
    for index in range(14):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append(row(role, {"content": big}, seq=index + 1))
        request.append(ChatMessage(role=role, content=big if role == "user" else big))
    # 请求体末条须为 user 才能过形状；把请求补成与副本同尾（重建路径只借末条提示词）。
    request.append(ChatMessage(role="user", content="尾问题"))

    def _exploding_build_agent(*_a, **_k):
        raise AssertionError("超限应在装配 agent 之前被拒")

    monkeypatch.setattr(chat_service, "build_agent", _exploding_build_agent)

    # 重建路径：副本 14 条共 42 万字符（单条未超字段上限）→ 超预算回落请求体；
    # 这份请求体自身也超限，入口预检照旧拒绝。
    monkeypatch.setattr(settings, "chat_server_history_enabled", True)
    session = _FakeSession(head=7, owned_id="sess_abc", rows=rows)
    monkeypatch.setattr(server_history, "async_session_maker", lambda: session)
    events = [
        event
        async for event in chat_service.stream_chat_events(
            _stream_snapshot(),
            request,
            user_id=uuid.uuid4(),
            session_id="sess_abc",
            sync_head=7,
        )
    ]
    assert [e.type for e in events] == ["error"] and events[0].retryable is False
    assert "超出上限 400000 字符" in events[0].message

    # 回放路径（直调本函数、不经 schema）：同样的总量在同一点被拒，口径一致。
    events = [
        event
        async for event in chat_service.stream_chat_events(
            _stream_snapshot(),
            [*request[:-1], ChatMessage(role="user", content="尾问题")],
            user_id=uuid.uuid4(),
            session_id="sess_abc",
        )
    ]
    assert [e.type for e in events] == ["error"] and "超出上限 400000 字符" in events[0].message


# ---------------------------------------------------------------------
# 协议与开关面
# ---------------------------------------------------------------------
def test_sync_head_defaults_to_none_and_rejects_negative():
    request = ChatRequest(messages=[ChatMessage(role="user", content="问")])
    assert request.sync_head is None
    with pytest.raises(ValidationError):
        ChatRequest(messages=[ChatMessage(role="user", content="问")], sync_head=-1)


def test_server_history_switch_defaults_off_and_is_reported_in_capabilities(monkeypatch):
    from app.api.capabilities import collect_capabilities
    from app.config.settings import Settings

    assert Settings.model_fields["chat_server_history_enabled"].default is False

    monkeypatch.setattr(settings, "chat_server_history_enabled", True)
    assert collect_capabilities().server_history is True
    monkeypatch.setattr(settings, "chat_server_history_enabled", False)
    assert collect_capabilities().server_history is False
