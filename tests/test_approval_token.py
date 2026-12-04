"""审批回执的签名：续跑必须证明「这些 tool_call_id 是服务端发出去的」。

背景：服务端无状态，审批只能靠客户端回放，而回放内容完全由客户端决定。闸门看到
`ctx.tool_call_approved is True` 就放行，分辨不出那是用户点的还是编的——所以伪造一条
含工具调用的历史 + `approvals{id:true}` 就能让任何 `DANGEROUS` 工具直接执行。
回执把「哪一组 id」绑到「哪个用户」上，伪造者算不出这个值。
"""

import uuid

import pytest

from app.config import settings
from app.services.approval_flow import build_approval_event
from app.services.approval_token import sign_approvals, verify_approvals


def test_round_trip_accepts_the_same_id_set():
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, ["a", "b"])

    assert verify_approvals(user_id, ["b", "a"], token), "集合与顺序无关"


def test_any_added_or_removed_id_invalidates_the_token():
    """续跑时多带一个 id 就过不了：否则可以先批准一条无害调用，再夹带一条伪造的。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, ["a"])

    assert not verify_approvals(user_id, ["a", "forged"], token)
    assert not verify_approvals(user_id, [], token)


def test_token_is_bound_to_the_user():
    token = sign_approvals(uuid.uuid4(), ["a"])

    assert not verify_approvals(uuid.uuid4(), ["a"], token)


@pytest.mark.parametrize("token", [None, "", "v1.", "v2.deadbeef", "garbage"])
def test_missing_or_malformed_tokens_fail_closed(token):
    """失败关闭：拿不到有效回执就不续跑，宁可让用户重来一轮。"""
    assert not verify_approvals(uuid.uuid4(), ["a"], token)


def test_secret_change_invalidates_old_tokens(monkeypatch):
    """换 `auth_secret` 等于让所有旧回执失效——这是预期行为，不是 bug。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, ["a"])

    monkeypatch.setattr(settings, "auth_secret", "a-different-secret-value")

    assert not verify_approvals(user_id, ["a"], token)


def test_build_approval_event_signs_the_pending_ids():
    """事件里必须带可验证的回执；没有它，前端拿不到续跑的凭据。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    user_id = uuid.uuid4()
    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="call_1")],
    )

    event = build_approval_event(requests, user_id=user_id)

    assert event.approval_token
    # 回执覆盖的正是事件里那组 id：续跑时客户端只能原样带回
    assert verify_approvals(user_id, [call.tool_call_id for call in event.tool_calls], event.approval_token)


def test_build_approval_event_without_user_id_emits_no_token():
    """老调用点/纯渲染测试不给 user_id 时给空串：那种事件换不来任何权限。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="call_1")],
    )

    assert build_approval_event(requests).approval_token == ""
