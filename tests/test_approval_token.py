"""审批回执的签名：续跑必须证明「这些调用、连同上参，是服务端发出去的那一次」。

背景：服务端无状态，审批只能靠客户端回放，而回放内容完全由客户端决定。闸门看到
`ctx.tool_call_approved is True` 就放行，分辨不出那是用户点的还是编的。

回执签的范围决定它能挡什么，这里用用例把两条边界都锁住：

1. 只签 id 集合挡得住「编一个新 id」，挡不住「拿真实 id 换工具换参数」——后者只需一次
   真实审批事件，改历史再续跑，签名不变、id 不变，执行的是另一个调用；
2. 所以签 `(id, 工具名, 规范化入参)`。入参两端来源不同（签发时是对象，校验时是客户端
   回放的 JSON 文本），必须先规范化，否则合法续跑也会被判成伪造。
"""

import uuid

import pytest

from app.config import settings
from app.services.approval_flow import approval_claims, build_approval_event
from app.services.approval_token import canonical_args, sign_approvals, verify_approvals


def test_round_trip_accepts_the_same_claim_set():
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("a", "sandbox_exec", {"command": "ls"})])

    assert verify_approvals(user_id, [("a", "sandbox_exec", {"command": "ls"})], token)


def test_claim_order_does_not_matter():
    """`approvals` 是 dict，键顺序不该影响验签结果。"""
    user_id = uuid.uuid4()
    claims = [("a", "sandbox_exec", {"command": "ls"}), ("b", "sandbox_read_file", {"path": "/tmp/x"})]
    token = sign_approvals(user_id, claims)

    assert verify_approvals(user_id, list(reversed(claims)), token)


def test_swapping_the_tool_name_with_the_same_id_invalidates_the_token():
    """这条就是只签 id 的漏洞：同一个 id 换成另一个工具必须过不了。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("call_1", "sandbox_exec", {"command": "ls"})])

    assert not verify_approvals(user_id, [("call_1", "sandbox_reset", {"command": "ls"})], token)


def test_swapping_the_arguments_with_the_same_id_invalidates_the_token():
    """审批卡上用户批准的是 `ls`；续跑时换成 `rm -rf /` 必须过不了。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("call_1", "sandbox_exec", {"command": "ls"})])

    assert not verify_approvals(user_id, [("call_1", "sandbox_exec", {"command": "rm -rf /"})], token)


def test_arguments_are_canonical_across_object_and_json_text():
    """签发时给对象、校验时给客户端回放的 JSON 文本，必须算同一个值。

    不规范化的话，一次合法续跑会因为空白差异被判成伪造——那是比漏洞更难查的故障。
    """
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("call_1", "sandbox_exec", {"command": "ls", "cwd": "/tmp"})])

    assert verify_approvals(user_id, [("call_1", "sandbox_exec", '{"cwd": "/tmp", "command": "ls"}')], token)


def test_empty_arguments_round_trip():
    """`args={}` 与前端回放的 `""`（解析成 `{}`）是同一个调用。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("call_1", "sandbox_reset", {})])

    assert verify_approvals(user_id, [("call_1", "sandbox_reset", "{}")], token)


def test_any_added_or_removed_claim_invalidates_the_token():
    """续跑时多带一条调用就过不了：否则一次批准可以顺带夹带一条没批过的。"""
    user_id = uuid.uuid4()
    token = sign_approvals(user_id, [("a", "sandbox_exec", {"command": "ls"})])

    assert not verify_approvals(user_id, [("a", "sandbox_exec", {"command": "ls"}), ("b", "x", {})], token)
    assert not verify_approvals(user_id, [], token)


def test_token_is_bound_to_the_user():
    token = sign_approvals(uuid.uuid4(), [("a", "sandbox_exec", {"command": "ls"})])

    assert not verify_approvals(uuid.uuid4(), [("a", "sandbox_exec", {"command": "ls"})], token)


@pytest.mark.parametrize("token", [None, "", "v2.", "v1.deadbeef", "garbage"])
def test_missing_or_malformed_tokens_fail_closed(token):
    """失败关闭：拿不到有效回执就不续跑，宁可让用户重来一轮。

    `v1.*` 一律失败是刻意的：旧版回执只签 id 集合，改工具或改参数照样能过，
    留着它等于把刚堵上的洞留在存量卡片里。
    """
    assert not verify_approvals(uuid.uuid4(), [("a", "sandbox_exec", {"command": "ls"})], token)


def test_secret_change_invalidates_old_tokens(monkeypatch):
    """换 `auth_secret` 等于让所有旧回执失效——这是预期行为，不是 bug。"""
    user_id = uuid.uuid4()
    claims = [("a", "sandbox_exec", {"command": "ls"})]
    token = sign_approvals(user_id, claims)

    monkeypatch.setattr(settings, "auth_secret", "a-different-secret-value")

    assert not verify_approvals(user_id, claims, token)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"b": 1, "a": 2}, '{"a":2,"b":1}'),
        ('{"b": 1, "a": 2}', '{"a":2,"b":1}'),
        ('["x", "y"]', '["x","y"]'),
        (None, "null"),
        ("not json", '"not json"'),
        ({"nested": {"z": [3, 2, 1], "a": True}}, '{"nested":{"a":true,"z":[3,2,1]}}'),
    ],
)
def test_canonical_args_has_one_representation(raw, expected):
    assert canonical_args(raw) == expected


def test_build_approval_event_signs_the_pending_calls_with_their_arguments():
    """事件里必须带可验证的回执，且回执覆盖的是工具名与入参，不只是 id。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    user_id = uuid.uuid4()
    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={"confirm": True}, tool_call_id="call_1")],
    )

    event = build_approval_event(requests, user_id=user_id)

    assert event.approval_token
    claims = [(call.tool_call_id, call.tool_name, call.args) for call in event.tool_calls]
    assert verify_approvals(user_id, claims, event.approval_token)
    # 同一条调用换掉入参就过不了——这是签名覆盖到内容才有的性质
    tampered = [("call_1", "sandbox_reset", '{"confirm": false}')]
    assert not verify_approvals(user_id, tampered, event.approval_token)


def test_build_approval_event_without_user_id_emits_no_token():
    """老调用点/纯渲染测试不给 user_id 时给空串：那种事件换不来任何权限。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="call_1")],
    )

    assert build_approval_event(requests).approval_token == ""


def test_approval_claims_reads_the_rebuilt_history():
    """生产路径：回执校验的对象从重建出的历史里取，取不到就签不出、也验不过。"""
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

    user_id = uuid.uuid4()
    history = [
        ModelRequest(parts=[UserPromptPart(content="跑一下 ls")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="sandbox_exec", args={"command": "ls"}, tool_call_id="call_1")],
        ),
    ]

    claims = approval_claims(history)
    assert claims == [("call_1", "sandbox_exec", {"command": "ls"})]

    token = sign_approvals(user_id, claims)
    assert verify_approvals(user_id, approval_claims(history), token)


def test_approval_claims_ignores_calls_that_already_have_results():
    """回执覆盖的是本次待批集合：已经返回过结果的调用不进签名，否则续跑验不过。"""
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    history = [
        ModelRequest(parts=[UserPromptPart(content="两步")]),
        ModelResponse(parts=[ToolCallPart(tool_name="sandbox_exec", args={"command": "ls"}, tool_call_id="done")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="sandbox_exec", content="ok", tool_call_id="done")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="pending")],
        ),
    ]

    assert approval_claims(history) == [("pending", "sandbox_reset", {})]
